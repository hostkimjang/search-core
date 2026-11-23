import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import search_core as sc

OLD = "searxng/searxng:2026.4.22-74f1ca203@sha256:" + "a" * 64
NEW = "searxng/searxng:2026.11.17-cf3c20177@sha256:" + "b" * 64

COMPOSE = """name: demo
services:
  searchxng:
    # previous-image:
    image: {image}
    pull_policy: missing
    ports:
      - "127.0.0.1:19400:8080"
"""


def _response(results, unresponsive=()):
    return {"ok": True, "status": 200, "elapsed_ms": 900, "data": {"results": results, "unresponsive_engines": [list(x) for x in unresponsive]}}


def _summary(hits, *, errors=None, official=None, roots=None, nonempty=None, failures=0, queries=20):
    """판정 테스트용 요약. 운영 엔진 합산 적중은 bing·naver 적중 중 큰 값으로 둔다."""
    errors, official, roots, nonempty = errors or {}, official or {}, roots or {}, nonempty or {}
    engines = {}
    for engine in sc.ENGINES:
        has_results = nonempty.get(engine, hits.get(engine, 0))
        engines[engine] = {
            "queries": queries,
            "errors": errors.get(engine, 0),
            "nonempty": has_results,
            "results": 0,
            "hits": hits.get(engine, 0),
            "official_hits": official.get(engine, 0),
            "root_urls": roots.get(engine, 0),
            "silent_empty": has_results == 0 and errors.get(engine, 0) == 0,
        }
    gated_union = max(hits.get(engine, 0) for engine in sc.GATED_ENGINES)
    return {
        "queries": queries,
        "request_failures": failures,
        "union_hits": max(hits.values()),
        "union_official_hits": 0,
        "gated_union_hits": gated_union,
        "median_latency_ms": 900,
        "engines": engines,
    }


class PinTests(unittest.TestCase):
    def test_promotion_pin_keeps_previous_version_for_rollback(self):
        text = COMPOSE.format(image=OLD)
        current, previous = sc.read_pins(text)
        self.assertEqual(current.ref, OLD)
        self.assertIsNone(previous)

        updated = sc.write_pins(text, sc.ImageRef.parse(NEW), current)
        current2, previous2 = sc.read_pins(updated)
        self.assertEqual(current2.ref, NEW)
        self.assertEqual(previous2.ref, OLD)
        # image 줄과 previous-image 줄 말고는 그대로다.
        self.assertEqual(
            [line for line in updated.splitlines() if "image" not in line],
            [line for line in text.splitlines() if "image" not in line],
        )

    def test_moving_tag_without_digest_is_rejected(self):
        with self.assertRaises(ValueError):
            sc.read_pins(COMPOSE.format(image="searxng/searxng:latest"))


class TagSelectionTests(unittest.TestCase):
    def test_latest_dated_tag_respects_minimum_age(self):
        now = dt.datetime(2026, 11, 17, 12, 0, tzinfo=dt.timezone.utc)
        tags = [
            {"name": "latest", "digest": "sha256:" + "1" * 64, "last_updated": "2026-11-17T10:00:00.000000Z"},
            {"name": "2026.11.17-cf3c20177", "digest": "sha256:" + "2" * 64, "last_updated": "2026-11-17T03:23:51.441Z"},
            {"name": "2026.11.15-2d500cb6b", "digest": "sha256:" + "3" * 64, "last_updated": "2026-11-15T08:46:20.1Z"},
            {"name": "2026.11.14-a7128d5d1", "digest": "sha256:" + "4" * 64, "last_updated": "2026-11-14T09:24:09Z"},
        ]
        settled = sc.select_latest_dated_tag(tags, now=now, min_age_hours=24)
        self.assertEqual(settled.tag, "2026.11.15-2d500cb6b")
        newest = sc.select_latest_dated_tag(tags, now=now, min_age_hours=0)
        self.assertEqual(newest.tag, "2026.11.17-cf3c20177")
        self.assertEqual(newest.digest, "sha256:" + "2" * 64)


