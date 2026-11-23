import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WarpComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        docker = shutil.which("docker")
        if not docker:
            raise unittest.SkipTest("Docker Compose is unavailable")
        cls.compose = [docker, "compose"]
        version = subprocess.run(
            [*cls.compose, "version"], capture_output=True, timeout=10, check=False
        )
        if version.returncode:
            raise unittest.SkipTest("Docker Compose is unavailable")

    def render(self, *profiles):
        env = os.environ.copy()
        env.pop("COMPOSE_PROJECT_NAME", None)
        env.pop("COMPOSE_PROFILES", None)
        env["SEARXNG_SECRET"] = "compose-config-test"
        env["SEARCH_CORE_WARP_LICENSE_KEY"] = ""
        env["MCP_OPENSERP_GOOGLE_URL"] = "http://example.invalid:8081"
        rendered = subprocess.run(
            [
                *self.compose,
                "--env-file",
                os.devnull,
                "-f",
                "compose.yml",
                "-f",
                "compose.warp.yml",
                *profiles,
                "config",
                "--format",
                "json",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        return json.loads(rendered.stdout)

    def test_warp_replaces_local_ports_and_uses_project_owned_registration(self):
        config = self.render()
        services = config["services"]
        self.assertEqual(config["name"], "search-core-warp")
        self.assertNotIn("browser-search", services)
        self.assertEqual(services["searchxng"]["network_mode"], "service:warp")
        self.assertFalse(services["searchxng"].get("ports"))
        self.assertEqual(
            services["searchxng"]["depends_on"]["warp"]["condition"],
            "service_healthy",
        )
        for service, expected_port in (("warp", 19401), ("mcp-bridge", 19334)):
            published, = services[service]["ports"]
            self.assertEqual(published["host_ip"], "127.0.0.1")
            self.assertEqual(int(published["published"]), expected_port)
        self.assertEqual(
            {entry["name"] for entry in config["volumes"].values()},
            {
                "search-core-warp_warp-configuration",
                "search-core-warp_warp-registration",
            },
        )
        bridge_env = services["mcp-bridge"]["environment"]
        self.assertEqual(bridge_env["SEARCHXNG_URLS"], "http://warp:8080")
        self.assertEqual(bridge_env["MCP_DIRECT_SEARCH_FALLBACK"], "0")
        self.assertEqual(bridge_env["MCP_DISCOVER_PUBLIC_INSTANCES"], "0")
        self.assertEqual(bridge_env["MCP_OPENSERP_GOOGLE_URL"], "")

    def test_optional_browser_shares_warp_network(self):
        services = self.render("--profile", "browser")["services"]
        browser = services["browser-search"]
        self.assertEqual(browser["network_mode"], "service:warp")
        self.assertFalse(browser.get("ports"))
        self.assertEqual(browser["depends_on"]["warp"]["condition"], "service_healthy")
        self.assertEqual(
            services["mcp-bridge"]["environment"]["HEADLESS_SEARCH_URL"],
            "http://warp:8765/search",
        )
