"""persist 시험 — 시계 변환 왕복·클램프·행 단위 격리·flush 규율·세션 인덱스."""
import json

from solverkit import persist
from solverkit.host import StubContext
from solverkit.persist import (CircuitLive, GateStore, LiveRouteState, SessionLedger,
                               restore_routes, save_passed_session, serialize_routes,
                               token_fingerprint)


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_serialize_restore_roundtrip_with_clock_shift_and_clamp():
    mono_now, wall_now = 1000.0, 5000.0
    states = {"r1": LiveRouteState(
        last_sent=mono_now - 5.0,                # 5초 전 호출 기록
        blocked=(mono_now + 30.0, "sorry"),       # 30초 휴지 잔여
        strikes=2, soft_strikes=1,
        tokens=(3.0, mono_now - 10.0),
        circuit=CircuitLive(state="open", failures=4, generation=2,
                            until=mono_now + 60.0, probe_until=mono_now + 5.0),
    )}
    snap = serialize_routes(states, mono_now=mono_now, wall_now=wall_now)
    assert snap["schema"] == persist.SCHEMA
    entry = snap["routes"]["r1"]
    assert entry["last_sent_wall"] == wall_now - 5.0
    assert entry["blocked"]["wall_until"] == wall_now + 30.0
    assert entry["circuit"]["state"] == "open"

    # 재시작: 벽시계 10초 경과(monotonic은 프로세스마다 달라 7초 경과로 둬도 무방 — 변환은 벽시계 기준)
    new_states: dict = {}
    restored = restore_routes(new_states, snap, mono_now=mono_now + 7.0, wall_now=wall_now + 10.0,
                              cooldown_max=120.0, budgets={"r1": (10.0, 0.5)})
    assert restored == 1
    live = new_states["r1"]
    remaining = live.blocked[0] - (mono_now + 7.0)
    assert 19.0 <= remaining <= 21.0               # 30초 잔여 - 10초 경과
    assert live.blocked[1] == "sorry"
    assert live.strikes == 2 and live.soft_strikes == 1   # 카운터 연속성이 이 기능의 존재 이유
    assert live.tokens is not None and live.tokens[0] == 10.0  # 20초*0.5 충천 -> 용량 클램프
    assert live.circuit.state == "open" and live.circuit.failures == 4 and live.circuit.generation == 2
    assert live.circuit.probe_until == 0.0          # 5초 유예는 10초 경과로 만료
    assert live.circuit.until > mono_now + 7.0      # 60초-10초 = 50초 잔여(클램프 상한 내)


def test_expired_entries_dropped_and_bad_rows_isolated():
    mono_now, wall_now = 100.0, 900.0
    states = {"r1": LiveRouteState()}
    snap = {"schema": persist.SCHEMA, "saved_at_wall": wall_now,
            "routes": {"r1": {"blocked": {"wall_until": wall_now - 5.0, "reason": "past"},
                              "strikes": 1},
                       "r2": 5}}  # 비dict 행 — 손상 격리 대상
    restored = restore_routes(states, snap, mono_now=mono_now + 1.0, wall_now=wall_now + 1.0)
    assert restored == 1
    assert states["r1"].blocked is None   # 만료된 휴지는 버린다
    assert states["r1"].strikes == 1
    assert "r2" not in states or states["r2"].strikes == 0


def test_restore_rejects_bad_snapshot():
    assert restore_routes({}, None, mono_now=0.0, wall_now=0.0) == 0
    assert restore_routes({}, {"saved_at_wall": 0, "routes": {}}, mono_now=0.0, wall_now=0.0) == 0
    assert restore_routes({}, {"saved_at_wall": "x", "routes": {}}, mono_now=0.0, wall_now=0.0) == 0


