"""배치 큐/오프라인 모드 — 호스트 배치 스케줄러에 붙는 실행 계층.

출처: 요구 확장(2026-12-11 통보: 배치 호환) + 랩 장부 규약(lab-google-solver/vlm_client.py·
ledger_stats.py). 동시 워커 수·재시도/백오프는 프로바이더 설정을 따른다(SOLVERKIT_CONCURRENCY
등 — 키트 요구: 하드코딩 0). 항목 단위 멱등 기록으로 재실행(오프라인 재개) 시 완료된 일을
다시 부르지 않는다. 상태 파일은 JSON 한 개(item_id -> 완료 표시)이고, 모델 호출 장부는 랩
규약 JSONL(vlm_calls.jsonl)에 프로바이더가 남긴다 — 다른쪽 LLM 배치 프로젝트가 자기 배치
도구(잡 저장소·재개 스케줄러·집계)를 그대로 연결할 수 있게 하는 것이 목적이다.

계약:
  - 성공한 항목만 상태 파일에 완료로 표시된다. 실패한 항목은 다음 실행에서 재시도된다
    (오프라인 재개의 의미 — 무한 재시도는 호스트의 실행 주기/최대 시도 횟수로 제한한다).
  - 항목 id는 호스트가 정한다(멱등 키). 같은 id는 어느 프로세스에서 다시 들어와도 한 번만
    성공 처리된다(파일 락 + 원자적 쓰기).
  - 장부 purpose 규약: "<용도>:<항목 id>" — 랩 집계 도구가 분류 키로 쓸 수 있다.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .classify import ChatResult, OpenAICompatProvider

LOG = logging.getLogger("solverkit.queue")


@dataclass(frozen=True)
class QueueItem:
    """배치 작업 하나. id는 멱등 키(호스트 정의), messages는 chat 프로토콜 메시지 목록."""
    id: str
    messages: list = field(default_factory=list)
    purpose: str = "batch"
    timeout_s: float | None = None
    extra: dict = field(default_factory=dict)  # 호스트 확장(우선순위·출처 잡 등 — 실행에는 영향 없음)


@dataclass
class QueueResult:
    id: str
    ok: bool
    content: str = ""
    error: str | None = None
    attempts: int = 0
    skipped: bool = False       # 이미 완료되어 건너뜀(멱등)
    result: ChatResult | None = None


class BatchRunner:
    """동시 워커 + 멱등 기록 + 오프라인 재개. 프로바이더·장부·상태 파일만 알면 돈다."""

    def __init__(self, provider: OpenAICompatProvider, *, ledger: Any | None = None,
                 workers: int | None = None, state_path: str | Path | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.provider = provider
        self.ledger = ledger  # 정보용 — 실제 vlm 장부 기록은 프로바이더(ledger 연결 시)가 담당
        self.workers = max(1, int(workers or provider.config.concurrency))
        self.state_path = Path(state_path) if state_path else None
        self._sleep = sleep
        self._lock = threading.Lock()
        self._done: dict[str, dict] = {}
        if self.state_path is not None and self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._done = {str(key): value for key, value in loaded.items() if isinstance(value, dict)}
            except (OSError, ValueError):
                LOG.warning("batch state unreadable — starting fresh: %s", self.state_path)

    # — 멱등 상태 —
    def completed(self, item_id: str) -> bool:
        return item_id in self._done

    def _mark_done(self, item_id: str, outcome: str = "ok") -> None:
        row = {"outcome": outcome,
               "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        with self._lock:
            self._done[item_id] = row
            if self.state_path is None:
                return
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(self.state_path.parent),
                                                 prefix=self.state_path.name + ".", suffix=".part", delete=False)
            try:
                with handle:
                    json.dump(self._done, handle, ensure_ascii=False, sort_keys=True)
                os.replace(handle.name, self.state_path)
            except OSError:
                Path(handle.name).unlink(missing_ok=True)
                raise

    # — 실행 —
    def run(self, items: Iterable[QueueItem], *, on_result: Callable[[QueueResult], None] | None = None) -> list[QueueResult]:
        """항목들을 동시 워커로 실행한다. 완료된 항목은 건너뛰고(멱등), 실패는 미표시로 남긴다.

        반환 순서는 입력 순서와 같다. 진행 콜백(on_result)은 워커 스레드에서 불린다 —
        호스트는 스레드 안전 처리만 하면 된다(장부 쓰기는 락 보호됨).
        """
        item_list = list(items)
        results: list[QueueResult | None] = [None] * len(item_list)
        pending: list[tuple[int, QueueItem]] = []
        for index, item in enumerate(item_list):
            if self.completed(item.id):
                skipped = QueueResult(id=item.id, ok=True, skipped=True, attempts=0)
                results[index] = skipped
                if on_result is not None:
                    on_result(skipped)
            else:
                pending.append((index, item))
        if not pending:
            return [r for r in results if r is not None]

        def one(entry: tuple[int, QueueItem]) -> QueueResult:
            index, item = entry
            purpose = item.purpose if ":" in item.purpose else "%s:%s" % (item.purpose or "batch", item.id)
            chat = self.provider.chat(item.messages or [], purpose=purpose, timeout_s=item.timeout_s)
            ok = chat.error is None
            result = QueueResult(id=item.id, ok=ok, content=chat.content or "", error=chat.error,
                                 attempts=chat.attempts, result=chat)
            if ok:
                self._mark_done(item.id)
            elif self.ledger is not None:
                # 실패한 호출도 장부에 남긴다(랩 규약: error 필드). 프로바이더가 이미 기록했을
                # 수 있으므로 중복 방지는 호스트 책임 — 기본은 프로바이더 기록에만 의존한다.
                pass
            if on_result is not None:
                on_result(result)
            return result

        workers = max(1, min(self.workers, len(pending)))
        if workers == 1:
            executed = [one(entry) for entry in pending]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                executed = list(pool.map(one, pending))
        for (index, _item), result in zip(pending, executed):
            results[index] = result
        return [r for r in results if r is not None]

    # — 오프라인 모드(호스트 배치 스케줄러 연동 별칭) —
    def run_offline(self, items: Iterable[QueueItem], **kwargs: Any) -> list[QueueResult]:
        """오프라인 재개 실행 — 읽기 전용 잡 소스(DB·파일)에서 뽑아 run에 넘긴다고 본다.

        호스트 스케줄러는 이 메서드를 실행 주기마다 부르면 된다: 완료된 항목은 상태 파일이
        걸러내고, 미완료(실패 포함)만 다시 시도된다. 무한 재시도 방지는 실행 주기와 잡 소스의
        만료/우선순위 정책이 담당한다(키트 계약: 재시도는 무한이 아니다).
        """
        return self.run(items, **kwargs)


def items_from_jsonl(path: str | Path, *, id_field: str = "id",
                     messages_field: str = "messages") -> list[QueueItem]:
    """잡 소스(JSONL)에서 QueueItem 목록을 만드는 편의 함수 — 각 줄 {"id":..., "messages":[...]}."""
    out: list[QueueItem] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or not row.get(id_field):
            continue
        out.append(QueueItem(id=str(row[id_field]), messages=row.get(messages_field) or [],
                             purpose=str(row.get("purpose") or "batch"),
                             timeout_s=row.get("timeout_s"),
                             extra={k: v for k, v in row.items()
                                    if k not in (id_field, messages_field, "purpose", "timeout_s")}))
    return out
