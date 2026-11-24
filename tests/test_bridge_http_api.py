import os
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from llm_batch.mcp_bridge import server


SEARCH_URL = "http://searxng.test:8080"
BROWSER_URL = "http://browser-search.test:8090"
SEARCH_ENDPOINT_ENV = {"SEARCHXNG_URL": SEARCH_URL, "SEARCHXNG_URLS": SEARCH_URL}


class BridgeHttpApiTest(unittest.TestCase):
    def test_search_delegates_to_searxng_with_compatible_response(self):
        env = {
            **SEARCH_ENDPOINT_ENV,
            "MCP_SEARCH_ENGINES": "naver",
            "MCP_SEARCH_FALLBACK_ENGINES": "naver",
            "MCP_SEARCH_MAX_PAGES": "1",
            "MCP_SEARCH_MAX_RETRIES": "0",
            "MCP_DIRECT_SEARCH_FALLBACK": "0",
        }
        result = {
            "title": "SearXNG",
            "url": "https://docs.searxng.org/",
            "content": "Open-source metasearch engine",
            "engine": "naver",
        }
        upstream = httpx.Response(
            200,
            request=httpx.Request("GET", f"{SEARCH_URL}/search"),
            json={"results": [result], "unresponsive_engines": []},
        )
        with (
            TestClient(server.app) as client,
            patch.dict(os.environ, env, clear=True),
            patch.object(server, "HEADLESS_SEARCH_ENABLED", False),
            patch.object(server, "_ENDPOINT_BACKOFF_UNTIL", {}),
            patch.object(server.httpx, "get", return_value=upstream) as search,
        ):
            response = client.post("/mcp/search", json={"query": "SearXNG", "num_results": 1})
            self.assertEqual(client.post("/mcp/search", json={"query": " "}).status_code, 400)
            self.assertEqual(client.post("/mcp/fetch", json={"url": result["url"]}).status_code, 404)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["results"], [result])
        self.assertFalse(payload["degraded"])
        self.assertFalse(payload["partial"])
        self.assertEqual(payload["search_dispatches"][0]["sent_engines"], ["naver"])
        search.assert_called_once()
        self.assertEqual(search.call_args.args[0], f"{SEARCH_URL}/search")

    def test_liveness_and_readiness_keep_existing_paths(self):
        with (
            TestClient(server.app) as client,
            patch.dict(os.environ, SEARCH_ENDPOINT_ENV, clear=True),
            patch.object(server, "HEADLESS_SEARCH_ENABLED", False),
            patch.object(server.httpx, "get", return_value=httpx.Response(200)) as health,
        ):
            for route in ("/health", "/healthz"):
                response = client.get(route)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["bridge"])
            health.assert_not_called()

            for route in ("/readyz", "/healthz/deep"):
                response = client.get(route)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["status"], "ok")
                self.assertTrue(response.json()["searxng"])

        self.assertEqual([call.args[0] for call in health.call_args_list], [f"{SEARCH_URL}/healthz"] * 2)

    def test_readiness_requires_healthy_browser_status(self):
        browser = f"{BROWSER_URL}/healthz"
        cases = (
            ("healthy", httpx.Response(200, json={"status": "ok"}), True),
            ("blocked", httpx.Response(200, json={"status": "blocked"}), False),
            ("missing", httpx.Response(200, json={}), False),
            ("unknown", httpx.Response(200, json={"status": "starting"}), False),
            ("non-object", httpx.Response(200, json=["ok"]), False),
            ("invalid-json", httpx.Response(200, content=b"not JSON"), False),
            ("non-200", httpx.Response(503, json={"status": "ok"}), False),
            ("connection-error", httpx.ConnectError("connection refused"), False),
        )
        with (
            TestClient(server.app) as client,
            patch.dict(os.environ, SEARCH_ENDPOINT_ENV, clear=True),
            patch.object(server, "HEADLESS_SEARCH_ENABLED", True),
            patch.object(server, "HEADLESS_SEARCH_URL", f"{BROWSER_URL}/search"),
        ):
            for route in ("/readyz", "/healthz/deep"):
                for name, browser_health, browser_ready in cases:
                    with (
                        self.subTest(route=route, browser_health=name),
                        patch.object(
                            server.httpx, "get", side_effect=[httpx.Response(503), browser_health]
                        ) as health,
                    ):
                        response = client.get(route)
                        payload = response.json()
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(payload["status"], "ok" if browser_ready else "degraded")
                        self.assertIs(payload["headless_search"], browser_ready)
                        self.assertFalse(payload["searxng"])
                        self.assertFalse(payload["direct_search_fallback"])
                        self.assertFalse(payload["direct_search_degraded_provider"])
                        self.assertEqual(
                            [call.args[0] for call in health.call_args_list],
                            [f"{SEARCH_URL}/healthz", browser],
                        )

    def test_readiness_keeps_other_routes_available_when_browser_is_blocked(self):
        cases = (
            ("searxng", 200, False),
            ("configured direct fallback", 503, True),
        )
        with (
            TestClient(server.app) as client,
            patch.object(server, "HEADLESS_SEARCH_ENABLED", True),
            patch.object(server, "HEADLESS_SEARCH_URL", f"{BROWSER_URL}/search"),
        ):
            for name, searxng_status, direct_ready in cases:
                env = {
                    **SEARCH_ENDPOINT_ENV,
                    "MCP_DIRECT_SEARCH_FALLBACK_READYZ_OK": "1" if direct_ready else "0",
                }
                with (
                    self.subTest(ready_backend=name),
                    patch.dict(os.environ, env, clear=True),
                    patch.object(
                        server.httpx, "get",
                        side_effect=[
                            httpx.Response(searxng_status),
                            httpx.Response(200, json={"status": "blocked"}),
                        ],
                    ),
                ):
                    response = client.get("/readyz")
                    payload = response.json()
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(payload["status"], "ok")
                    self.assertFalse(payload["headless_search"])
                    self.assertIs(payload["searxng"], searxng_status == 200)
                    self.assertIs(payload["direct_search_fallback"], direct_ready)
                    self.assertIs(payload["direct_search_degraded_provider"], direct_ready)
