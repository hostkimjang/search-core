import os
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from llm_batch.mcp_bridge import server


SEARCH_URL = "http://searxng.test:8080"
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
