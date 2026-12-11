"""장부 기록 형식 — 실험실 규율의 이식물.

출처: works/2026-12-11/lab-google-solver/records/(vlm_calls.jsonl·attempts.jsonl)와
같은 파일 이름·필드 이름을 쓴다. 다른쪽 LLM 배치 프로젝트가 자기 집계 도구(호출 수·토큰
합계·지연 분포·outcome 분포)를 그대로 연결할 수 있게 하는 것이 목적이다.

  vlm_calls.jsonl — 모델 호출 하나당 한 줄. 필드: ts_utc, purpose, model, prompt_tokens,
      completion_tokens, reasoning_tokens, latency_s, finish_reason, content_chars,
      content_source(content|reasoning_content). 실패한 호출도 error 필드와 함께 남긴다.
      purpose 규약: "<용도>:<식별자>:<세부>" — 첫 ':' 앞 부분이 집계 분류 키다.
  attempts.jsonl — 솔버 시도 하나당 한 줄. 필드: ts_utc, aid, mode, outcome, rounds,
      timeline([{round,type,action,...}]), duration_s + 호스트 확장(초기 상태·seed 등).

쓰기는 라인 단위 append + 스레드 락. 멱등 재실행(큐 모드)은 완료된 항목을 다시 부르지
않는다 — 중복 방지는 호출자(또는 solverkit.queue.BatchRunner의 상태 파일)가 담당한다.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

VLM_FILENAME = "vlm_calls.jsonl"
ATTEMPTS_FILENAME = "attempts.jsonl"
VLM_FIELDS = ("ts_utc", "purpose", "model", "prompt_tokens", "completion_tokens",
              "reasoning_tokens", "latency_s", "finish_reason", "content_chars", "content_source")
ATTEMPT_REQUIRED = ("ts_utc", "aid", "mode", "outcome", "rounds", "timeline", "duration_s")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def vlm_record(*, purpose: str, model: str = "", prompt_tokens: int | None = None,
               completion_tokens: int | None = None, reasoning_tokens: int | None = None,
               latency_s: float | None = None, finish_reason: str | None = None,
               content: str = "", content_source: str = "content", error: str | None = None) -> dict:
    """vlm_calls 행을 만든다. 실패 호출은 error 필드만 실린다(랩 규약 동일)."""
    rec: dict[str, Any] = {"ts_utc": _now(), "purpose": purpose, "model": model}
    if error is not None:
        rec["error"] = error
        return rec
    rec.update({"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                "reasoning_tokens": reasoning_tokens,
                "latency_s": round(latency_s, 2) if isinstance(latency_s, (int, float)) else latency_s,
                "finish_reason": finish_reason, "content_chars": len(content or ""),
                "content_source": content_source})
    return rec


def attempt_record(*, aid: str, mode: str, outcome: str, rounds: int, timeline: list | None = None,
                   duration_s: float | None = None, **extra: Any) -> dict:
    """attempts 행을 만든다. 호스트 확장은 extra로 붙인다(초기 상태·seed·선택 방식 등)."""
    rec: dict[str, Any] = {"ts_utc": _now(), "aid": aid, "mode": mode, "outcome": outcome,
                           "rounds": int(rounds), "timeline": list(timeline or []),
                           "duration_s": round(duration_s, 2) if isinstance(duration_s, (int, float)) else duration_s}
    rec.update(extra)
    return rec


class JsonlLedger:
    """JSONL 장부 디렉터리. 파일 이름은 랩 규약(vlm_calls.jsonl/attempts.jsonl)을 따른다."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.Lock()

    def path(self, filename: str) -> Path:
        return self.directory / filename

    def append(self, filename: str, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / filename).open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()

    def append_vlm(self, record: dict) -> None:
        missing = [name for name in ("ts_utc", "purpose") if name not in record]
        if missing:
            raise ValueError("vlm record missing fields: %s" % ",".join(missing))
        self.append(VLM_FILENAME, record)

    def append_attempt(self, record: dict) -> None:
        missing = [name for name in ATTEMPT_REQUIRED if name not in record]
        if missing:
            raise ValueError("attempt record missing fields: %s" % ",".join(missing))
        self.append(ATTEMPTS_FILENAME, record)

    def read(self, filename: str) -> list[dict]:
        path = self.path(filename)
        if not path.is_file():
            return []
        rows = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                rows.append(value)
        return rows

    def stats_vlm(self) -> dict:
        """purpose 첫 ':' 앞 분류 키로 호출 수·토큰·지연 합계를 낸다(랩 ledger_stats.py 규약)."""
        agg: dict[str, list] = {}
        for row in self.read(VLM_FILENAME):
            purpose = str(row.get("purpose") or "?")
            category = purpose.split(":", 1)[0] if ":" in purpose else purpose
            slot = agg.setdefault(category, [0, 0, 0, 0.0])
            slot[0] += 1
            slot[1] += row.get("prompt_tokens") or 0
            slot[2] += row.get("completion_tokens") or 0
            slot[3] += row.get("latency_s") or 0
        return {"total_calls": sum(slot[0] for slot in agg.values()),
                "by_category": {key: {"calls": slot[0], "prompt_tokens": slot[1],
                                      "completion_tokens": slot[2], "latency_s": round(slot[3], 1)}
                                for key, slot in sorted(agg.items())}}

    def stats_attempts(self) -> dict:
        counts: dict[str, int] = {}
        total = 0
        for row in self.read(ATTEMPTS_FILENAME):
            total += 1
            key = "%s/%s" % (row.get("mode") or "?", row.get("outcome") or "?")
            counts[key] = counts.get(key, 0) + 1
        return {"total_attempts": total, "by_mode_outcome": dict(sorted(counts.items()))}
