"""실제 모델과 브라우저가 필요한 선택 테스트. 기본 pytest 실행에서는 제외한다."""
import os

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.environ.get("SOLVERKIT_E2E") != "1",
                       reason="선택적 e2e — SOLVERKIT_E2E=1 일 때만 실행"),
]


def test_live_classify_roundtrip():
    from solverkit.classify import (OpenAICompatProvider, ProviderConfig, build_vlm_payload,
                                    parse_verdict, probe_vlm_health)
    config = ProviderConfig.from_env()
    if not config.configured:
        pytest.skip("프로바이더 미구성(SOLVERKIT_LLM_BASE_URL/SOLVERKIT_LLM_MODEL)")
    ok, detail = probe_vlm_health(config, timeout_s=5.0)
    if not ok:
        pytest.skip("프로바이더 게이트 발동: %s" % detail)
    provider = OpenAICompatProvider(config)
    payload = build_vlm_payload([], "<div>e2e 스모크</div>", config)
    result = provider.chat(payload["messages"], purpose="e2e:smoke", timeout_s=30.0)
    assert result.error is None, result.error
    verdict = parse_verdict(result.content)
    assert verdict.vlm_type in ("checkbox_v2", "grid", "audio", "text", "consent", "normal", "unknown")


def test_live_page_smoke_with_playwright():
    """브라우저 스모크(추가 게이트 SOLVERKIT_E2E_BROWSER=1) — 위젯 캡처->분류 왕복."""
    if os.environ.get("SOLVERKIT_E2E_BROWSER") != "1":
        pytest.skip("브라우저 스모크는 SOLVERKIT_E2E_BROWSER=1 일 때만")
    sync_api = pytest.importorskip("playwright.sync_api")
    from solverkit import detect
    from solverkit.chain import SolverSettings, capture_challenge_evidence, solve_challenge
    from solverkit.classify import OpenAICompatProvider, ProviderConfig

    config = ProviderConfig.from_env()
    if not config.configured:
        pytest.skip("프로바이더 미구성")
    settings = SolverSettings.from_env()
    if not settings.enabled:
        pytest.skip("솔버 미활성(SOLVERKIT_SOLVER_ENABLED)")
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto("https://www.google.com/search?q=cve", timeout=30000)
            state = detect.probe_page(page, "google")
            if state.blocked_reason is None:
                pytest.skip("차단 화면이 나타나지 않음 — 스모크 대상 아님")
            evidence = capture_challenge_evidence(page, detect.DEFAULT_CAPTCHA_SELECTOR)
            assert evidence.full_png  # 캡처 왕복 확인
        finally:
            browser.close()
