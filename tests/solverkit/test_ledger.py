"""ledger 시험 — 랩 장부 규약(필드 이름·집계) 정합."""
import json

from solverkit import ledger


def test_vlm_record_fields_match_lab_convention():
    rec = ledger.vlm_record(purpose="solve:a1:classify_r1", model="m", prompt_tokens=10,
                            completion_tokens=20, reasoning_tokens=5, latency_s=1.234,
                            finish_reason="stop", content="{}", content_source="content")
    for field in ledger.VLM_FIELDS:
        assert field in rec
    assert rec["latency_s"] == 1.23
    assert rec["content_chars"] == 2


def test_vlm_error_record_has_error_field_only():
    rec = ledger.vlm_record(purpose="batch:x1", model="m", error="TimeoutError: slow")
    assert rec["error"] == "TimeoutError: slow"
    assert "prompt_tokens" not in rec


def test_attempt_record_required_fields():
    rec = ledger.attempt_record(aid="a1", mode="solver", outcome="pass", rounds=2,
                                timeline=[{"round": 1}], duration_s=1.5, extra_field=1)
    for field in ledger.ATTEMPT_REQUIRED:
        assert field in rec
    assert rec["extra_field"] == 1
    assert rec["outcome"] == "pass"


def test_append_read_roundtrip(tmp_path):
    book = ledger.JsonlLedger(tmp_path / "records")
    book.append_vlm(ledger.vlm_record(purpose="solve:a1:classify", model="m", prompt_tokens=3,
                                      completion_tokens=4, content="{}"))
    book.append_vlm(ledger.vlm_record(purpose="classify_existing", model="m", error="boom"))
    book.append_attempt(ledger.attempt_record(aid="a1", mode="solver", outcome="fail", rounds=1,
                                              timeline=[], duration_s=0.2))
    rows = book.read(ledger.VLM_FILENAME)
    assert len(rows) == 2
    stats = book.stats_vlm()
    assert stats["total_calls"] == 2
    assert stats["by_category"]["solve"]["calls"] == 1
    assert stats["by_category"]["solve"]["prompt_tokens"] == 3
    attempts = book.stats_attempts()
    assert attempts["total_attempts"] == 1
    assert attempts["by_mode_outcome"] == {"solver/fail": 1}


def test_append_vlm_validates_required(tmp_path):
    book = ledger.JsonlLedger(tmp_path)
    try:
        book.append_vlm({"model": "m"})  # ts_utc·purpose 없음
        raised = False
    except ValueError:
        raised = True
    assert raised
    book.append_attempt({"ts_utc": "t", "aid": "a", "mode": "m", "outcome": "o", "rounds": 0,
                         "timeline": [], "duration_s": 0.0})
    assert book.read(ledger.ATTEMPTS_FILENAME)


def test_jsonl_lines_are_parseable(tmp_path):
    book = ledger.JsonlLedger(tmp_path)
    book.append_vlm(ledger.vlm_record(purpose="p", model="m", content="한글 내용"))
    raw = (tmp_path / ledger.VLM_FILENAME).read_text(encoding="utf-8")
    assert raw.endswith("\n")
    parsed = json.loads(raw.splitlines()[0])
    assert parsed["content_chars"] == len("한글 내용")
