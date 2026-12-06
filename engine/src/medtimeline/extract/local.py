"""Local extractor: an open vision model (MedGemma 2 by default) on this computer.

The model runs in a local inference server that speaks the OpenAI chat API
(llama.cpp's `llama-server`, Ollama, LM Studio). Nothing leaves the machine:
the default address is loopback and a non-local address is refused unless
`allow_remote=True`.

Small local models are weaker readers than the cloud model, so the page is read
in two passes by default:

1. Transcribe the page, line by line, as plain text.
2. Fill the schema from the image plus that transcription, with the server's
   JSON-schema mode constraining the output so it always parses.

The deterministic source checks in verify.py then run unchanged, exactly as for
the cloud extractor. Timings for the last page are kept in `last_stats` for
benchmarking.
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Optional
from urllib.parse import urlparse

from pydantic import ValidationError

from medtimeline.extract.base import ExtractionError, register
from medtimeline.extract.claude import SYSTEM_PROMPT
from medtimeline.ingest import PageInput
from medtimeline.schema import PageExtraction

DEFAULT_URL = os.environ.get("MEDTIMELINE_LOCAL_URL", "http://127.0.0.1:8088/v1")
DEFAULT_MODEL = "medgemma-2-e4b-it"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

TRANSCRIBE_PROMPT = """Transcribe this medical document exactly as written, line by line, top to bottom.
Keep abbreviations, numbers, dates and spelling as they appear. Do not correct, expand, summarise or explain.
Write [illegible] for any word you cannot read. Output only the transcription."""

EXTRACT_PROMPT = """Fill the schema for this page.
Copy every source_text, duration_source and date_raw character for character from the transcription below.
Leave a field empty rather than guess.

<transcription>
{transcription}
</transcription>"""


def _schema(with_transcription: bool = True) -> dict:
    schema = PageExtraction.model_json_schema()
    if not with_transcription:
        # Pass 2 gets the transcription from pass 1; re-typing it would double the output tokens.
        schema["properties"].pop("transcription", None)
    return schema


@register("medgemma")
@register("local")
class LocalVisionExtractor:
    """Any OpenAI-compatible local vision server. Registered as `medgemma` and `local`."""

    def __init__(self, base_url: str = DEFAULT_URL, model: str = DEFAULT_MODEL, two_pass: bool = True,
                 temperature: float = 0.0, max_tokens: int = 8192, timeout: float = 900.0,
                 allow_remote: bool = False, opener=None):
        host = urlparse(base_url).hostname or ""
        if host not in LOCAL_HOSTS and not allow_remote:
            raise ValueError(f"Local extractor must talk to this computer, not {host!r} (patient data stays local)")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.two_pass = two_pass
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen
        self.name = f"local:{model}"
        self.last_stats: dict[str, Any] = {}

    # -- HTTP -----------------------------------------------------------------
    def _chat(self, messages: list[dict], schema: Optional[dict]) -> tuple[str, dict]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
            # Gemma 4 based models think by default; thinking wastes tokens on transcription.
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if schema is not None:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "PageExtraction", "strict": True, "schema": schema}}
        req = urllib.request.Request(f"{self.base_url}/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self._open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.URLError as e:
            raise ExtractionError(f"Local model server not reachable at {self.base_url}: {e}") from e
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ExtractionError("Local model ran out of tokens before finishing the page")
        stats = {"usage": data.get("usage", {}), "timings": data.get("timings", {})}
        return choice["message"]["content"] or "", stats

    def _user(self, page: PageInput, text: str) -> dict:
        content: list[dict] = []
        if page.image_png:  # images before text, as the model card recommends
            url = "data:image/png;base64," + base64.standard_b64encode(page.image_png).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": url}})
        if page.text_layer:
            text += f"\n\nEmbedded text layer from the file:\n<text_layer>\n{page.text_layer}\n</text_layer>"
        content.append({"type": "text", "text": text})
        return {"role": "user", "content": content}

    # -- Extractor ------------------------------------------------------------
    def extract(self, page: PageInput) -> PageExtraction:
        self.last_stats = {"page_id": page.page_id}
        system = {"role": "system", "content": SYSTEM_PROMPT}
        transcription = None
        if self.two_pass:
            t0 = time.perf_counter()
            transcription, st = self._chat([system, self._user(page, TRANSCRIBE_PROMPT)], None)
            self.last_stats["transcribe"] = {"seconds": time.perf_counter() - t0, **st}
            prompt = EXTRACT_PROMPT.format(transcription=transcription.strip())
        else:
            prompt = "Extract this page into the schema."
        t0 = time.perf_counter()
        raw, st = self._chat([system, self._user(page, prompt)], _schema(with_transcription=not self.two_pass))
        self.last_stats["extract"] = {"seconds": time.perf_counter() - t0, **st}
        try:
            out = PageExtraction.model_validate_json(_strip_fences(raw))
        except ValidationError as e:
            raise ExtractionError(f"Local model returned output that does not fit the schema for page {page.page_id}: "
                                  f"{e.error_count()} errors") from e
        if transcription is not None:
            # Quotes are checked against the pass-1 reading, never a version the model rewrote in pass 2.
            out.transcription = transcription.strip()
        return out


def _strip_fences(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else ""
        raw = raw.rsplit("```", 1)[0]
    return raw
