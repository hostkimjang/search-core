import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from llm_batch.mcp_bridge import openserp


def _organic(url="https://novelpia.com/novel/233173", **fields):
    return {
        "type": "organic",
        "engine": "google",
        "rank": 2,
        "url": url,
        "title": "  죽었다 깨어도   수선  ",
        "snippet": " 작품 소개\n 문구 ",
        **fields,
    }


def _envelope(*rows, **meta):
    return {
        "query": {"engines_requested": ["google"]},
        "meta": {"engines_failed": [], **meta},
        "results": list(rows),
    }


class OpenSerpAdapterTests(unittest.TestCase):
    def _search(self, response, *, base_url="http://openserp:7000", limit=10):
        with patch.object(openserp.httpx, "get", return_value=response):
            return openserp.search_google(base_url, "죽깨수 & 노벨피아", limit, timeout_sec=3)

    def test_single_request_uses_first_page_and_does_not_resolve_or_extract(self):
        response = httpx.Response(200, json=_envelope(_organic()))
        with patch.object(openserp.httpx, "get", return_value=response) as get:
            openserp.search_google("http://openserp:7000/", "죽깨수 & 노벨피아", 25, timeout_sec=3)

        get.assert_called_once_with(
            "http://openserp:7000/google/search",
            params={
                "text": "죽깨수 & 노벨피아",
                "lang": "ko",
                "region": "KR",
                "limit": 10,
                "format": "json",
                "features": "false",
                "resolve_urls": "false",
                "extract": "0",
            },
            headers={"Accept": "application/json"},
            timeout=3,
            follow_redirects=False,
            trust_env=False,
        )

    def test_results_use_only_valid_organic_google_destinations(self):
        response = httpx.Response(
            200,
            json=_envelope(
                _organic(type="ad"),
                _organic(type="featured_snippet"),
                _organic("javascript:alert(1)"),
                _organic("https://www.google.co.kr/goto?url=wrapped"),
                _organic("https://name:pass@example.com/"),
                _organic(),
                _organic("https://page.kakao.com/content/12345", snippet=None),
            ),
        )
        self.assertEqual(
            self._search(response, limit=1),
            [{
                "url": "https://novelpia.com/novel/233173",
                "title": "죽었다 깨어도 수선",
                "content": "작품 소개 문구",
                "engine": "openserp google",
                "engines": ["openserp google"],
                "rank": 2,
            }],
        )

    def test_normal_empty_envelope_and_explicit_no_results(self):
        self.assertEqual(self._search(httpx.Response(200, json=_envelope())), [])
        self.assertEqual(
            self._search(httpx.Response(404, json={"error": "empty_result", "code": 404})),
            [],
        )

    def test_only_wrapped_links_are_not_clean_empty(self):
        response = httpx.Response(200, json=_envelope(_organic("https://www.google.com/goto?url=token")))
        with self.assertRaises(openserp.OpenSerpError) as raised:
            self._search(response)
        self.assertEqual(raised.exception.code, "no_usable_results")

    def test_rejects_incorrect_engine_and_incomplete_response(self):
        cases = (
            ("unexpected_engine", httpx.Response(200, json=_envelope(_organic(engine="bing")))),
            (
                "unexpected_engine",
                httpx.Response(200, json=_envelope(), headers={"X-Fallback-Engine": "bing"}),
            ),
            ("incomplete_response", httpx.Response(200, json=_envelope(engines_failed=["google"]))),
            ("incomplete_response", httpx.Response(200, json=_envelope(_organic(), partial=True))),
        )
        for code, response in cases:
            with self.subTest(code=code), self.assertRaises(openserp.OpenSerpError) as raised:
                self._search(response)
            self.assertEqual(raised.exception.code, code)

    def test_invalid_payload_is_not_interpreted_as_empty(self):
        for response in (
            httpx.Response(200, text="<html></html>"),
            httpx.Response(200, json=[]),
            httpx.Response(200, json={"results": []}),
            httpx.Response(200, json={**_envelope(), "results": None}),
        ):
            with self.subTest(response=response), self.assertRaises(openserp.OpenSerpError) as raised:
                self._search(response)
            self.assertEqual(raised.exception.code, "malformed_response")

    def test_classifies_upstream_http_and_parser_errors(self):
        for status, kind, expected in (
            (302, None, "http_error"),
            (403, "blocked", "blocked"),
            (429, "captcha_detected", "captcha_detected"),
            (429, "blocked", "rate_limited"),
            (502, "parser_failure", "parser_failure"),
            (503, "circuit_open", "circuit_open"),
            (503, None, "upstream_error"),
            (504, "search_timeout", "timeout"),
            (429, "empty_result", "rate_limited"),
        ):
            response = httpx.Response(status, json={"error": kind})
            with self.subTest(status=status, kind=kind), self.assertRaises(openserp.OpenSerpError) as raised:
                self._search(response)
            self.assertEqual(raised.exception.code, expected)
            self.assertIsNone(raised.exception.retry_after_sec)

    def test_retry_after_seconds_and_http_date(self):
        now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
        cases = [(" 75 ", 75.0), ("Mon, 23 Nov 2026 12:01:00 GMT", 60.0), ("garbage", None)]
        with patch.object(openserp, "datetime") as clock:
            clock.now.return_value = now
            for value, expected in cases:
                response = httpx.Response(429, headers={"Retry-After": value})
                with self.subTest(value=value), self.assertRaises(openserp.OpenSerpError) as raised:
                    self._search(response)
                self.assertEqual(raised.exception.retry_after_sec, expected)

    def test_timeout_and_transport_error_do_not_retry(self):
        for error, code in (
            (httpx.ReadTimeout("request timed out"), "timeout"),
            (httpx.ConnectError("connection refused"), "transport_error"),
        ):
            with self.subTest(code=code), patch.object(openserp.httpx, "get", side_effect=error) as get:
                with self.assertRaises(openserp.OpenSerpError) as raised:
                    openserp.search_google("http://openserp:7000", "example", 2, timeout_sec=3)
                self.assertEqual(raised.exception.code, code)
                get.assert_called_once()

    def test_base_url_requires_credential_free_http_origin(self):
        for base_url in (
            "file:///tmp",
            "http://",
            "http://user:secret@openserp:7000",
            "https://openserp:7000/other",
            "http://openserp:7000/?other=value",
            "http://openserp:7000/#fragment",
            "http://openserp:99999",
        ):
            with self.subTest(base_url=base_url), patch.object(openserp.httpx, "get") as get:
                with self.assertRaises(openserp.OpenSerpError) as raised:
                    openserp.search_google(base_url, "example", 2, timeout_sec=3)
                self.assertEqual(raised.exception.code, "invalid_base_url")
                get.assert_not_called()
