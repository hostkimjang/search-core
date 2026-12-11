"""솔버 스택 접목 계층 단위 시험 — 감지·정규화·게이트 정책·영속화·장부·체인 연결.

저장소 테스트 체계(unittest)에 맞췄다. 키트 자체의 시험은 원본 워크스페이스(solver-kit/)에
있고, 이 파일은 브리지 접목 계층(solver_gate)과 키트와의 경계를 고정한다.
기본 off 불변 계약(test_default_env_disables_gate 등)과 재시작 연속성(카운터·잔여 복원)을
포함한다 — 후자는 키트 보고서가 요구한 회귀 지점이다.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from llm_batch.mcp_bridge import solver_gate as sg
from llm_batch.solverkit import StubElement, StubPage, StubResponse
from llm_batch.solverkit.chain import SolverSettings
from llm_batch.solverkit.classify import ProviderConfig
from llm_batch.solverkit.ledger import JsonlLedger
from llm_batch.solverkit.persist import GateStore


class _Clock:
    """조작 가능한 시계 — mono/wall을 같은 간격으로 옮긴다(키트 시계 계약 시험용)."""

    def __init__(self, mono: float = 1000.0, wall: float = 1_000_000.0) -> None:
        self.mono = mono
        self.wall = wall

    def mono_now(self) -> float:
        return self.mono

    def wall_now(self) -> float:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds


def _make_gate(clock: _Clock, *, enabled: bool = True, ledger=None, settings=None, **kwargs) -> sg.SolverGate:
    kwargs.setdefault("strike_threshold", 2)
    kwargs.setdefault("cooldown_sec", 100.0)
    kwargs.setdefault("cooldown_max_sec", 1000.0)
    kwargs.setdefault("circuit_failures", 3)
    return sg.SolverGate(
        enabled=enabled, ledger=ledger, settings=settings,
        clock=clock.mono_now, wall=clock.wall_now, **kwargs,
    )


def _settings(*, vision: bool = True, configured: bool = True) -> SolverSettings:
    provider = ProviderConfig(
        base_url="http://vlm.test/v1" if configured else "",
        model="qwen-test" if configured else "",
        vision=vision,
    )
    return SolverSettings(enabled=True, budget_s=20.0, retry_jitter_s=0.0, provider=provider)


class DetectionTest(unittest.TestCase):
    def test_google_sorry_preset_is_preserved(self):
        self.assertEqual(
            sg.detect_engine_block("google", url="https://sorry.google.com/sorry/search"), "captcha_sorry")
        self.assertEqual(
            sg.detect_engine_block("google", url="https://www.google.com/sorry/x"), "captcha_sorry")

    def test_engine_text_markers(self):
        self.assertEqual(sg.detect_engine_block("bing", text="Please solve the captcha"), "captcha_text")
        self.assertEqual(sg.detect_engine_block("naver", text="captcha required"), "captcha_text")
        self.assertIsNone(sg.detect_engine_block("naver", text="정상적인 검색 결과"))

    def test_universal_block_text_and_consent(self):
        self.assertEqual(
            sg.detect_engine_block("bing", text="We detected unusual traffic from your network"), "captcha_text")
        self.assertEqual(sg.detect_engine_block("google", url="https://consent.google.com/x"), "consent_wall")

    def test_http_status_and_unresponsive_signals(self):
        self.assertEqual(sg.detect_engine_block("bing", http_status=429), "http_429_rate_limit")
        self.assertEqual(sg.detect_engine_block("naver", http_status=403), "http_403_access_denied")
        self.assertEqual(sg.detect_engine_block("bing", unresponsive_detail="timeout"), "engine_unresponsive")
        self.assertIsNone(sg.detect_engine_block("bing", http_status=200))

    def test_env_signals_extend_per_engine(self):
        env = {"MCP_SOLVER_BLOCK_SIGNALS": json.dumps({
            "duckduckgo": {"text_markers": ["anomaly detected"]},
            "bing": {"text_markers": ["custom bing mark"], "url_path_prefixes": ["/check"]},
        })}
        with patch.dict(os.environ, env, clear=False):
            signals = sg.load_engine_signals()
        self.assertEqual(signals["duckduckgo"].text_markers, ("anomaly detected",))
        self.assertEqual(signals["bing"].text_markers, ("custom bing mark",))
        self.assertEqual(signals["bing"].url_path_prefixes, ("/check",))
        self.assertEqual(
            sg.detect_engine_block("duckduckgo", text="page says anomaly detected", signals=signals), "captcha_text")
        self.assertEqual(
            sg.detect_engine_block("bing", url="https://www.bing.com/check/x", signals=signals), "captcha_text")

    def test_invalid_signal_json_falls_back_to_defaults(self):
        with patch.dict(os.environ, {"MCP_SOLVER_BLOCK_SIGNALS": "{not json"}, clear=False):
            signals = sg.load_engine_signals()
        self.assertEqual(set(signals), set(sg.DEFAULT_ENGINE_SIGNALS))


class GatePolicyTest(unittest.TestCase):
    def test_disabled_gate_is_complete_noop(self):
        clock = _Clock()
        gate = _make_gate(clock, enabled=False)
        gate.observe_unresponsive("bing", "timeout")
        gate.observe_http_status("http://ep.test", 429)
        gate.observe_soft_throttle("http://ep.test")
        gate.record_escalation("bing", "captcha_pending")
        self.assertEqual(gate.gated_engines("bing,naver"), ("bing,naver", []))
        self.assertEqual(gate.blocked_routes(), [])
        self.assertEqual(gate.status()["routes"], {})
        self.assertFalse(gate.status()["enabled"])

    def test_first_signal_cools_route_and_repeats_grow_exponentially(self):
        clock = _Clock()
        gate = _make_gate(clock)
        self.assertEqual(gate.gated_engines("bing,naver"), ("bing,naver", []))
        gate.observe_unresponsive("bing", "timeout")
        kept, dropped = gate.gated_engines("bing,naver")
        self.assertEqual(kept, "naver")
        self.assertEqual(dropped[0]["engine"], "bing")
        self.assertEqual(dropped[0]["reason"], "engine_unresponsive")
        self.assertAlmostEqual(dropped[0]["retry_after_sec"], 100.0)
        gate.observe_unresponsive("bing", "timeout")
        self.assertAlmostEqual(gate.gated_engines("bing,naver")[1][0]["retry_after_sec"], 200.0)
        for _ in range(10):
            gate.observe_unresponsive("bing", "timeout")
        self.assertLessEqual(gate.gated_engines("bing,naver")[1][0]["retry_after_sec"], 1000.0)

    def test_success_resets_counters_and_clears_block(self):
        clock = _Clock()
        gate = _make_gate(clock)
        gate.observe_unresponsive("bing", "timeout")
        gate.observe_unresponsive("bing", "timeout")
        self.assertNotEqual(gate.gated_engines("bing,naver")[0], "bing,naver")
        gate.observe_success("bing")
        self.assertEqual(gate.gated_engines("bing,naver"), ("bing,naver", []))
        self.assertEqual(gate.status()["routes"]["bing"]["strikes"], 0)

    def test_circuit_opens_then_half_open_probe_closes_or_reopens(self):
        clock = _Clock()
        gate = _make_gate(clock)
        for _ in range(3):
            gate.observe_unresponsive("google", "timeout")
        circuit = gate.status()["routes"]["google"]["circuit"]
        self.assertEqual(circuit["state"], "open")
        self.assertEqual(circuit["failures"], 3)
        # 오픈 중에는 추가 신호가 지수 증가 없이 연장만 한다(폭주 방지).
        before = gate.status()["routes"]["google"]["circuit"]["open_remaining_s"]
        gate.observe_unresponsive("google", "timeout")
        after = gate.status()["routes"]["google"]["circuit"]["open_remaining_s"]
        self.assertGreaterEqual(after, before - 1.0)
        self.assertEqual(gate.status()["routes"]["google"]["circuit"]["generation"], 1)
        # 만료 후 프로브 1회 허용 → 성공하면 닫힌다.
        clock.advance(1001.0)
        self.assertEqual(gate.gated_engines("google,naver"), ("google,naver", []))
        gate.observe_success("google")
        self.assertNotIn("circuit", gate.status()["routes"]["google"])
        # 다시opened 경우 generation이 누적된다.
        for _ in range(3):
            gate.observe_unresponsive("google", "timeout")
        clock.advance(1001.0)
        gate.observe_unresponsive("google", "timeout")  # 프로브 실패 → 재오픈
        self.assertEqual(gate.status()["routes"]["google"]["circuit"]["state"], "open")
        self.assertGreaterEqual(gate.status()["routes"]["google"]["circuit"]["generation"], 2)

    def test_all_gated_bypasses_to_avoid_dead_search(self):
        clock = _Clock()
        gate = _make_gate(clock)
        gate.observe_unresponsive("bing", "timeout")
        gate.observe_unresponsive("naver", "timeout")
        kept, dropped = gate.gated_engines("bing,naver")
        self.assertEqual(kept, "bing,naver")  # 다 막히면 우회(가용성 우선)
        self.assertEqual(dropped, [])

    def test_soft_throttle_uses_threshold_without_circuit(self):
        clock = _Clock()
        gate = _make_gate(clock)
        gate.observe_soft_throttle("http://ep.test")
        self.assertIsNone(gate._route_gate_info("http://ep.test", clock.mono))
        gate.observe_soft_throttle("http://ep.test")
        info = gate._route_gate_info("http://ep.test", clock.mono)
        self.assertIsNotNone(info)
        self.assertEqual(info[0], "soft_throttle")
        self.assertNotIn("circuit", gate.status()["routes"]["http://ep.test"])

    def test_blocked_routes_lists_active_hard_blocks_only(self):
        clock = _Clock()
        gate = _make_gate(clock)
        gate.observe_unresponsive("bing", "timeout")
        gate.observe_soft_throttle("http://ep.test")
        self.assertEqual(gate.blocked_routes(), [("bing", "engine_unresponsive")])
        clock.advance(101.0)
        self.assertEqual(gate.blocked_routes(), [])

    def test_gated_endpoints_filter_and_bypass(self):
        clock = _Clock()
        gate = _make_gate(clock)
        urls = ["http://a.test:8080", "http://b.test:8080"]
        self.assertEqual(gate.gated_endpoints(urls), (urls, []))
        gate.observe_http_status("http://a.test:8080", 429)
        kept, dropped = gate.gated_endpoints(urls)
        self.assertEqual(kept, ["http://b.test:8080"])
        self.assertEqual(dropped[0]["endpoint"], "http://a.test:8080")
        self.assertEqual(dropped[0]["reason"], "http_429_rate_limit")
        # 다 막히면 우회(가용성 우선)
        gate.observe_http_status("http://b.test:8080", 429)
        self.assertEqual(gate.gated_endpoints(urls), (urls, []))

    def test_soft_throttle_gates_endpoint_route(self):
        clock = _Clock()
        gate = _make_gate(clock)
        gate.observe_soft_throttle("http://ep.test")
        gate.observe_soft_throttle("http://ep.test")
        kept, dropped = gate.gated_endpoints(["http://ep.test", "http://other.test"])
        self.assertEqual(kept, ["http://other.test"])
        self.assertEqual(dropped[0]["reason"], "soft_throttle")


class PersistenceTest(unittest.TestCase):
    def test_restart_continuity_keeps_strikes_and_cooldown(self):
        """키트 보고서가 요구한 재시작 연속성 회귀 — 카운터·잔여가 재시작 후 살아 있다."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gate.sqlite")
            clock_a = _Clock(mono=1000.0, wall=1_000_000.0)
            gate_a = _make_gate(clock_a, store=GateStore(path))
            gate_a.observe_unresponsive("bing", "timeout")
            gate_a.observe_unresponsive("bing", "timeout")  # strikes=2, 차단 잔여 200초
            self.assertTrue(gate_a.final_flush())

            clock_b = _Clock(mono=1030.0, wall=1_000_030.0)  # 30초 경과만 가정
            gate_b = _make_gate(clock_b, store=GateStore(path))
            self.assertEqual(gate_b.restore(), 1)
            kept, dropped = gate_b.gated_engines("bing,naver")
            self.assertEqual(kept, "naver")
            self.assertAlmostEqual(dropped[0]["retry_after_sec"], 170.0)  # 200-30
            self.assertEqual(gate_b.status()["routes"]["bing"]["strikes"], 2)

    def test_expired_state_is_dropped_on_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gate.sqlite")
            clock_a = _Clock(mono=1000.0, wall=1_000_000.0)
            gate_a = _make_gate(clock_a, store=GateStore(path))
            gate_a.observe_unresponsive("bing", "timeout")
            gate_a.final_flush()

            clock_b = _Clock(mono=2000.0, wall=1_001_000.0)  # 쿨다운(100초) 종료 후
            gate_b = _make_gate(clock_b, store=GateStore(path))
            gate_b.restore()
            self.assertEqual(gate_b.gated_engines("bing,naver"), ("bing,naver", []))
            self.assertEqual(gate_b.status()["routes"]["bing"]["strikes"], 1)  # 카운터는 보존

    def test_corrupted_row_does_not_block_other_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "gate.sqlite")
            clock = _Clock()
            gate = _make_gate(clock, store=GateStore(path))
            gate.observe_unresponsive("bing", "timeout")
            gate.observe_unresponsive("naver", "timeout")
            gate.final_flush()
            connection = sqlite3.connect(path)
            connection.execute("UPDATE gate_state SET state_json = 'not json' WHERE route = 'bing'")
            connection.commit()
            connection.close()

            gate2 = _make_gate(_Clock(mono=1010.0, wall=1_000_010.0), store=GateStore(path))
            self.assertEqual(gate2.restore(), 1)
            self.assertIn("naver", gate2.export()["routes"])
            self.assertNotIn("bing", gate2.export()["routes"])

    def test_store_failure_degrades_to_memory_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "afile")
            with open(blocker, "w", encoding="utf-8") as handle:
                handle.write("x")
            store = GateStore(os.path.join(blocker, "gate.sqlite"))  # 부모가 파일 → 생성 실패
            gate = _make_gate(_Clock(), store=store)
            gate.observe_unresponsive("bing", "timeout")
            self.assertFalse(gate.final_flush())  # 예외 없이 False + 강등
            self.assertTrue(gate.status()["persist"]["degraded"])


