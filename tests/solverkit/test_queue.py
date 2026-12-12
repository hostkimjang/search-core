"""queue 시험 — 동시 워커·멱등 재개·실패 재시도·잡 소스 파서."""
import json
import threading

from solverkit.classify import OpenAICompatProvider, ProviderConfig
from solverkit.ledger import JsonlLedger
from solverkit.queue import BatchRunner, QueueItem, items_from_jsonl


def _chat_body(content):
    return {"choices": [{"message": {"content": content, "reasoning_content": ""},
                         "finish_reason": "stop"}], "usage": {}}


class StubTransport:
    def __init__(self, behavior):
        self.behavior = behavior
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, payload, timeout_s, api_key, base_url):
        with self._lock:
            self.calls += 1
        result = self.behavior(payload)
        if isinstance(result, Exception):
            raise result
        return result


def test_runner_idempotent_across_reruns_and_processes(tmp_path):
    state = tmp_path / "state.json"
    transport = StubTransport(lambda p: _chat_body("ok"))
    provider = OpenAICompatProvider(ProviderConfig(base_url="http://x/v1", model="m", concurrency=4),
                                    transport=transport)
    runner = BatchRunner(provider, workers=3, state_path=state)
    items = [QueueItem(id="i%d" % i, messages=[{"role": "user", "content": "p%d" % i}],
                       purpose="batchjob") for i in range(6)]
    results = runner.run(items)
    assert len(results) == 6 and all(r.ok and not r.skipped for r in results)
    assert transport.calls == 6
    data = json.loads(state.read_text(encoding="utf-8"))
    assert set(data) == {item.id for item in items}
    assert all(value["outcome"] == "ok" for value in data.values())

    again = runner.run(items)                       # 같은 프로세스 재실행
    assert all(r.skipped for r in again) and transport.calls == 6
    fresh = BatchRunner(provider, workers=3, state_path=state)  # 새 프로세스(상태 파일 로드)
    assert all(r.skipped for r in fresh.run(items)) and transport.calls == 6


def test_failed_items_retried_on_next_run(tmp_path):
    state = tmp_path / "state.json"
    flip = {"fail": True}

    def behavior(payload):
        if flip["fail"]:
            flip["fail"] = False
            raise TimeoutError("slow")
        return _chat_body("ok")

    transport = StubTransport(behavior)
    provider = OpenAICompatProvider(ProviderConfig(model="m"), transport=transport)
    runner = BatchRunner(provider, workers=1, state_path=state)
    item = QueueItem(id="x1", messages=[], purpose="batchjob")
    first = runner.run([item])
    assert first[0].ok is False and first[0].error is not None
    assert not runner.completed("x1")               # 실패는 완료로 표시하지 않는다
    second = runner.run([item])
    assert second[0].ok is True and runner.completed("x1")
    assert transport.calls == 2                     # 실패 1회 + 재시도 1회(무한 재시도 아님)


def test_ledger_purpose_carries_item_id(tmp_path):
    book = JsonlLedger(tmp_path / "rec")
    transport = StubTransport(lambda p: _chat_body("ok"))
    provider = OpenAICompatProvider(ProviderConfig(model="m"), transport=transport, ledger=book)
    runner = BatchRunner(provider, workers=1)
    runner.run([QueueItem(id="job9", messages=[], purpose="crawl")])
    rows = book.read("vlm_calls.jsonl")
    assert len(rows) == 1 and rows[0]["purpose"] == "crawl:job9"  # 랩 집계 규약(접두 분류 키)


def test_run_offline_alias_and_ordering(tmp_path):
    transport = StubTransport(lambda p: _chat_body("ok"))
    provider = OpenAICompatProvider(ProviderConfig(model="m"), transport=transport)
    runner = BatchRunner(provider, workers=2, state_path=tmp_path / "s.json")
    items = [QueueItem(id="b", messages=[]), QueueItem(id="a", messages=[])]
    results = runner.run_offline(items)
    assert [r.id for r in results] == ["b", "a"]    # 반환 순서는 입력 순서
    assert all(r.ok for r in results)


def test_items_from_jsonl_parses_and_skips(tmp_path):
    path = tmp_path / "jobs.jsonl"
    path.write_text("\n".join([
        json.dumps({"id": "a", "messages": [{"role": "user", "content": "x"}],
                    "purpose": "p", "timeout_s": 1.5, "extra": 1}),
        "",
        "{broken json",
        json.dumps({"messages": []}),               # id 없음
    ]), encoding="utf-8")
    items = items_from_jsonl(path)
    assert len(items) == 1
    assert items[0].id == "a" and items[0].timeout_s == 1.5
    assert items[0].extra == {"extra": 1}