class EvaluationTests(unittest.TestCase):
    def test_hits_are_attributed_to_each_returning_engine(self):
        expect = {"titles": ["죽었다 깨어도 수선"], "urls": ["novelpia.com/novel/233173"]}
        response = _response(
            [
                {"title": "노벨피아 - 웹소설로 꿈꾸는 세상! - 죽었다 깨어도 수선", "url": "https://novelpia.com/novel/233173", "content": "", "engines": ["bing", "naver"]},
                {"title": "죽깨수 후기", "url": "https://gall.dcinside.com/x", "content": "죽었다깨어도수선 재밌음", "engines": ["bing"]},
                {"title": "무관한 글", "url": "https://example.com", "content": "", "engines": ["naver"]},
            ],
            unresponsive=[("google", "timeout")],
        )
        record = sc.evaluate_response(response, expect)
        self.assertTrue(record["hit"])
        self.assertTrue(record["official_hit"])
        self.assertEqual(record["engines"]["bing"]["count"], 2)
        self.assertTrue(record["engines"]["naver"]["official_hit"])
        self.assertEqual(record["engines"]["google"]["error"], "timeout")
        self.assertFalse(record["engines"]["google"]["hit"])

    def test_site_root_url_is_not_an_official_detail_hit(self):
        # 2026.11.17 업스트림 naver 파서처럼 상세 URL 대신 사이트 첫 페이지를 집은 결과
        expect = {"titles": ["죽었다 깨어도 수선"], "urls": ["novelpia.com/novel/233173"]}
        response = _response([
            {"title": "노벨피아 - 웹소설로 꿈꾸는 세상! - 죽었다 깨어도 수선", "url": "https://novelpia.com/", "engines": ["naver"]},
        ])
        record = sc.evaluate_response(response, expect)
        self.assertTrue(record["engines"]["naver"]["hit"])
        self.assertFalse(record["engines"]["naver"]["official_hit"])
        self.assertEqual(record["engines"]["naver"]["root_urls"], 1)

    def test_silent_zero_engine_is_flagged(self):
        expect = {"titles": ["망겜의 성기사"]}
        records = [sc.evaluate_response(_response([{"title": "망겜의 성기사", "url": "https://series.naver.com/novel/detail.series?productNo=4075402", "engines": ["bing"]}]), expect) for _ in range(3)]
        summary = sc.summarize(records)
        self.assertTrue(summary["engines"]["google"]["silent_empty"])
        self.assertFalse(summary["engines"]["bing"]["silent_empty"])
        self.assertEqual(summary["engines"]["bing"]["official_hits"], 3)
        self.assertEqual(summary["gated_union_hits"], 3)

    def test_failed_request_counts_as_error_for_every_engine(self):
        record = sc.evaluate_response({"ok": False, "status": None, "error": "URLError"}, {"titles": ["x"]})
        summary = sc.summarize([record])
        self.assertEqual(summary["request_failures"], 1)
        self.assertTrue(all(stats["errors"] == 1 and not stats["silent_empty"] for stats in summary["engines"].values()))


class VerdictTests(unittest.TestCase):
    def test_probe_engine_captcha_is_reported_but_does_not_block(self):
        base = _summary({"google": 0, "bing": 1, "naver": 18}, official={"naver": 6})
        cand = _summary({"google": 0, "bing": 1, "naver": 18}, official={"naver": 6}, errors={"google": 20})
        verdict, reasons, notes = sc.compare_summaries(base, cand)
        self.assertEqual(verdict, "PROMOTE", reasons)
        self.assertTrue(any(note.startswith("google(관찰용)") and "오류 20" in note for note in notes))

    def test_losing_naver_hits_holds(self):
        base = _summary({"google": 0, "bing": 1, "naver": 18})
        cand = _summary({"google": 9, "bing": 1, "naver": 14})
        verdict, reasons, _ = sc.compare_summaries(base, cand)
        self.assertEqual(verdict, "HOLD")
        self.assertTrue(any("naver" in reason for reason in reasons))

    def test_one_query_variance_is_tolerated(self):
        base = _summary({"bing": 2, "naver": 18}, official={"naver": 6})
        cand = _summary({"bing": 1, "naver": 17}, official={"naver": 5})
        self.assertEqual(sc.compare_summaries(base, cand)[0], "PROMOTE")

    def test_lost_detail_urls_hold_even_when_titles_still_match(self):
        # 제목은 그대로 맞지만 URL이 사이트 첫 페이지로 바뀐 경우
        base = _summary({"bing": 1, "naver": 18}, official={"naver": 6}, roots={"naver": 0})
        cand = _summary({"bing": 1, "naver": 18}, official={"naver": 1}, roots={"naver": 120})
        verdict, reasons, _ = sc.compare_summaries(base, cand)
        self.assertEqual(verdict, "HOLD")
        self.assertTrue(any("공식 상세" in reason for reason in reasons))
        self.assertTrue(any("첫 페이지" in reason for reason in reasons))

    def test_more_gated_engine_errors_or_request_failures_hold(self):
        base = _summary({"bing": 1, "naver": 18})
        cand = _summary({"bing": 1, "naver": 18}, errors={"naver": 3})
        self.assertEqual(sc.compare_summaries(base, cand)[0], "HOLD")
        failing = _summary({"bing": 1, "naver": 18}, failures=6)
        self.assertEqual(sc.compare_summaries(base, failing)[0], "HOLD")