class LedgerTest(unittest.TestCase):
    def test_gate_events_are_written_with_lab_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = JsonlLedger(tmp)
            gate = _make_gate(_Clock(), ledger=ledger)
            gate.observe_unresponsive("bing", "timeout")
            rows = ledger.read("attempts.jsonl")
            self.assertEqual(len(rows), 1)
            row = rows[0]
            for field in ("ts_utc", "aid", "mode", "outcome", "rounds", "timeline", "duration_s"):
                self.assertIn(field, row)
            self.assertEqual(row["mode"], "solver_gate")
            self.assertEqual(row["aid"], "bing")
            self.assertEqual(row["block_type"], "engine_unresponsive")
            self.assertEqual(row["normalized_block"], "other")  # 인프라 계열 오류는 그대로 둔다(키트 규약)
            self.assertEqual(row["block_path"], "searxng")

    def test_browser_report_records_browser_path_and_engine_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = JsonlLedger(tmp)
            gate = _make_gate(_Clock(), ledger=ledger)
            gate.observe_unresponsive("google", detail="headless blocked (provider=cloak)", source="browser")
            row = ledger.read("attempts.jsonl")[0]
            self.assertEqual(row["block_path"], "browser")
            self.assertEqual(row["normalized_block"], "other")
            gate.observe_http_status("http://ep.test", 429)
            row2 = ledger.read("attempts.jsonl")[1]
            self.assertEqual(row2["normalized_block"], "other")  # 엔드포인트 길은 엔진 축 아님
            self.assertEqual(row2["http_status"], 429)

    def test_without_ledger_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = _make_gate(_Clock())  # ledger 없음
            gate.observe_unresponsive("bing", "timeout")
            self.assertEqual(list(Path(tmp).iterdir()), [])