def test_gate_store_roundtrip_and_flush_policy(tmp_path):
    clock = FakeClock(1000.0)
    store = GateStore(tmp_path / "gate.db", flush_seconds=0.05,
                      wall=lambda: 5000.0 + clock.now, clock=clock)
    export = {"schema": persist.SCHEMA, "saved_at_wall": 5000.0 + clock.now,
              "routes": {"r1": {"strikes": 3, "blocked": {"wall_until": 99999.0, "reason": "x"}}}}
    store.save(export)
    loaded = store.load()
    assert loaded is not None and loaded["routes"]["r1"]["strikes"] == 3

    store.attach_export(lambda: export)
    store.notify_change("periodic")
    assert store.flush_if_due() is True       # 미플러시 상태의 첫 더티 플러시는 즉시
    store.notify_change("periodic")
    assert store.flush_if_due() is False      # 그 다음부터는 주기(0.05초)를 기다린다
    clock.advance(0.1)
    assert store.flush_if_due() is True       # 주기 도달
    store.notify_change("impact")             # 고영향 전이 — 주기 대기 없이 즉시
    assert store.flush_if_due() is True


def test_gate_store_degrades_on_storage_failure(tmp_path):
    blocker = tmp_path / "afile"
    blocker.write_text("not a directory", encoding="utf-8")
    store = GateStore(blocker / "gate.db")   # 부모가 파일 — 연결 실패
    store.attach_export(lambda: {"schema": 1, "saved_at_wall": 1.0, "routes": {}})
    assert store.final_flush() is False
    assert store.degraded is True


def test_session_ledger_record_prune_and_find_warm(tmp_path):
    ledger = SessionLedger(tmp_path / "sessions")
    row = ledger.record(lane="google", state="solved", attempts=2, solve_latency_ms=1500,
                        profile="b", ttl_s=60, now=1000.0)
    assert row["state"] == "solved" and row["lane"] == "google"
    assert ledger.find_warm("google", "b", now=1001.0)["session_id"] == row["session_id"]
    assert ledger.find_warm("google", "a", now=1001.0) is None       # 프로필 불일치
    later = ledger.record(lane="google", state="failed", attempts=1, solve_latency_ms=10,
                          now=1030.0, ttl_s=60)
    rows = ledger.all_rows(now=1061.0)                                 # 첫 행 만료(ttl 60)
    assert [r["session_id"] for r in rows] == [later["session_id"]]
    assert ledger.find_warm("google", now=1061.0) is None              # solved 행이 만료됨
    data = json.loads((tmp_path / "sessions" / "sessions.json").read_text(encoding="utf-8"))
    assert isinstance(data.get("sessions"), dict) and data["sessions"]


def test_token_fingerprint_stable_and_order_insensitive():
    fp1 = token_fingerprint([{"name": "a", "value": "1"}, {"name": "b", "value": "2"}])
    fp2 = token_fingerprint([{"name": "b", "value": "2"}, {"name": "a", "value": "1"}])
    assert fp1 == fp2 and len(fp1) == 16
    assert token_fingerprint([]) == token_fingerprint(None)
    assert token_fingerprint([{"name": "a", "value": "1"}]) != fp1


def test_save_passed_session_writes_snapshot_and_row(tmp_path):
    ledger = SessionLedger(tmp_path / "s")
    ctx = StubContext()
    ctx.cookies_list = [{"name": "sid", "value": "x"}]
    row = save_passed_session(ctx, lane="google", ledger=ledger, attempts=1,
                              solve_latency_ms=100, profile="b", query="q")
    assert row is not None and row["state"] == "solved"
    assert row["token_fingerprint"] == token_fingerprint(ctx.cookies_list)
    assert row["storage_state"] and (tmp_path / "s" / row["storage_state"]).is_file()

    class Bad:  # 영속화 실패는 경고만 — 호출 작업을 실패시키지 않는다
        def storage_state(self, **kwargs):
            raise OSError("nope")

    assert save_passed_session(Bad(), lane="google", ledger=ledger, attempts=1,
                               solve_latency_ms=1) is None