class TrialSettingsTests(unittest.TestCase):
    def test_trial_settings_reenable_only_google(self):
        text = "engines:\n  - name: google\n    inactive: true\n  - name: bing\n    disabled: false\n"
        updated, changed = sc.trial_settings_text(text)
        self.assertTrue(changed)
        self.assertIn("- name: google\n    inactive: false", updated)
        self.assertIn("- name: bing\n    disabled: false", updated)
        self.assertEqual(sc.trial_settings_text("engines: []\n"), ("engines: []\n", False))


class CanaryOrderTests(unittest.TestCase):
    def test_targets_alternate_first_position(self):
        calls = []

        def fake_search(url, query, *, engines, timeout):
            calls.append(url)
            return _response([])

        queries = [{"id": f"q{i}", "query": f"q{i}", "expect": {"titles": ["x"]}} for i in range(3)]
        records = sc.run_canary([("a", "A"), ("b", "B")], queries, search_fn=fake_search, sleep_fn=lambda _s: None, log=lambda _m: None)
        self.assertEqual(calls, ["A", "B", "B", "A", "A", "B"])
        self.assertEqual([r["id"] for r in records["a"]], ["q0", "q1", "q2"])


class StandaloneComposeTests(unittest.TestCase):
    def _summary(self):
        return {
            "exists": True,
            "running": True,
            "id": "owned",
            "compose_project": sc.PROJECT_NAME,
            "compose_service": sc.SERVICE_NAME,
            "compose_config_files": str(sc.COMPOSE_PATH),
        }

    def test_compose_command_fixes_project_and_definition(self):
        with patch.object(sc, "run_cmd") as run_command:
            sc.compose("up", "-d", "--no-deps", sc.SERVICE_NAME)
        command = run_command.call_args.args[0]
        self.assertEqual(command[command.index("--project-name") + 1], "search-core")
        self.assertEqual(command[command.index("-f") + 1], str(sc.REPO_ROOT / "compose.yml"))
        self.assertEqual(command[-4:], ["up", "-d", "--no-deps", "searchxng"])

    def test_rejects_foreign_projects_clones_and_overrides(self):
        local = self._summary()
        self.assertTrue(sc.owns_service(local, sc.SERVICE_NAME))
        for unowned in (
            {**local, "compose_project": "warp-shards"},
            {**local, "compose_service": "another-service"},
            {**local, "compose_config_files": str(sc.COMPOSE_PATH.parent / "another" / "compose.yml")},
            {**local, "compose_config_files": f"{sc.COMPOSE_PATH},compose.warp.yml"},
        ):
            with self.subTest(unowned=unowned), patch.object(sc, "container_summary", return_value=unowned):
                with self.assertRaisesRegex(RuntimeError, "이 복제본"):
                    sc.require_local_searxng()

    def test_rejects_container_replaced_during_comparison(self):
        with patch.object(sc, "container_summary", return_value=self._summary()):
            with self.assertRaisesRegex(RuntimeError, "교체"):
                sc.require_local_searxng(expected_id="previous")

    def test_failed_recovery_is_distinguished_from_successful_rollback(self):
        initial = COMPOSE.format(image=OLD)
        outcome = {}
        with (
            patch.object(sc, "write_text_with_newlines"),
            patch.object(sc, "container_summary", return_value=self._summary()),
            patch.object(sc, "compose"),
            patch.object(sc, "wait_healthy", return_value=False),
            patch.object(sc, "require_local_searxng", return_value={"image_digests": [sc.ImageRef.parse(OLD).digest]}),
        ):
            sc.restore_compose(initial, "\n", outcome)
        self.assertEqual(outcome["status"], "rollback_failed")

    def test_local_env_keeps_existing_secret_and_settings(self):
        with tempfile.TemporaryDirectory(prefix="search-core-env-test-") as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("HEADLESS_SEARCH_ENABLED=1", encoding="utf-8")
            self.assertTrue(sc.ensure_env_file(env_file))
            content = env_file.read_text(encoding="utf-8")
            self.assertRegex(content, r"^HEADLESS_SEARCH_ENABLED=1\nSEARXNG_SECRET=[0-9a-f]{64}\n$")
            self.assertFalse(sc.ensure_env_file(env_file))
            self.assertEqual(env_file.read_text(encoding="utf-8"), content)


if __name__ == "__main__":
    unittest.main()
