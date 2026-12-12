"""chain 시험 — 감지->캡처->분류->재시도->기록->에스컬레이션 체인(스텁 페이지+스텁 전송)."""
import json
import random
import time

from solverkit import chain as chain_mod
from solverkit.chain import SolverRuntime, SolverSettings, solve_challenge
from solverkit.classify import OpenAICompatProvider, ProviderConfig
from solverkit.detect import ProbeState
from solverkit.host import StubElement, StubFrame, StubPage
from solverkit.ledger import ATTEMPT_REQUIRED, JsonlLedger
from solverkit.policy import (ACTOR_ACTIONS, AUDIO_UNSUPPORTED, DEFAULT_ACTIONS, FAILED,
                              GATE_VLM_UNAVAILABLE, PENDING, SOLVED)

CAPTCHA_SEL = "form#captcha-form"
WIDGET_HTML = "<div id='recaptcha'><span>안녕하세요</span></div>"


def _chat_body(content):
    return {"choices": [{"message": {"content": content, "reasoning_content": ""},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                      "completion_tokens_details": {"reasoning_tokens": 1}}}


class Transport:
    """고정 응답 큐를 돌리는 스텁 전송 — 호출 수·페이로드를 기록한다."""

    def __init__(self, contents):
        self.contents = list(contents)
        self.calls = 0
        self.payloads = []

    def __call__(self, payload, timeout_s, api_key, base_url):
        self.calls += 1
        self.payloads.append(payload)
        content = self.contents.pop(0) if self.contents else '{"type": "unknown"}'
        return _chat_body(content)


class ProbeScript:
    """probe 콜백 스크립트 — 호출 순서대로 상태를 돌려준다(마지막 항목을 반복)."""

    def __init__(self, states):
        self.states = list(states)
        self.calls = 0

    def __call__(self, status):
        self.calls += 1
        index = min(self.calls - 1, len(self.states) - 1)
        state = self.states[index]
        return ProbeState(blocked_reason=state[0], rows=state[1], explicit_no_results=state[2],
                          http_status=state[3] if state[3] is not None else status, url="u")


BLOCKED = ("captcha widget", 0, False, 200)
CLEARED = (None, 3, False, 200)


def _page(widget_html=WIDGET_HTML, anchor=False):
    elements = {CAPTCHA_SEL: [StubElement(box={"x": 10, "y": 10, "width": 300, "height": 200},
                                          html=widget_html, png=b"widget-png")]}
    frames = [StubFrame(url="https://www.google.com/search", elements=elements)]
    if anchor:
        frames.append(StubFrame(url="https://www.google.com/recaptcha/api2/bframe",
                                elements={"#recaptcha-anchor": [StubElement(
                                    box={"x": 60, "y": 300, "width": 28, "height": 28},
                                    html="<div class='recaptcha-checkbox'></div>")]}))
    return StubPage(url="https://www.google.com/sorry/index", frames=frames)


def _settings(provider=None, *, actions=None, enabled=True):
    return SolverSettings(enabled=enabled, budget_s=20.0, retry_jitter_s=0.0,
                          actions=frozenset(actions if actions is not None else DEFAULT_ACTIONS),
                          provider=provider if provider is not None else ProviderConfig())


def _run(page, *, settings, probe_states, contents, health_probe=None, **kwargs):
    transport = Transport(contents)
    provider = OpenAICompatProvider(settings.provider, transport=transport)
    probe = ProbeScript(probe_states)
    slept = []
    if health_probe is None:
        health_probe = lambda cfg, timeout_s=None: (True, "stub-ok")  # 게이트 시험만 자체 스텁 주입
    outcome = solve_challenge(page, probe=probe, captcha_selector=CAPTCHA_SEL, settings=settings,
                              clock=time.monotonic, sleep=slept.append, rng=random.Random(0),
                              provider=provider, health_probe=health_probe, **kwargs)
    return outcome, transport, probe, slept


SOLVER_WIRE_KEYS = {"attempts", "duration_ms", "passed", "vlm_type", "confidence", "profile", "exit_id"}


def test_disabled_is_noop():
    outcome, transport, _probe, _slept = _run(_page(), settings=_settings(enabled=False),
                                              probe_states=[CLEARED], contents=["{}"])
    assert outcome.category is None and outcome.solver is None and outcome.cleared is False
    assert transport.calls == 0  # 개입하지 않았으면 캡처·분류도 없다


def test_budget_exhausted_is_noop():
    settings = _settings(provider=ProviderConfig(base_url="http://x/v1", model="m"))
    outcome, transport, _probe, _slept = _run(_page(), settings=settings, probe_states=[CLEARED],
                                              contents=["{}"], deadline=time.monotonic() - 1.0)
    assert outcome.category is None and transport.calls == 0


def test_unconfigured_escalates_as_failed_with_fixed_wire():
    outcome, transport, _probe, _slept = _run(_page(), settings=_settings(), probe_states=[BLOCKED],
                                              contents=["{}"])
    assert outcome.category == FAILED and outcome.cleared is False
    assert outcome.verdict is not None and outcome.verdict.reason == "llm not configured"
    assert transport.calls == 0  # 미설정은 분류를 부르지 않는다
    assert set(outcome.solver) == SOLVER_WIRE_KEYS
    assert outcome.solver["attempts"] == 0 and outcome.solver["passed"] is False


def test_audio_type_ends_immediately_unsupported():
    settings = _settings(provider=ProviderConfig(base_url="http://x/v1", model="m"))
    outcome, transport, _probe, _slept = _run(_page(), settings=settings, probe_states=[BLOCKED],
                                              contents=['{"type": "audio", "confidence": 0.9}'])
    assert outcome.category == AUDIO_UNSUPPORTED
    assert transport.calls == 1  # 분류는 불렸지만 재시도·행동은 없다
    assert _slept == []


def test_unknown_type_escalates_without_retry():
    settings = _settings(provider=ProviderConfig(base_url="http://x/v1", model="m"))
    page = _page()
    outcome, transport, _probe, _slept = _run(page, settings=settings, probe_states=[BLOCKED],
                                              contents=['{"type": "hologram"}'])
    assert outcome.category == FAILED
    assert transport.calls == 1
    assert page.reload_calls == 0  # unknown은 재시도 없이 에스컬레이션


def test_health_gate_failure_pending_without_burning_budget():
    settings = _settings(provider=ProviderConfig(base_url="http://x/v1", model="m"))
    transport = Transport(['{"type": "normal"}'])
    provider = OpenAICompatProvider(settings.provider, transport=transport)
    outcome = solve_challenge(_page(), probe=ProbeScript([CLEARED]), captcha_selector=CAPTCHA_SEL,
                              settings=settings, clock=time.monotonic, sleep=lambda s: None,
                              provider=provider,
                              health_probe=lambda cfg, timeout_s=None: (False, "stub-down"))
    assert outcome.category == PENDING and outcome.gate == GATE_VLM_UNAVAILABLE
    assert transport.calls == 0  # 게이트 실패는 예산을 태우지 않는다
    assert outcome.solver["vlm_type"] == "unknown"


def test_vision_off_degrades_to_pending_without_retry_or_vlm():
    provider_cfg = ProviderConfig(base_url="http://x/v1", model="m", vision=False)
    settings = _settings(provider=provider_cfg)
    transport = Transport(["{}"])
    provider = OpenAICompatProvider(settings.provider, transport=transport)
    page = _page(widget_html="<iframe src='https://www.google.com/recaptcha/api2/bframe'></iframe>"
                             "<td class='rc-imageselect-tile'>x</td>")
    outcome = solve_challenge(page, probe=ProbeScript([BLOCKED]), captcha_selector=CAPTCHA_SEL,
                              settings=settings, clock=time.monotonic, sleep=lambda s: None,
                              provider=provider, health_probe=lambda cfg, timeout_s=None: (True, "ok"))
    assert outcome.category == PENDING  # 저하된 행동 유형 — 즉시 에스컬레이션(소진 없음)
    assert outcome.verdict is not None and outcome.verdict.degraded is True
    assert transport.calls == 0 and page.reload_calls == 0


def test_actor_checkbox_token_actuates_and_passes():
    provider_cfg = ProviderConfig(base_url="http://x/v1", model="m")
    settings = _settings(provider=provider_cfg, actions=set(DEFAULT_ACTIONS) | {"actor_checkbox"})
    transport = Transport(['{"type": "checkbox_v2", "confidence": 0.9}'])
    provider = OpenAICompatProvider(settings.provider, transport=transport)
    page = _page(anchor=True)
    passed = []
    runtime = SolverRuntime(on_pass=passed.append, rng=random.Random(0))
    outcome = solve_challenge(page, probe=ProbeScript([CLEARED]), captcha_selector=CAPTCHA_SEL,
                              settings=settings, clock=time.monotonic, sleep=lambda s: None,
                              rng=random.Random(0), runtime=runtime, provider=provider,
                              health_probe=lambda cfg, timeout_s=None: (True, "ok"), aid="t1")
    assert outcome.category == SOLVED and outcome.cleared is True
    assert page.mouse.moves and page.mouse.downs == 1 and page.mouse.ups == 1  # 휴먼 클릭 발생
    assert passed and passed[0]["attempts"] >= 1
    assert set(outcome.solver) == SOLVER_WIRE_KEYS


def test_actor_tokens_off_means_single_bounded_retry():
    """동일 체크박스 판정이라도 actor_* 토큰이 없으면 클릭 없이 재시도 1회로만 간다(기본 off)."""
    provider_cfg = ProviderConfig(base_url="http://x/v1", model="m")
    settings = _settings(provider=provider_cfg)  # 기본 액션 = 구조 단계만
    transport = Transport(['{"type": "checkbox_v2", "confidence": 0.9}'])
    provider = OpenAICompatProvider(settings.provider, transport=transport)
    page = _page(anchor=True)
    outcome = solve_challenge(page, probe=ProbeScript([CLEARED]), captcha_selector=CAPTCHA_SEL,
                              settings=settings, clock=time.monotonic, sleep=lambda s: None,
                              provider=provider, health_probe=lambda cfg, timeout_s=None: (True, "ok"))
    assert outcome.category == SOLVED
    assert page.reload_calls == 1
    assert page.mouse.moves == []  # 클릭 권한 기본 off — 포인터 이동도 없다
    assert outcome.solver["attempts"] == 1


def test_normal_type_retry_path_solves_and_records_ledger(tmp_path):
    provider_cfg = ProviderConfig(base_url="http://x/v1", model="m")
    settings = _settings(provider=provider_cfg)
    book = JsonlLedger(tmp_path / "records")
    transport = Transport(['{"type": "normal", "confidence": 0.8}'])
    provider = OpenAICompatProvider(settings.provider, transport=transport, ledger=book)
    page = _page()
    outcome = solve_challenge(page, probe=ProbeScript([CLEARED]), captcha_selector=CAPTCHA_SEL,
                              settings=settings, clock=time.monotonic, sleep=lambda s: None,
                              provider=provider, ledger=book, health_probe=lambda cfg, timeout_s=None: (True, "ok"),
                              aid="t2")
    assert outcome.category == SOLVED and page.reload_calls == 1
    attempts = book.read("attempts.jsonl")
    assert len(attempts) == 1
    for field in ATTEMPT_REQUIRED:
        assert field in attempts[0]
    assert attempts[0]["mode"] == "solver" and attempts[0]["outcome"] == "pass"
    vlm_rows = book.read("vlm_calls.jsonl")
    assert len(vlm_rows) == 1 and vlm_rows[0]["purpose"].startswith("solve:t2:")


def test_retry_still_blocked_fails():
    provider_cfg = ProviderConfig(base_url="http://x/v1", model="m")
    settings = _settings(provider=provider_cfg)
    transport = Transport(['{"type": "normal", "confidence": 0.8}'])
    provider = OpenAICompatProvider(settings.provider, transport=transport)
    page = _page()
    outcome = solve_challenge(page, probe=ProbeScript([BLOCKED]), captcha_selector=CAPTCHA_SEL,
                              settings=settings, clock=time.monotonic, sleep=lambda s: None,
                              provider=provider, health_probe=lambda cfg, timeout_s=None: (True, "ok"))
    assert outcome.category == FAILED and outcome.cleared is False
    assert outcome.solver["attempts"] == 1 and outcome.solver["passed"] is False


def test_solve_settings_from_env_legacy(monkeypatch):
    monkeypatch.setenv("BROWSER_SOLVER_ENABLED", "true")
    monkeypatch.setenv("BROWSER_SOLVER_BUDGET_S", "42")
    monkeypatch.setenv("BROWSER_SOLVER_RETRY_JITTER_S", "0.5")
    monkeypatch.setenv("LLM_BASE_URL", "http://legacy/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setenv("VULNFORGE_SOLVER_ACTIONS", "capture, classify, actor_grid")
    settings = SolverSettings.from_env()
    assert settings.enabled and settings.budget_s == 42.0 and settings.retry_jitter_s == 0.5
    assert "actor_grid" in settings.actions and settings.configured
    assert set(settings.unknown_actions) == set()
