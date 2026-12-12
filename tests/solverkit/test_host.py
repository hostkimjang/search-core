"""host 계약 시험 — 설정 조립·레거시 매핑·행동기 기본 off·스텁 준수."""
import math

from solverkit.host import (BudgetFromDeadline, KitSettings, PageHost, StubElement, StubFrame,
                            StubPage, StubResponse)
from solverkit.policy import ACTOR_ACTIONS, DEFAULT_ACTIONS


def test_stub_page_satisfies_page_host_contract():
    assert isinstance(StubPage(), PageHost)


def test_kit_settings_defaults_actor_permission_off(monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith("SOLVERKIT_") or name in ("BROWSER_SOLVER_ENABLED", "LLM_BASE_URL",
                                                      "LLM_MODEL", "VULNFORGE_SOLVER_ACTIONS"):
            monkeypatch.delenv(name, raising=False)
    settings = KitSettings.from_env()
    assert settings.enabled is False          # 솔버 전체 스위치 기본 off
    assert not settings.actor_enabled          # 클릭 권한 기본 off
    assert set(settings.actions) == set(DEFAULT_ACTIONS)
    assert not settings.configured             # 엔드포인트 하드코딩 없음


def test_kit_settings_legacy_mapping(monkeypatch):
    monkeypatch.setenv("BROWSER_SOLVER_ENABLED", "1")
    monkeypatch.setenv("BROWSER_SOLVER_BUDGET_S", "30")
    monkeypatch.setenv("VULNFORGE_SOLVER_ACTIONS", "capture, actor_grid")
    monkeypatch.setenv("LLM_BASE_URL", "http://legacy/v1")
    monkeypatch.setenv("LLM_MODEL", "legacy-model")
    settings = KitSettings.from_env()
    assert settings.enabled and settings.budget_s == 30.0
    assert settings.actor_enabled and "actor_grid" in settings.actions
    assert settings.configured
    chain_settings = settings.solver_settings()
    assert chain_settings.enabled and chain_settings.budget_s == 30.0
    assert "actor_grid" in chain_settings.actions
    assert chain_settings.provider.base_url == "http://legacy/v1"


def test_kit_prefix_overrides_legacy(monkeypatch):
    monkeypatch.setenv("BROWSER_SOLVER_BUDGET_S", "30")
    monkeypatch.setenv("SOLVERKIT_SOLVER_BUDGET_S", "12")
    assert KitSettings.from_env().budget_s == 12.0


def test_budget_from_deadline_example():
    clock = type("C", (), {"now": 0.0, "__call__": lambda self: self.now})()
    budget = BudgetFromDeadline(10.0, clock=clock)
    assert budget.remaining() == 10.0
    clock.now = 4.0
    assert budget.remaining() == 6.0
    assert BudgetFromDeadline(None).remaining() == math.inf


def test_stub_page_event_plumbing_and_reload():
    page = StubPage(url="https://x/search")
    seen = []
    appended = seen.append
    page.on("response", appended)
    response = StubResponse(url="https://x/recaptcha/api2/userverify", status=200, body='{"pass": true}')
    page.fire_response(response)
    assert seen == [response]
    page.off("response", appended)
    page.fire_response(StubResponse(url="https://x/other", status=200))
    assert len(seen) == 1  # 해제된 핸들러는 다시 부르지 않는다
    reloaded = page.reload()
    assert page.reload_calls == 1 and reloaded.status == 200
    page.goto("https://y")
    assert page.url == "https://y" and page.goto_calls == ["https://y"]


def test_stub_element_and_frame_surface():
    element = StubElement(box={"x": 1, "y": 2, "width": 30, "height": 40}, html="<b/>",
                          png=b"png", attributes={"id": "7"})
    frame = StubFrame(url="https://www.google.com/recaptcha/api2/bframe",
                      elements={"#recaptcha-anchor": [element]})
    page = StubPage(frames=[frame])
    assert frame.query_selector("#recaptcha-anchor") is element
    assert frame.query_selector_all("#recaptcha-anchor") == [element]
    assert element.get_attribute("id") == "7"
    assert element.inner_html() == "<b/>" and element.screenshot() == b"png"
