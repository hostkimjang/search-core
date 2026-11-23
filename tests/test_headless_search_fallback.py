from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.browser_search.server import (  # noqa: E402
    _is_blocked_html,
    _clean_naver_url,
    _is_allowed_result_url,
    _normalize_link_rows,
    _parse_results,
)
from llm_batch.mcp_bridge.server import (  # noqa: E402
    SearchRequest,
    _dedupe_by_url,
    _headless_fallback_reason,
)


class FakeTextElement:
    def __init__(self, text: str) -> None:
        self.text = text


class FakeContainer:
    def __init__(self, text: str, *, has_h3: bool = True) -> None:
        self.text = text
        self.has_h3 = has_h3

    def find_elements(self, by: str, selector: str):
        if selector == "h3" and self.has_h3:
            return [FakeTextElement("h3")]
        if selector in {"div.VwiC3b", "div.IsZvec", "span.aCOpRe", "div[data-sncf]"}:
            return [FakeTextElement(self.text)]
        return []

    def find_element(self, by: str, selector: str):
        raise Exception("no parent")


class FakeAnchor:
    def __init__(self, text: str, href: str, snippet: str) -> None:
        self.text = text
        self.href = href
        self.parent = FakeContainer(snippet)

    def get_attribute(self, name: str):
        if name == "href":
            return self.href
        return None

    def find_element(self, by: str, selector: str):
        if selector == "..":
            return self.parent
        raise Exception("unsupported")

    def find_elements(self, by: str, selector: str):
        return []


class FakeDriver:
    def __init__(self, anchors) -> None:
        self.anchors = anchors

    def find_elements(self, by: str, selector: str):
        if selector == "a":
            return self.anchors
        return []


