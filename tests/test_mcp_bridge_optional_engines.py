import io
import json
import os
import unittest
from unittest.mock import patch

import httpx

from llm_batch.mcp_bridge import server


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.content = b"{}"

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


_BASE_ENV = {
    "SEARCHXNG_URL": "http://searxng.test:8080",
    "SEARCHXNG_URLS": "http://searxng.test:8080",
    "MCP_SEARCH_ENGINES": "naver,google cse",
    "MCP_SEARCH_FALLBACK_ENGINES": "naver,google cse",
    "MCP_SEARCH_MAX_RETRIES": "0",
    "MCP_SEARCH_MAX_PAGES": "1",
    "MCP_SEARCH_RETRY_ON_EMPTY": "0",
    "MCP_SEARCH_SOFT_FAIL": "0",
    "MCP_SEARCH_TIMEOUT_SEC": "20",
    "MCP_SEARCH_OPTIONAL_BUCKET": "8",
    "MCP_OPENSERP_GOOGLE_URL": "",
    "MCP_OPENSERP_GOOGLE_TIMEOUT_SEC": "5",
    "HEADLESS_SEARCH_ENABLED": "0",
    "MCP_DIRECT_SEARCH_FALLBACK": "0",
    "MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY": "0",
    "MCP_DISCOVER_PUBLIC_INSTANCES": "0",
}

_RESULTS = [
    {
        "title": "죽었다 깨어도 수선 - 노벨피아",
        "url": "https://novelpia.com/novel/233173",
        "content": "죽깨수 웹소설",
        "engine": "naver",
        "engines": ["naver"],
    }
]

_SUSPENDED = ["google cse", "Suspended: too many requests"]
_GOOGLE_URL = "http://openserp.test:7000"
_GOOGLE_ENGINE = "openserp google"


