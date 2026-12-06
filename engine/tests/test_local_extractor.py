import io
import json

import pytest

from medtimeline.extract import ExtractionError, available_extractors, get_extractor
from medtimeline.extract.local import LocalVisionExtractor
from medtimeline.ingest import PageInput
from medtimeline.verify import verify_page

TRANSCRIPT = "Dr A Clinic 12/03/2025\nk/c/o HTN\nTab Amlodipine 5mg 0-0-1 x 1 month"
EXTRACTION = {
    "doc_type": "prescription", "script": "handwritten",
    "encounter": {"date_raw": "12/03/2025", "date_iso": "2025-03-12"}, "patient": {},
    "diagnoses": [{"text": "hypertension", "known": True, "confidence": 0.9, "source_text": "k/c/o HTN"}],
    "medications": [{"drug_as_written": "Amlodipine", "strength": "5mg", "frequency": "0-0-1", "duration": "1 month",
                     "confidence": 0.9, "source_text": "Tab Amlodipine 5mg 0-0-1 x 1 month"}],
}


class FakeServer:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(json.loads(req.data))
        content, finish = self.replies.pop(0)
        body = {"choices": [{"message": {"content": content}, "finish_reason": finish}],
                "usage": {"completion_tokens": 10}}
        return io.BytesIO(json.dumps(body).encode())


def page():
    return PageInput("p1", "a.png", 1, b"\x89PNGfake")


def test_registered_under_both_names():
    assert {"medgemma", "local"} <= set(available_extractors())
    assert get_extractor("medgemma").name.startswith("local:")


def test_two_pass_transcribes_then_fills_schema():
    srv = FakeServer([(TRANSCRIPT, "stop"), (json.dumps(EXTRACTION), "stop")])
    out = LocalVisionExtractor(opener=srv).extract(page())
    first, second = srv.requests
    assert "response_format" not in first
    assert first["messages"][1]["content"][0]["type"] == "image_url"  # image before text
    assert first["chat_template_kwargs"] == {"enable_thinking": False}
    assert first["temperature"] == 0.0
    schema = second["response_format"]["json_schema"]["schema"]
    assert "transcription" not in schema["properties"]
    assert TRANSCRIPT in second["messages"][1]["content"][1]["text"]
    # Quotes are checked against the pass-1 reading, so the extraction passes the source checks.
    assert out.transcription == TRANSCRIPT
    issues, grounding = verify_page(out, None)
    assert grounding == "transcription"
    assert not [i for i in issues if i.blocking]


def test_pass_one_text_wins_over_a_rewritten_transcription():
    rewritten = dict(EXTRACTION, transcription="something else entirely")
    srv = FakeServer([(TRANSCRIPT, "stop"), ("```json\n" + json.dumps(rewritten) + "\n```", "stop")])
    out = LocalVisionExtractor(opener=srv).extract(page())
    assert out.transcription == TRANSCRIPT


def test_one_pass_asks_for_transcription_in_schema():
    srv = FakeServer([(json.dumps(dict(EXTRACTION, transcription=TRANSCRIPT)), "stop")])
    LocalVisionExtractor(opener=srv, two_pass=False).extract(page())
    assert "transcription" in srv.requests[0]["response_format"]["json_schema"]["schema"]["properties"]


def test_bad_json_and_truncation_raise():
    with pytest.raises(ExtractionError):
        LocalVisionExtractor(opener=FakeServer([("x", "stop"), ("{not json", "stop")])).extract(page())
    with pytest.raises(ExtractionError):
        LocalVisionExtractor(opener=FakeServer([("x", "length")])).extract(page())


def test_refuses_non_local_server():
    with pytest.raises(ValueError):
        LocalVisionExtractor(base_url="https://example.com/v1")
    LocalVisionExtractor(base_url="https://example.com/v1", allow_remote=True)
