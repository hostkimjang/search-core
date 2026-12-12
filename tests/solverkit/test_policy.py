"""policy 시험 — 예산 페이서·화이트리스트·헬스체크 게이트."""
import pytest

from solverkit import policy
from solverkit.policy import (BudgetExceeded, BudgetPacer, actions_from_env, health_gate,
                              health_timeout_s, parse_actions)
from solverkit.classify import ProviderConfig


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_pacer_infinite_without_deadline():
    pacer = BudgetPacer(None, clock=FakeClock())
    assert pacer.remaining() == float("inf")
    lo, hi = pacer.scaled(1.0, 2.0)
    assert (lo, hi) == (1.0, 2.0)


def test_pacer_scales_wait_into_remaining_share():
    clock = FakeClock(10.0)
    pacer = BudgetPacer(12.0, clock=clock)  # 잔여 2초
    lo, hi = pacer.scaled(1.0, 8.0, share=0.5)
    assert hi <= 1.0 and lo <= hi
    slept = []
    pacer._sleep = slept.append
    assert pacer.wait_range(1.0, 8.0, share=0.5) is True
    assert slept and slept[0] <= 1.0 + 1e-9  # share 0.5 -> 잔여 2초의 절반 안으로 압축


def test_pacer_exhaustion_raises():
    clock = FakeClock(0.0)
    pacer = BudgetPacer(1.0, clock=clock)
    clock.advance(2.0)
    assert pacer.exhausted()
    with pytest.raises(BudgetExceeded):
        pacer.check()
    with pytest.raises(BudgetExceeded):
        pacer.wait(0.1)


def test_pacer_wait_clips_to_remaining():
    clock = FakeClock(0.0)
    slept = []

    def sleeping(seconds):
        slept.append(seconds)
        clock.advance(seconds)  # 수면이 시계를 움직이는 모의 환경

    pacer = BudgetPacer(1.0, clock=clock, sleep=sleeping)
    assert pacer.wait(5.0) is False  # 1초만 자고(초과분 절삭) 예산 소진
    assert slept == [1.0]


def test_parse_actions_default_has_no_actor_tokens():
    actions, unknown = parse_actions(None)
    assert set(actions) == set(policy.DEFAULT_ACTIONS)
    assert not (set(actions) & set(policy.ACTOR_ACTIONS))
    assert unknown == ()


def test_parse_actions_whitelist_and_unknown_tokens():
    actions, unknown = parse_actions("capture, actor_grid, bogus")
    assert actions == frozenset({"capture", "actor_grid"})
    assert unknown == ("bogus",)


def test_actions_from_env_legacy_fallback(monkeypatch):
    monkeypatch.setenv("VULNFORGE_SOLVER_ACTIONS", "actor_checkbox")
    actions, _ = actions_from_env()
    assert actions == frozenset({"actor_checkbox"})
    monkeypatch.setenv("SOLVERKIT_ACTIONS", "actor_text")
    actions, _ = actions_from_env()
    assert actions == frozenset({"actor_text"})


def test_health_gate_prober_injection():
    cfg = ProviderConfig(base_url="http://x/v1", model="m")
    ok, why = health_gate(cfg, prober=lambda c, timeout_s=None: (False, "stub-down"))
    assert ok is False and why == "stub-down"


def test_health_timeout_s_clamped(monkeypatch):
    cfg = ProviderConfig(timeout_s=5.0)
    monkeypatch.delenv("SOLVERKIT_HEALTH_TIMEOUT_S", raising=False)
    assert health_timeout_s(cfg) == 2.0
    monkeypatch.setenv("SOLVERKIT_HEALTH_TIMEOUT_S", "99")
    assert health_timeout_s(cfg) == 5.0  # VLM 타임아웃을 넘지 않는다
    monkeypatch.setenv("SOLVERKIT_HEALTH_TIMEOUT_S", "0.01")
    assert health_timeout_s(cfg) == 0.25  # 하한
