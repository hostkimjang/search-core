"""분류 정규화 매핑 표 — 다른 길(브라우저/SearXNG/공식)의 차단 기록을 공통 축으로 환원한다.

출처: services/search_browser/forensics.py + services/search_bridge/forensics.py(포렌식 사본 공통).
같은 Google 차단이 브라우저 길로는 captcha_sorry로, SearXNG 경유 길로는 http_403/http_429로
기록되는 격차를 메운다. 기존 block_type 값은 보존하고(과거 통계 호환) 정규화 필드를 더한다:

    normalized_block = google_captcha | google_rate_limit | google_access_denied | other
    block_path       = browser | searxng | official_browser | other

호스트가 자체 엔진·경로 축을 쓰면 이 표의 사본을 확장해 쓴다(함수 시그널과 기본 매핑은 불변).
"""
from __future__ import annotations

NORMALIZED_BLOCKS = frozenset("google_captcha google_rate_limit google_access_denied other".split())
BLOCK_PATHS = frozenset("browser searxng official_browser other".split())


def normalize_block(engine: str, block_type: str, http_status: int | None = None) -> str:
    """block_type(+http_status)를 normalized_block으로 환원한다. 저장된(마스크된) 엔진 이름을 입력으로 쓴다."""
    if (engine or "").lower() != "google":
        return "other"
    if (block_type or "").startswith("captcha_"):  # sorry/widget/text/pending/solved/failed/audio 전부 챌린지 계열
        return "google_captcha"
    if block_type == "http_429_rate_limit" or http_status == 429:
        return "google_rate_limit"
    if block_type == "http_403_access_denied" or http_status == 403:
        return "google_access_denied"
    return "other"  # consent_wall/soft_block_off_topic/selector_miss/인프라 오류 등은 그대로 두는다


def block_path(provider: str) -> str:
    """경로 필드: 어느 길이 차단을 관측해 기록했는지. 미확인 provider는 other."""
    path = (provider or "").lower()
    return path if path in BLOCK_PATHS - {"other"} else "other"


def apply_normalization(record: dict) -> dict:
    """인시던트/로그 레코드에 정규화 두 필드를 덧붙인다(원본 필드 보존)."""
    out = dict(record or {})
    out["normalized_block"] = normalize_block(str(out.get("engine") or ""), str(out.get("block_type") or ""),
                                              out.get("http_status"))
    out["block_path"] = block_path(str(out.get("provider") or ""))
    return out
