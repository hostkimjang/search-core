"""차단 감지 규칙 — 화면에 보이는 신호로만 판정한다(URL·위젯 존재·표면 문구).

출처: services/search_browser/app.py(block_reason·CAPTCHA_SELECTOR·BLOCK_TEXT·NO_RESULTS).
정상 결과 페이지의 스크립트에도 '/sorry/' 문자열이 들어 있어 HTML 전체를 뒤지면 정상 페이지를
차단으로 오판한다 — 그래서 주소·위젯·표면 문구라는 '보이는' 신호만 쓴다.
ProbeState는 재시도 후 판정 신호 묶음으로, 해결 체인이 초기 경로와 같은 소스로 모아 넘긴다
(블루프린트 5.3 5단계: 재시도 후 HTTP 상태까지 확인).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

DEFAULT_CAPTCHA_SELECTOR = ("form#captcha-form, #recaptcha, iframe[src*='recaptcha'], "
                            "iframe[src*='challenges.cloudflare.com'], #b_captcha, #turnstile-widget")
BLOCK_TEXT_PATTERN = re.compile(r"(?i)unusual traffic|not a robot|verify you are (?:a )?human|solve the challenge")
NO_RESULTS_PATTERN = re.compile(r"did not match any documents|(?:there are |we found )?no results (?:found|for)|"
                                r"couldn.t find (?:any )?results|검색결과가 없습니다|검색 결과가 없습니다", re.I)
CONSENT_HOST = "consent.google.com"
CONSENT_TEXT_MARK = "before you continue to google"
VISIBLE_TEXT_LIMIT = 4000


@dataclass(frozen=True)
class ProbeState:
    """재시도 후 판정 신호. blocked_reason이 None이고 행(또는 명시적 무결과)이 있으면 통과."""
    blocked_reason: str | None
    rows: int
    explicit_no_results: bool
    http_status: int | None
    url: str


def block_reason(engine: str, url: str, visible_text: str, captcha_widget: bool, *,
                 consent: bool = False) -> str | None:
    """화면에 보이는 차단 신호. 없으면 None."""
    parts = urlsplit(url or "")
    text_low = (visible_text or "")[:VISIBLE_TEXT_LIMIT].lower()
    if consent or (parts.hostname or "").lower() == CONSENT_HOST or CONSENT_TEXT_MARK in text_low:
        return "consent wall"
    if engine == "google" and ((parts.hostname or "").lower() == "sorry.google.com"
                               or parts.path.startswith("/sorry")):
        return "google sorry page"
    if captcha_widget:
        return "captcha widget"
    match = BLOCK_TEXT_PATTERN.search((visible_text or "")[:VISIBLE_TEXT_LIMIT])
    return f"block text: {match.group(0).lower()}" if match else None


def results_present(state: ProbeState) -> bool:
    """통과 판정: 차단 없음 + HTTP 200 + (행 수 > 0 또는 명시적 무결과)."""
    return (state.blocked_reason is None and state.http_status == 200
            and (state.rows > 0 or state.explicit_no_results))


def probe_page(page: Any, engine: str, *, captcha_selector: str = DEFAULT_CAPTCHA_SELECTOR,
               consent: bool = False, visible_text: str | None = None,
               count_results: Callable[[], int] | None = None,
               http_status: int | None = None) -> ProbeState:
    """페이지 하나에서 ProbeState를 모은다. visible_text 미지정이면 본문 텍스트를 시도한다."""
    url = ""
    try:
        url = str(getattr(page, "url", "") or "")
    except Exception:  # noqa: BLE001
        url = ""
    if visible_text is None:
        visible_text = ""
        for method in ("inner_text", "text_content"):
            fn = getattr(page, method, None)
            if callable(fn):
                try:
                    visible_text = str(fn("body") or "")
                    break
                except Exception:  # noqa: BLE001
                    continue
    widget = False
    query = getattr(page, "query_selector", None)
    if callable(query):
        try:
            widget = query(captcha_selector) is not None
        except Exception:  # noqa: BLE001
            widget = False
    reason = block_reason(engine, url, visible_text, widget, consent=consent)
    rows = 0
    if count_results is not None:
        try:
            rows = int(count_results())
        except Exception:  # noqa: BLE001
            rows = 0
    explicit = bool(NO_RESULTS_PATTERN.search(visible_text[:VISIBLE_TEXT_LIMIT]))
    return ProbeState(blocked_reason=reason, rows=rows, explicit_no_results=explicit,
                      http_status=http_status, url=url)
