"""Benchmark a local vision model as the page reader: speed, memory and how much survives the source checks.

    # 1. Start a local server (llama.cpp shown; Ollama / LM Studio work too):
    llama-server -hf unsloth/medgemma-2-E4B-it-GGUF:UD-Q4_K_XL --port 8088 -c 16384 -b 2048 -ub 2048 --jinja
    # 2. Run the benchmark on a folder of pages, writing results OUTSIDE the repository:
    python scripts/bench_local.py <pages folder> --out ~/medgemma-bench/e4b-q4 [--gold <gold folder>] [--compare <folder>]

Or let the script start and stop the server itself, so it can also record the server's peak memory:

    python scripts/bench_local.py <pages> --out <dir> --start "llama-server -hf unsloth/medgemma-2-E4B-it-GGUF:UD-Q4_K_XL --port 8088 -c 16384 -b 2048 -ub 2048 --jinja"

--compare takes a folder of reference readings (ExtractionRecord JSON named <page_id>.json, e.g. the
cloud reader's cache) and reports, per page, how many medications, diagnoses and tests both readers found.
Results: one ExtractionRecord JSON per page plus summary.json and summary.md in --out.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import subprocess
import sys
import threading
import time
import urllib.request
from difflib import SequenceMatcher
from pathlib import Path

from medtimeline.evaluate import Scores, score_page
from medtimeline.extract import ExtractionError
from medtimeline.extract.local import LocalVisionExtractor
from medtimeline.ingest import load_folder
from medtimeline.schema import ExtractionRecord, PageExtraction
from medtimeline.verify import verify_page

SECTIONS = ["medications", "diagnoses", "investigations", "vitals", "episodes", "links"]


def rss_mb(pid: int) -> float:
    """Resident memory of a process and its children, in MB (no extra dependencies)."""
    try:
        import psutil  # type: ignore

        p = psutil.Process(pid)
        return (p.memory_info().rss + sum(c.memory_info().rss for c in p.children(recursive=True))) / 1e6
    except ImportError:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return int(out) / 1024 if out else 0.0
    except Exception:
        return 0.0


class PeakMemory(threading.Thread):
    def __init__(self, pid: int):
        super().__init__(daemon=True)
        self.pid, self.peak, self._stop = pid, 0.0, threading.Event()

    def run(self):
        while not self._stop.is_set():
            self.peak = max(self.peak, rss_mb(self.pid))
            time.sleep(0.5)

    def stop(self) -> float:
        self._stop.set()
        return self.peak


def wait_ready(base_url: str, proc: subprocess.Popen | None, timeout: float = 1800) -> None:
    root = base_url.rsplit("/v1", 1)[0]
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc and proc.poll() is not None:
            sys.exit(f"Server exited early with code {proc.returncode}")
        for path in ("/health", "/v1/models"):
            try:
                with urllib.request.urlopen(root + path, timeout=5) as r:
                    if r.status == 200:
                        return
            except Exception:
                pass
        time.sleep(2)
    sys.exit("Server did not become ready in time")


def item_names(ex: PageExtraction) -> dict[str, list[str]]:
    return {
        "medications": [m.generic_name or m.drug_as_written for m in ex.medications],
        "diagnoses": [d.text for d in ex.diagnoses],
        "investigations": [i.name for i in ex.investigations],
    }


def overlap(a: list[str], b: list[str]) -> int:
    used, n = set(), 0
    for x in a:
        for j, y in enumerate(b):
            if j not in used and SequenceMatcher(None, x.lower(), y.lower()).ratio() >= 0.8:
                used.add(j)
                n += 1
                break
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("docs")
    ap.add_argument("--out", required=True, help="Results folder; keep it outside the repository for real pages")
    ap.add_argument("--url", default="http://127.0.0.1:8088/v1")
    ap.add_argument("--model", default="medgemma-2-e4b-it", help="Model name sent to the server (Ollama needs its tag)")
    ap.add_argument("--one-pass", action="store_true", help="Skip the separate transcription pass")
    ap.add_argument("--start", help="Command that starts the server; it is stopped at the end")
    ap.add_argument("--pid", type=int, help="PID of an already running server, to record its peak memory")
    ap.add_argument("--gold", help="Folder of gold PageExtraction JSON (<file stem>.p<page>.json)")
    ap.add_argument("--compare", help="Folder of reference ExtractionRecord JSON named <page_id>.json")
    ap.add_argument("--limit", type=int, help="Only the first N pages")
    args = ap.parse_args()

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    pages = load_folder(args.docs)[: args.limit or None]
    if not pages:
        sys.exit(f"No supported files in {args.docs}")

    proc, load_s = None, None
    if args.start:
        t0 = time.time()
        proc = subprocess.Popen(shlex.split(args.start), stdout=open(out / "server.log", "w"), stderr=subprocess.STDOUT)
        wait_ready(args.url, proc)
        load_s = time.time() - t0
    else:
        wait_ready(args.url, None, timeout=30)
    mem = PeakMemory(proc.pid if proc else args.pid) if (proc or args.pid) else None
    if mem:
        mem.start()

    ex = LocalVisionExtractor(base_url=args.url, model=args.model, two_pass=not args.one_pass)
    scores = Scores()
    rows = []
    try:
        for page in pages:
            label = f"{Path(page.source_file).name} p{page.page_number}"
            print(f"Reading {label}...", file=sys.stderr, flush=True)
            t0 = time.perf_counter()
            row = {"page": label, "page_id": page.page_id}
            try:
                extraction = ex.extract(page)
            except ExtractionError as e:
                row.update(error=str(e), seconds=round(time.perf_counter() - t0, 1))
                rows.append(row)
                continue
            row["seconds"] = round(time.perf_counter() - t0, 1)
            issues, grounding = verify_page(extraction, page.text_layer)
            rec = ExtractionRecord(page_id=page.page_id, source_file=page.source_file, page_number=page.page_number,
                                   extractor=ex.name, extraction=extraction,
                                   issues=[i.model_dump() for i in issues], grounding=grounding)
            (out / f"{page.page_id}.json").write_text(rec.model_dump_json(indent=2))

            total = sum(len(getattr(extraction, s)) for s in SECTIONS)
            blocked = {(i.section, i.index) for i in issues if i.blocking and i.index is not None and i.section in SECTIONS}
            gen = sum((ex.last_stats.get(k, {}).get("usage", {}) or {}).get("completion_tokens", 0) for k in ("transcribe", "extract"))
            row.update(
                items=total, items_passing_checks=total - len(blocked), blocking_issues=sum(i.blocking for i in issues),
                illegible=len(extraction.illegible_notes), grounding=grounding, output_tokens=gen,
                tokens_per_second=round(gen / row["seconds"], 1) if row["seconds"] else None,
                stages={k: round(v["seconds"], 1) for k, v in ex.last_stats.items() if isinstance(v, dict)},
                counts={k: len(v) for k, v in item_names(extraction).items()},
            )
            if args.gold:
                gp = Path(args.gold) / f"{Path(page.source_file).stem}.p{page.page_number}.json"
                if gp.exists():
                    score_page(PageExtraction.model_validate_json(gp.read_text()), extraction, scores)
            if args.compare:
                rp = Path(args.compare) / f"{page.page_id}.json"
                if rp.exists():
                    ref = item_names(ExtractionRecord.model_validate_json(rp.read_text()).extraction)
                    mine = item_names(extraction)
                    row["vs_reference"] = {k: f"{overlap(ref[k], mine[k])}/{len(ref[k])} found, {len(mine[k])} read"
                                           for k in ref}
            rows.append(row)
            print(f"  {row['seconds']}s, {row['items_passing_checks']}/{row['items']} items pass the source checks",
                  file=sys.stderr, flush=True)
    finally:
        peak = mem.stop() if mem else None
        if proc:
            proc.terminate()
            proc.wait(timeout=30)

    ok = [r for r in rows if "error" not in r]
    secs = sorted(r["seconds"] for r in ok)
    summary = {
        "machine": {"system": platform.system(), "machine": platform.machine(), "processor": platform.processor(),
                    "cpus": os.cpu_count()},
        "model": args.model, "two_pass": not args.one_pass, "server_start": args.start,
        "server_load_seconds": round(load_s, 1) if load_s else None,
        "server_peak_memory_mb": round(peak) if peak else None,
        "pages": len(rows), "failed": len(rows) - len(ok),
        "median_seconds_per_page": secs[len(secs) // 2] if secs else None,
        "max_seconds_per_page": secs[-1] if secs else None,
        "items": sum(r["items"] for r in ok), "items_passing_checks": sum(r["items_passing_checks"] for r in ok),
        "gold_scores": scores.report() if args.gold else None,
        "rows": rows,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    md = [f"# Local reader benchmark: {args.model}", "",
          f"Machine: {summary['machine']}", f"Pages: {len(rows)}, failed: {summary['failed']}",
          f"Median seconds per page: {summary['median_seconds_per_page']}, slowest: {summary['max_seconds_per_page']}",
          f"Server peak memory: {summary['server_peak_memory_mb']} MB, load time: {summary['server_load_seconds']} s",
          f"Items passing source checks: {summary['items_passing_checks']}/{summary['items']}", "",
          "| Page | Seconds | Items passing | Illegible | Out tokens | vs reference |", "|---|---|---|---|---|---|"]
    for r in rows:
        if "error" in r:
            md.append(f"| {r['page']} | {r['seconds']} | failed: {r['error'][:60]} | | | |")
        else:
            md.append(f"| {r['page']} | {r['seconds']} | {r['items_passing_checks']}/{r['items']} | {r['illegible']} "
                      f"| {r['output_tokens']} | {r.get('vs_reference', '')} |")
    if args.gold:
        md += ["", "```", scores.report(), "```"]
    (out / "summary.md").write_text("\n".join(md) + "\n")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