class HeadlessSearchFallbackTest(unittest.TestCase):
    def test_parse_google_organic_results_from_fake_driver(self):
        driver = FakeDriver(
            [
                FakeAnchor(
                    "탐관오리가 상태창을 숨김 - 문피아",
                    "https://www.google.com/url?q=https%3A%2F%2Fm.munpia.com%2Fnovel%2Fdetail%2F372931&sa=U",
                    "코락스 대체역사 웹소설",
                ),
                FakeAnchor(
                    "Google 내부 링크",
                    "https://support.google.com/websearch",
                    "도움말",
                ),
            ]
        )
        rows = _parse_results(driver, 5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["engine"], "headless_google_ucd")
        self.assertEqual(rows[0]["url"], "https://m.munpia.com/novel/detail/372931")
        self.assertIn("코락스", rows[0]["content"])

    def test_normalize_playwright_link_rows_marks_playwright_engine(self):
        rows = _normalize_link_rows(
            [
                {
                    "title": "탐관오리가 상태창을 숨김 - 문피아",
                    "url": "https://www.google.com/url?q=https%3A%2F%2Fm.munpia.com%2Fnovel%2Fdetail%2F372931",
                    "content": "코락스 대체역사 웹소설",
                }
            ],
            5,
            engine="headless_google_playwright",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["engine"], "headless_google_playwright")
        self.assertEqual(rows[0]["url"], "https://m.munpia.com/novel/detail/372931")

    def test_clean_naver_redirect_url(self):
        cleaned = _clean_naver_url(
            "https://search.naver.com/p/crd/rd?u=https%3A%2F%2Fnovelpia.com%2Fnovel%2F123"
        )
        self.assertEqual(cleaned, "https://novelpia.com/novel/123")

    def test_allows_naver_series_detail_but_blocks_search_home(self):
        self.assertTrue(_is_allowed_result_url("https://series.naver.com/novel/detail.series?productNo=9807283"))
        self.assertFalse(_is_allowed_result_url("https://search.naver.com/search.naver?query=x"))
        self.assertFalse(_is_allowed_result_url("https://www.naver.com/"))

    def test_normalize_naver_rows_marks_naver_engine(self):
        rows = _normalize_link_rows(
            [
                {
                    "title": "탐관오리가 상태창을 숨김 - 노벨피아",
                    "url": "https://search.naver.com/p/crd/rd?u=https%3A%2F%2Fnovelpia.com%2Fnovel%2F97",
                    "content": "코락스 대체역사 웹소설",
                },
                {
                    "title": "네이버 검색 내부",
                    "url": "https://search.naver.com/search.naver?query=x",
                    "content": "internal",
                },
                {
                    "title": "노벨피아",
                    "url": "https://novelpia.com/",
                    "content": "웹소설로 꿈꾸는 세상",
                },
                {
                    "title": "회귀수선전 (回歸修仙傳) - 네이버 시리즈",
                    "url": "https://series.naver.com/novel/detail.series?productNo=9807283",
                    "content": "작품 소개: 신선들의 세상에 떨어진 일곱 존재들.",
                },
            ],
            5,
            engine="headless_naver_playwright",
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["engine"], "headless_naver_playwright")
        self.assertEqual(rows[0]["url"], "https://novelpia.com/novel/97")
        self.assertEqual(rows[1]["url"], "https://series.naver.com/novel/detail.series?productNo=9807283")

    def test_captcha_or_consent_is_blocked(self):
        self.assertTrue(_is_blocked_html("https://www.google.com/sorry/index", "captcha"))
        self.assertTrue(_is_blocked_html("https://consent.google.com/", "Before you continue"))

    def test_empty_degraded_search_triggers_fallback(self):
        reason = _headless_fallback_reason(
            request=SearchRequest(query="탐태창 웹소설 문피아", purpose="platform_title_search"),
            filtered_items=[],
            raw_items=[],
            filtered_out_items=[],
            filter_reason_counts={},
            degraded=True,
            possible_throttle=False,
            num_results=10,
        )
        self.assertEqual(reason, "empty_results")

    def test_foreign_noise_dominant_triggers_fallback(self):
        raw_items = [
            {"title": "温州永嘉全屋定制安装", "url": "https://example.cn/a", "content": "中文内容"},
            {"title": "Intel Wireless Bluetooth", "url": "https://intel.com/a", "content": "driver download"},
            {"title": "탐관오리가 상태창을 숨김", "url": "https://namu.wiki/w/x", "content": "약칭은 탐태창"},
        ]
        reason = _headless_fallback_reason(
            request=SearchRequest(query="탐태창 웹소설 노벨피아", purpose="platform_title_search"),
            filtered_items=raw_items[:1],
            raw_items=raw_items * 3,
            filtered_out_items=[
                {"filter_reason": "blacklisted_host:example.cn"},
                {"filter_reason": "no_hangul:other"},
                {"filter_reason": "token_mismatch:other"},
                {"filter_reason": "token_mismatch:other"},
                {"filter_reason": "token_mismatch:other"},
            ],
            filter_reason_counts={"blacklisted_host": 1, "no_hangul": 1, "token_mismatch": 3},
            degraded=True,
            possible_throttle=False,
            num_results=10,
        )
        self.assertIn(reason, {"degraded_low_accepted", "low_bridge_after_filter", "foreign_noise_dominant", "official_candidate_missing"})

    def test_official_result_skips_fallback(self):
        reason = _headless_fallback_reason(
            request=SearchRequest(query="탐태창 웹소설 문피아", purpose="platform_title_search"),
            filtered_items=[
                {
                    "title": "탐관오리가 상태창을 숨김 - 문피아 웹소설",
                    "url": "https://m.munpia.com/novel/detail/372931",
                    "content": "코락스 대체역사",
                }
            ],
            raw_items=[
                {
                    "title": "탐관오리가 상태창을 숨김 - 문피아 웹소설",
                    "url": "https://m.munpia.com/novel/detail/372931",
                    "content": "코락스 대체역사",
                }
            ],
            filtered_out_items=[],
            filter_reason_counts={},
            degraded=False,
            possible_throttle=False,
            num_results=10,
        )
        self.assertIsNone(reason)

    def test_critical_official_purpose_triggers_fallback_when_official_missing(self):
        reason = _headless_fallback_reason(
            request=SearchRequest(query="회귀수선전 정식 제목", purpose="official_title_verify"),
            filtered_items=[
                {
                    "title": "회귀수선전 보고 느낀점",
                    "url": "https://arca.live/b/novelchannel/1",
                    "content": "커뮤니티 감상",
                },
                {
                    "title": "회귀수선전 관련 잡담",
                    "url": "https://gall.dcinside.com/mgallery/board/view/?id=x&no=1",
                    "content": "커뮤니티 글",
                },
            ],
            raw_items=[
                {
                    "title": "회귀수선전 보고 느낀점",
                    "url": "https://arca.live/b/novelchannel/1",
                    "content": "커뮤니티 감상",
                },
                {
                    "title": "회귀수선전 관련 잡담",
                    "url": "https://gall.dcinside.com/mgallery/board/view/?id=x&no=1",
                    "content": "커뮤니티 글",
                },
            ],
            filtered_out_items=[],
            filter_reason_counts={},
            degraded=False,
            possible_throttle=False,
            num_results=10,
        )
        self.assertEqual(reason, "official_candidate_missing")

    def test_meaning_query_skips_fallback(self):
        reason = _headless_fallback_reason(
            request=SearchRequest(query="ㅁㅁ 뜻", purpose="term_definition"),
            filtered_items=[],
            raw_items=[],
            filtered_out_items=[],
            filter_reason_counts={},
            degraded=True,
            possible_throttle=True,
            num_results=10,
        )
        self.assertIsNone(reason)

    def test_dedupe_fallback_results_by_url(self):
        rows = _dedupe_by_url(
            [
                {"title": "A", "url": "https://example.com/a#top", "content": "1"},
                {"title": "A2", "url": "https://example.com/a", "content": "2"},
                {"title": "B", "url": "https://example.com/b", "content": "3"},
            ]
        )
        self.assertEqual([row["url"] for row in rows], ["https://example.com/a#top", "https://example.com/b"])


if __name__ == "__main__":
    unittest.main()