class McpBridgeOptionalEngineTest(unittest.TestCase):
    """보조 엔진(MCP_SEARCH_OPTIONAL_ENGINES)의 정지가 검색 실패로 번지지 않고, 예산과 쿨다운이 지켜지는지 본다."""

    def setUp(self):
        for name, value in (
            ("_OPTIONAL_ENGINE_STATE", {}),
            ("_ENDPOINT_BACKOFF_UNTIL", {}),
            ("HEADLESS_SEARCH_ENABLED", False),
            ("_HEADLESS_BACKOFF_UNTIL", 0.0),
        ):
            mocked = patch.object(server, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def _search(self, unresponsive, optional=None, extra_env=None):
        env = dict(_BASE_ENV)
        if optional is not None:
            env["MCP_SEARCH_OPTIONAL_ENGINES"] = optional
        env.update(extra_env or {})
        payload = {"results": list(_RESULTS), "unresponsive_engines": unresponsive}
        with patch.dict(os.environ, env, clear=False):
            if optional is None:
                os.environ.pop("MCP_SEARCH_OPTIONAL_ENGINES", None)
            with patch.object(server.httpx, "get", return_value=_FakeResponse(payload)) as mocked:
                out = server.mcp_search(
                    server.SearchRequest(query="죽깨수", num_results=10, purpose="title_anchor_exact_probe")
                )
        return out, mocked.call_args.kwargs["params"]["engines"]

    def _dispatch(self, responses, *, extra_env=None, num_results=10):
        env = {
            **_BASE_ENV,
            "MCP_SEARCH_OPTIONAL_ENGINES": "google cse",
            **(extra_env or {}),
        }
        with (
            patch.dict(os.environ, env, clear=False),
            patch.object(server.httpx, "get", side_effect=responses) as get,
            patch.object(server.time, "sleep"),
        ):
            result = server.mcp_search(
                server.SearchRequest(query="죽깨수", num_results=num_results, purpose="title_anchor_exact_probe")
            )
        return result, [call.kwargs["params"] for call in get.call_args_list]

    def test_optional_engine_suspension_is_not_degraded(self):
        out, _ = self._search([_SUSPENDED], optional="google cse")

        self.assertFalse(out["degraded"])
        self.assertEqual(out["unresponsive_engines"], [])
        self.assertEqual(out["optional_unresponsive_engines"], [_SUSPENDED])

    def test_without_optional_setting_behavior_is_unchanged(self):
        out, engines = self._search([_SUSPENDED])

        self.assertTrue(out["degraded"])
        self.assertEqual(out["unresponsive_engines"], [_SUSPENDED])
        self.assertEqual(out["optional_unresponsive_engines"], [])
        self.assertEqual(engines, "naver,google cse")

    def test_core_engine_failure_still_degrades(self):
        out, _ = self._search([["naver", "timeout"], _SUSPENDED], optional="google cse")

        self.assertTrue(out["degraded"])
        self.assertEqual(out["unresponsive_engines"], [["naver", "timeout"]])
        self.assertEqual(out["optional_unresponsive_engines"], [_SUSPENDED])

    def test_budget_drops_optional_engine_when_tokens_run_out(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "2", "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600"}
        sent = [self._search([], optional="google cse", extra_env=env)[1] for _ in range(3)]
        out, _ = self._search([], optional="google cse", extra_env=env)

        self.assertEqual(sent, ["naver,google cse", "naver,google cse", "naver"])
        self.assertEqual(out["optional_engines_skipped"][0]["engine"], "google cse")
        self.assertEqual(out["optional_engines_skipped"][0]["reason"], "budget")
        self.assertFalse(out["degraded"])

    def test_failure_starts_cooldown_until_it_expires(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "0", "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "600"}
        clock = [1000.0]
        with patch.object(server, "_optional_now", side_effect=lambda: clock[0]):
            _, first = self._search([_SUSPENDED], optional="google cse", extra_env=env)
            out, second = self._search([], optional="google cse", extra_env=env)
            clock[0] += 601
            _, third = self._search([], optional="google cse", extra_env=env)

        self.assertEqual(first, "naver,google cse")
        self.assertEqual(second, "naver")
        self.assertEqual(out["optional_engines_skipped"][0]["reason"], "cooldown")
        self.assertEqual(third, "naver,google cse")
        self.assertEqual(server._OPTIONAL_ENGINE_STATE["google cse"]["failures"], 0)

    def test_each_search_logs_optional_engine_usage_as_json(self):
        env = {"MCP_SEARCH_OPTIONAL_BUCKET": "1", "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600"}
        with patch.object(server.sys, "stderr", new_callable=io.StringIO) as err:
            self._search([_SUSPENDED], optional="google cse", extra_env=env)
            self._search([], optional="google cse", extra_env=env)
        prefix = "[mcp-bridge] optional engines: "
        records = [json.loads(line[len(prefix):]) for line in err.getvalue().splitlines() if line.startswith(prefix)]

        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["used"], ["google cse"])
        self.assertEqual(records[0]["failed"][0][0], "google cse")
        self.assertEqual(records[1]["used"], [])
        self.assertEqual(records[1]["skipped"][0]["engine"], "google cse")
        self.assertIn(records[1]["skipped"][0]["reason"], {"budget", "cooldown"})

    def test_second_page_reserves_its_own_optional_engine_budget(self):
        result, requests = self._dispatch(
            [_FakeResponse({"results": list(_RESULTS)}), _FakeResponse({"results": []})],
            extra_env={
                "MCP_SEARCH_MAX_PAGES": "2",
                "MCP_SEARCH_OPTIONAL_BUCKET": "1",
                "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600",
            },
        )
        self.assertEqual(
            [(params["pageno"], params["engines"]) for params in requests],
            [("1", "naver,google cse"), ("2", "naver")],
        )
        self.assertFalse(result["degraded"])
        self.assertEqual(result["optional_engines_skipped"][0]["page"], 2)
        self.assertEqual(result["optional_engines_skipped"][0]["reason"], "budget")

    def test_second_page_errors_keep_first_page_and_start_optional_cooldown(self):
        naver_timeout = ["naver", "timeout"]
        with patch.object(server, "_optional_now", return_value=1000.0):
            result, requests = self._dispatch(
                [
                    _FakeResponse({"results": list(_RESULTS)}),
                    _FakeResponse({"results": [], "unresponsive_engines": [naver_timeout, _SUSPENDED]}),
                ],
                extra_env={
                    "MCP_SEARCH_MAX_PAGES": "2",
                    "MCP_SEARCH_OPTIONAL_BUCKET": "2",
                    "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "200",
                },
            )
        self.assertEqual([params["engines"] for params in requests], ["naver,google cse"] * 2)
        self.assertEqual([row["url"] for row in result["results"]], [_RESULTS[0]["url"]])
        self.assertTrue(result["partial"])
        self.assertTrue(result["degraded"])
        self.assertEqual(result["unresponsive_engines"], [naver_timeout])
        self.assertEqual(result["optional_unresponsive_engines"], [_SUSPENDED])
        self.assertEqual(result["search_dispatches"][1]["unresponsive_engines"], [naver_timeout])
        self.assertEqual(server._OPTIONAL_ENGINE_STATE["google cse"]["cooldown_until"], 1200.0)

    def test_all_engines_in_cooldown_skip_search_and_fallbacks(self):
        env = {
            "MCP_SEARCH_ENGINES": "google cse",
            "MCP_SEARCH_FALLBACK_ENGINES": "google cse",
            "MCP_DIRECT_SEARCH_FALLBACK": "1",
        }
        with patch.object(server, "_optional_now", return_value=1000.0):
            self._dispatch(
                [_FakeResponse({"results": [], "unresponsive_engines": [_SUSPENDED]})],
                extra_env={**env, "MCP_DIRECT_SEARCH_FALLBACK": "0"},
            )
            with (
                patch.object(server, "HEADLESS_SEARCH_ENABLED", True),
                patch.object(server, "_call_headless_search") as headless,
                patch.object(server, "_call_direct_search_fallback") as direct,
            ):
                result, requests = self._dispatch([], extra_env=env)
                headless.assert_not_called()
                direct.assert_not_called()
        self.assertEqual(requests, [])
        self.assertTrue(result["degraded"])
        self.assertEqual(result["engine_errors"], ["no_eligible_searxng_engines"])
        self.assertEqual(result["search_dispatches"][0]["status"], "skipped")
        self.assertEqual(result["optional_engines_skipped"][0]["reason"], "cooldown")

    def test_retry_after_http_503_reserves_optional_engine_budget_again(self):
        unavailable = httpx.Response(503, request=httpx.Request("GET", "http://searxng.test:8080/search"))
        result, requests = self._dispatch(
            [unavailable, _FakeResponse({"results": list(_RESULTS)})],
            extra_env={
                "MCP_SEARCH_MAX_RETRIES": "1",
                "MCP_SEARCH_OPTIONAL_BUCKET": "1",
                "MCP_SEARCH_OPTIONAL_REFILL_SEC": "3600",
            },
        )
        self.assertEqual([params["engines"] for params in requests], ["naver,google cse", "naver"])
        self.assertEqual(result["retry_count"], 1)
        self.assertEqual(result["search_dispatches"][0]["http_status"], 503)
        self.assertEqual(result["optional_engines_skipped"][0]["attempt"], 2)

    def test_openserp_replaces_searxng_google_engines_when_opted_in(self):
        google_result = {
            **_RESULTS[0],
            "url": "https://gall.dcinside.com/mgallery/board/view/?id=genrenovel&no=12345",
            "engine": _GOOGLE_ENGINE,
            "engines": [_GOOGLE_ENGINE],
        }
        with patch.object(server, "search_openserp_google", return_value=[google_result]) as google:
            result, requests = self._dispatch(
                [_FakeResponse({"results": list(_RESULTS)})],
                extra_env={
                    "MCP_OPENSERP_GOOGLE_URL": _GOOGLE_URL,
                    "MCP_SEARCH_ENGINES": "google,naver,google cse",
                },
                num_results=2,
            )
        google.assert_called_once_with(_GOOGLE_URL, "죽깨수", 2, timeout_sec=5.0)
        self.assertEqual([params["engines"] for params in requests], ["naver"])
        self.assertEqual([row["engine"] for row in result["results"]], ["naver", _GOOGLE_ENGINE])
        self.assertEqual([row["provider"] for row in result["search_dispatches"]], ["searxng", "openserp"])

    def test_openserp_throttle_honors_retry_after_and_leaves_naver_clean(self):
        error = server.OpenSerpError("rate_limited", retry_after_sec=120)
        env = {
            "MCP_OPENSERP_GOOGLE_URL": _GOOGLE_URL,
            "MCP_SEARCH_OPTIONAL_COOLDOWN_SEC": "30",
            "MCP_SEARCH_OPTIONAL_COOLDOWN_MAX_SEC": "60",
        }
        clock = [1000.0]
        with (
            patch.object(server, "search_openserp_google", side_effect=error) as google,
            patch.object(server, "_optional_now", side_effect=lambda: clock[0]),
        ):
            first, _ = self._dispatch([_FakeResponse({"results": list(_RESULTS)})], extra_env=env)
            clock[0] += 61.0
            second, _ = self._dispatch([_FakeResponse({"results": list(_RESULTS)})], extra_env=env)
            google.assert_called_once()
        for result in (first, second):
            self.assertFalse(result["degraded"])
            self.assertEqual([row["engine"] for row in result["results"]], ["naver"])
        self.assertEqual(first["optional_unresponsive_engines"], [[_GOOGLE_ENGINE, "rate_limited"]])
        self.assertEqual(second["optional_engines_skipped"][0]["reason"], "cooldown")
        self.assertEqual(second["optional_engines_skipped"][0]["retry_after_sec"], 59.0)

    def test_openserp_disabled_keeps_the_configured_searxng_engines(self):
        with patch.object(server, "search_openserp_google") as google:
            result, requests = self._dispatch(
                [_FakeResponse({"results": list(_RESULTS)})],
                extra_env={"MCP_SEARCH_ENGINES": "google,naver,google cse"},
            )
            google.assert_not_called()
        self.assertEqual([params["engines"] for params in requests], ["google,naver,google cse"])
        self.assertEqual([row["provider"] for row in result["search_dispatches"]], ["searxng"])

    def test_openserp_busy_worker_skips_without_spending_budget(self):
        records = []
        with (
            patch.object(server, "_OPENSERP_GOOGLE_LOCK") as lock,
            patch.object(server, "search_openserp_google") as google,
        ):
            lock.acquire.return_value = False
            result = server._dispatch_openserp_google(_GOOGLE_URL, "죽깨수", 2, 5.0, records)
            lock.acquire.assert_called_once_with(blocking=False)
            lock.release.assert_not_called()
            google.assert_not_called()
        self.assertEqual(result, [])
        self.assertEqual(records[0]["status"], "skipped")
        self.assertEqual(records[0]["optional_skipped"], [{"engine": _GOOGLE_ENGINE, "reason": "busy"}])
        self.assertEqual(server._OPTIONAL_ENGINE_STATE, {})

    def test_openserp_under_100ms_remaining_skips_without_spending_budget(self):
        records = []
        with patch.object(server, "search_openserp_google") as google:
            result = server._dispatch_openserp_google(_GOOGLE_URL, "죽깨수", 2, 0.09, records)
            google.assert_not_called()
        self.assertEqual(result, [])
        self.assertEqual(records[0]["status"], "skipped")
        self.assertEqual(records[0]["optional_skipped"], [{"engine": _GOOGLE_ENGINE, "reason": "deadline"}])
        self.assertEqual(server._OPTIONAL_ENGINE_STATE, {})


if __name__ == "__main__":
    unittest.main()
