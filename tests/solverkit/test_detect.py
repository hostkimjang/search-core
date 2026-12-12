"""detect 시험 — 보이는 신호만으로도 차단 판정(원본 app.py 규칙 동일)."""
from solverkit import detect
from solverkit.host import StubElement, StubFrame, StubPage


def test_sorry_url_detected():
    reason = detect.block_reason("google", "https://www.google.com/sorry/index?continue=x", "", False)
    assert reason == "google sorry page"


def test_sorry_host_detected():
    assert detect.block_reason("google", "https://sorry.google.com/sorry", "", False) == "google sorry page"


def test_widget_detected():
    assert detect.block_reason("google", "https://www.google.com/search?q=a", "정상 텍스트", True) == "captcha widget"


def test_block_text_detected_and_normalized():
    reason = detect.block_reason("google", "https://www.google.com/search", "We have detected unusual traffic from your computer.", False)
    assert reason is not None and reason.startswith("block text:")
    assert "unusual traffic" in reason


def test_consent_wall():
    assert detect.block_reason("google", "https://www.google.com/search", "", False, consent=True) == "consent wall"
    assert detect.block_reason("google", "https://consent.google.com/x", "", False) == "consent wall"


def test_normal_page_is_none():
    assert detect.block_reason("google", "https://www.google.com/search?q=cve", "결과 10건", False) is None


def test_other_engine_sorry_not_flagged():
    # 엔진 무관 /sorry/ 주소는 구글일 때만 — 다른 엔진의 동일 경로는 오판하지 않는다.
    assert detect.block_reason("bing", "https://www.bing.com/sorry/x", "", False) is None


def test_results_present_rules():
    ok = detect.ProbeState(blocked_reason=None, rows=3, explicit_no_results=False, http_status=200, url="u")
    assert detect.results_present(ok)
    no_rows_ok = detect.ProbeState(blocked_reason=None, rows=0, explicit_no_results=True, http_status=200, url="u")
    assert detect.results_present(no_rows_ok)
    blocked = detect.ProbeState(blocked_reason="captcha widget", rows=5, explicit_no_results=False, http_status=200, url="u")
    assert not detect.results_present(blocked)
    bad_status = detect.ProbeState(blocked_reason=None, rows=5, explicit_no_results=False, http_status=429, url="u")
    assert not detect.results_present(bad_status)


def test_probe_page_gathers_signals():
    element = StubElement(box={"x": 0, "y": 0, "width": 300, "height": 200}, html="<form id='captcha-form'></form>")
    page = StubPage(url="https://www.google.com/sorry/index", text="unusual traffic",
                    elements={detect.DEFAULT_CAPTCHA_SELECTOR: [element]})
    state = detect.probe_page(page, "google", count_results=lambda: 0)
    assert state.blocked_reason == "google sorry page"
    assert state.url.startswith("https://www.google.com/sorry")


def test_probe_page_counts_rows_and_no_results():
    page = StubPage(url="https://www.google.com/search?q=x", text="검색결과가 없습니다")
    state = detect.probe_page(page, "google", count_results=lambda: 0, http_status=200)
    assert state.blocked_reason is None
    assert state.explicit_no_results
    assert detect.results_present(state)