class _RelievePage(StubPage):
    """재시도 후 차단이 풀리는 페이지(삼중 통과 검증의 행 확인까지 포함)."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.reloads = 0
        self.solver_count_results = lambda: 5

    def reload(self, **kwargs):
        self.reloads += 1
        self.text = "정상적인 검색 결과 페이지"
        self.url = "https://www.google.com/search?q=x"  # /sorry/ 이탈(삼중 통과 검증)
        return StubResponse(url=self.url, status=200)


def _forbid_transport(*args, **kwargs):
    raise AssertionError("VLM 전송이 호출되면 안 된다")


class ChainHookTest(unittest.TestCase):
    def test_clean_page_resets_stale_gate_signal(self):
        clock = _Clock()
        gate = _make_gate(clock, settings=_settings(configured=False))
        gate.observe_unresponsive("google", "timeout")
        self.assertEqual(len(gate.blocked_routes()), 1)
        page = StubPage(url="https://www.google.com/search?q=x", text="정상적인 검색 결과")
        page.solver_count_results = lambda: 5
        out = sg.run_solver_for_route(gate, "google", deadline=clock.mono_now() + 60,
                                      page_factory=lambda: page, clock=clock.mono_now)
        self.assertTrue(out["cleared"])
        self.assertTrue(out.get("stale"))
        self.assertEqual(gate.blocked_routes(), [])

    def test_endpoint_routes_skip_page_probe(self):
        clock = _Clock()
        gate = _make_gate(clock, settings=_settings())
        gate.observe_http_status("http://ep.test:8080", 429)
        out = sg.run_solver_for_route(gate, "http://ep.test:8080", deadline=clock.mono_now() + 60,
                                      page_factory=lambda: StubPage(), clock=clock.mono_now)
        self.assertIsNone(out)
        self.assertEqual(len(gate.blocked_routes()), 1)  # 차단은 그대로

    def test_unconfigured_provider_escalates_without_network(self):
        clock = _Clock()
        gate = _make_gate(clock, settings=_settings(configured=False))
        gate.observe_unresponsive("google", "captcha")
        page = StubPage(url="https://www.google.com/search?q=x", text="unusual traffic detected")
        out = sg.run_solver_for_route(gate, "google", deadline=clock.mono_now() + 60,
                                      page_factory=lambda: page, clock=clock.mono_now)
        self.assertEqual(out["category"], "captcha_failed")
        self.assertFalse(out["cleared"])
        # 에스컬레이션은 차단 상태를 다시 건다(에스컬레이션 직후 뚫리지 않게).
        self.assertEqual([reason for _, reason in gate.blocked_routes()], ["captcha_failed"])

    def test_health_gate_failure_pends_without_calling_vlm(self):
        clock = _Clock()
        gate = _make_gate(clock, settings=_settings())
        gate.observe_unresponsive("google", "captcha")
        page = StubPage(url="https://www.google.com/search?q=x", text="unusual traffic detected")
        with patch.object(sg, "_kit_health_gate", lambda config, *, timeout_s=None: (False, "conn refused")):
            out = sg.run_solver_for_route(gate, "google", deadline=clock.mono_now() + 60,
                                          page_factory=lambda: page, clock=clock.mono_now)
        self.assertEqual(out["category"], "captcha_pending")
        self.assertFalse(gate.status()["vlm"]["last_health"]["ok"])
        self.assertEqual(gate.status()["routes"]["google"]["blocked_reason"], "captcha_pending")

    def test_vision_degraded_dom_heuristic_pends_without_upload(self):
        clock = _Clock()
        gate = _make_gate(clock, settings=_settings(vision=False), ledger=JsonlLedger(tempfile.mkdtemp()))
        gate.observe_unresponsive("google", "captcha")
        page = StubPage(
            url="https://www.google.com/search?q=x",
            elements={"#recaptcha": [StubElement(html='<div id="recaptcha" class="rc-imageselect tile"></div>')]},
        )
        with patch.object(sg, "_kit_health_gate", lambda config, *, timeout_s=None: (True, "ok")):
            out = sg.run_solver_for_route(gate, "google", deadline=clock.mono_now() + 60,
                                          page_factory=lambda: page, captcha_selector="#recaptcha",
                                          clock=clock.mono_now)
        self.assertEqual(out["category"], "captcha_pending")  # 비전 저하: 크래시·소진 없는 PENDING
        self.assertEqual(gate.ledger.read("vlm_calls.jsonl"), [])  # 이미지 업로드 없음

    def test_solved_path_resets_gate_and_writes_lab_ledgers(self):
        clock = _Clock()
        ledger_dir = tempfile.mkdtemp()
        gate = _make_gate(clock, settings=_settings(), ledger=JsonlLedger(ledger_dir))
        gate.observe_unresponsive("google", "captcha")
        page = _RelievePage(url="https://www.google.com/sorry/x", text="unusual traffic detected")
        body = {
            "choices": [{"message": {"content": json.dumps({"type": "checkbox_v2", "confidence": 0.9}),
                                     "finish_reason": "stop"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        }
        transport = lambda payload, timeout_s, api_key, base_url: body
        with patch("llm_batch.solverkit.classify.default_transport", transport), \
                patch.object(sg, "_kit_health_gate", lambda config, *, timeout_s=None: (True, "ok")):
            out = sg.run_solver_for_route(gate, "google", deadline=clock.mono_now() + 60,
                                          page_factory=lambda: page, clock=clock.mono_now)
        self.assertTrue(out["cleared"])
        self.assertEqual(out["category"], "captcha_solved")
        self.assertEqual(page.reloads, 1)  # 지터 재시도 1회 후 통과
        self.assertEqual(gate.blocked_routes(), [])  # 통과 → 카운터 리셋
        self.assertTrue(gate.status()["vlm"]["last_health"]["ok"])
        vlm_rows = gate.ledger.read("vlm_calls.jsonl")
        self.assertEqual(len(vlm_rows), 1)
        self.assertTrue(vlm_rows[0]["purpose"].startswith("solve:"))
        self.assertEqual(vlm_rows[0]["model"], "qwen-test")
        attempts = [row for row in gate.ledger.read("attempts.jsonl") if row["mode"] == "solver"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["outcome"], "pass")


class FromEnvTest(unittest.TestCase):
    def test_default_env_disables_gate(self):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("SOLVERKIT_", "BROWSER_SOLVER_", "MCP_SOLVER_"))}
        with patch.dict(os.environ, env, clear=True):
            gate = sg.SolverGate.from_env()
        self.assertFalse(gate.enabled)
        self.assertEqual(gate.gated_engines("bing,naver"), ("bing,naver", []))
        gate.observe_unresponsive("bing", "timeout")
        self.assertEqual(gate.status()["routes"], {})

    def test_solverkit_switch_enables_and_legacy_falls_back(self):
        with patch.dict(os.environ, {"SOLVERKIT_SOLVER_ENABLED": "1"}, clear=True):
            self.assertTrue(sg.SolverGate.from_env().enabled)
        with patch.dict(os.environ, {"BROWSER_SOLVER_ENABLED": "1"}, clear=True):
            self.assertTrue(sg.SolverGate.from_env().enabled)  # 레거시 관행 폴백(키트 규약)

    def test_policy_knobs_store_and_ledger_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "gate.sqlite")
            env = {
                "SOLVERKIT_SOLVER_ENABLED": "1",
                "MCP_SOLVER_GATE_STATE": state,
                "MCP_SOLVER_LEDGER_DIR": os.path.join(tmp, "ledger"),
                "MCP_SOLVER_COOLDOWN_SEC": "42",
                "MCP_SOLVER_STRIKE_THRESHOLD": "3",
            }
            with patch.dict(os.environ, env, clear=True):
                gate = sg.SolverGate.from_env()
            self.assertTrue(gate.enabled)
            status = gate.status()
            self.assertEqual(status["persist"]["path"], state)
            self.assertTrue(status["ledger"])
            gate.observe_unresponsive("bing", "timeout")
            dropped = gate.gated_engines("bing,naver")[1]
            self.assertAlmostEqual(dropped[0]["retry_after_sec"], 42.0)

    def test_restart_via_from_env_restores_blocked_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"SOLVERKIT_SOLVER_ENABLED": "1", "MCP_SOLVER_GATE_STATE": os.path.join(tmp, "gate.sqlite")}
            with patch.dict(os.environ, env, clear=True):
                gate_a = sg.SolverGate.from_env()
                gate_a.observe_unresponsive("bing", "timeout")
                self.assertTrue(gate_a.final_flush())
                gate_b = sg.SolverGate.from_env()  # 기동 시 복원(생성자에서 restore)
            kept, dropped = gate_b.gated_engines("bing,naver")
            self.assertEqual(kept, "naver")
            self.assertEqual(dropped[0]["engine"], "bing")


if __name__ == "__main__":
    unittest.main()




class NormalizeTest(unittest.TestCase):
    def test_google_delegates_to_kit_mapping(self):
        self.assertEqual(sg.normalize_block_ext("google", "captcha_sorry"), "google_captcha")
        self.assertEqual(sg.normalize_block_ext("google", "http_429_rate_limit"), "google_rate_limit")
        self.assertEqual(sg.normalize_block_ext("google", "http_403_access_denied"), "google_access_denied")

    def test_repo_engines_use_extended_table(self):
        self.assertEqual(sg.normalize_block_ext("bing", "captcha_widget"), "bing_captcha")
        self.assertEqual(sg.normalize_block_ext("naver", "http_429_rate_limit"), "naver_rate_limit")
        self.assertEqual(sg.normalize_block_ext("naver", "x", http_status=403), "naver_access_denied")

    def test_unknown_engine_or_type_is_other(self):
        self.assertEqual(sg.normalize_block_ext("duckduckgo", "captcha_text"), "other")
        self.assertEqual(sg.normalize_block_ext("bing", "consent_wall"), "other")


class KitReasonBoundaryTest(unittest.TestCase):
    def test_kit_screen_reasons_map_to_block_type_vocabulary(self):
        self.assertIsNone(sg._kit_reason_to_block_type(None))
        self.assertEqual(sg._kit_reason_to_block_type("consent wall"), "consent_wall")
        self.assertEqual(sg._kit_reason_to_block_type("google sorry page"), "captcha_sorry")
        self.assertEqual(sg._kit_reason_to_block_type("captcha widget"), "captcha_widget")
        self.assertEqual(sg._kit_reason_to_block_type("block text: unusual traffic"), "captcha_text")
        self.assertEqual(sg._kit_reason_to_block_type("새 화면 차단"), "captcha_text")

