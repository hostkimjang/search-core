"""classify 시험 — 프로바이더 설정 주입·파싱·저하 경로(스텁 전송, 브라우저 없음)."""
import json
import urllib.error

import pytest

from solverkit import classify
from solverkit.classify import (OpenAICompatProvider, ProviderConfig, VlmVerdict,
                                build_judge_payload, build_vlm_payload, classify_screen,
                                dom_heuristic_verdict, extract_json, parse_verdict,
                                probe_vlm_health)

_BT = "\x60" * 3  # 펜스드 JSON 픽스처용 백틱 삼연속


def _chat_body(content, *, prompt_tokens=7, completion_tokens=3, reasoning=1, finish="stop"):
    return {"choices": [{"message": {"content": content, "reasoning_content": ""},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                      "completion_tokens_details": {"reasoning_tokens": reasoning}}}


def test_provider_config_defaults_have_no_hardcoded_endpoint():
    cfg = ProviderConfig()
    assert cfg.base_url == "" and cfg.model == ""
    assert not cfg.configured
    assert cfg.vision is True


def test_provider_config_from_env_with_legacy_fallback(monkeypatch):
    monkeypatch.delenv("SOLVERKIT_LLM_BASE_URL", raising=False)
    monkeypatch.setenv("LLM_BASE_URL", "http://legacy:1/v1")
    monkeypatch.setenv("LLM_MODEL", "legacy-model")
    monkeypatch.setenv("SOLVERKIT_VISION", "0")
    monkeypatch.setenv("SOLVERKIT_CONCURRENCY", "2")
    cfg = ProviderConfig.from_env()
    assert cfg.base_url == "http://legacy:1/v1" and cfg.model == "legacy-model"
    assert cfg.vision is False and cfg.concurrency == 2
    assert cfg.configured


def test_parse_verdict_valid_and_degradations():
    good = parse_verdict('{"type": "grid", "confidence": 0.9, "cells": [[1, 2]]}')
    assert good.vlm_type == "grid" and good.confidence == 0.9 and good.detail["cells"] == [[1, 2]]
    fenced = parse_verdict('앞말 ' + _BT + 'json\n{"type": "audio", "confidence": 2}\n' + _BT + ' 뒤말')
    assert fenced.vlm_type == "audio" and fenced.confidence == 1.0  # 클램프
    assert parse_verdict("").vlm_type == "unknown"
    assert parse_verdict("노란 브래킷 {").reason == "incomplete json"
    assert parse_verdict('{"type": "hologram"}').reason == "unrecognized type"
    answer = parse_verdict(json.dumps({"type": "text", "answer_text": "12345",
                                       "checkbox_xy_rel": [0.1, 0.2]}))
    assert answer.detail["answer_text"] == "12345"
    assert answer.detail["checkbox_xy_rel"] == [0.1, 0.2]


def test_extract_json_fences_then_braces():
    assert extract_json('x ' + _BT + 'json\n{"a": 1}\n' + _BT + ' y') == {"a": 1}
    assert extract_json('pre {"b": 2} post') == {"b": 2}
    assert extract_json("없음") is None


def test_build_vlm_payload_includes_images_only_when_vision():
    cfg = ProviderConfig(model="m", vision=True)
    payload = build_vlm_payload([b"png-bytes"], "<div/>", cfg)
    kinds = [block.get("type") for block in payload["messages"][1]["content"]]
    assert "image_url" in kinds
    cfg_novision = ProviderConfig(model="m", vision=False)
    payload2 = build_vlm_payload([b"png-bytes"], "<div/>", cfg_novision)
    kinds2 = [block.get("type") for block in payload2["messages"][1]["content"]]
    assert "image_url" not in kinds2


def test_provider_chat_success_and_ledger(tmp_path):
    from solverkit import ledger as ledger_mod
    book = ledger_mod.JsonlLedger(tmp_path)
    bodies = [_chat_body('{"type": "normal", "confidence": 0.8}')]
    calls = []

    def transport(payload, timeout_s, api_key, base_url):
        calls.append((payload, timeout_s, api_key, base_url))
        return bodies.pop(0)

    provider = OpenAICompatProvider(ProviderConfig(base_url="http://x/v1", model="m", api_key="k"),
                                    ledger=book, transport=transport)
    result = provider.chat([{"role": "user", "content": "hi"}], purpose="solve:a1:classify")
    assert result.error is None and '"type": "normal"' in result.content
    assert result.prompt_tokens == 7 and result.reasoning_tokens == 1
    assert calls[0][2] == "k" and calls[0][3] == "http://x/v1"
    rows = book.read(ledger_mod.VLM_FILENAME)
    assert len(rows) == 1 and rows[0]["purpose"] == "solve:a1:classify"
    assert rows[0]["content_source"] == "content"


def test_provider_reasoning_recovery():
    body = {"choices": [{"message": {"content": "", "reasoning_content": '{"type": "grid"}'},
                         "finish_reason": "length"}], "usage": {}}
    provider = OpenAICompatProvider(ProviderConfig(model="m"),
                                    transport=lambda p, t, k, u: body)
    result = provider.chat([], purpose="p")
    assert result.content == '{"type": "grid"}'
    assert result.content_source == "reasoning_content"


def test_provider_retry_and_backoff_then_error():
    sleeps = []
    attempts = []

    def flaky(payload, timeout_s, api_key, base_url):
        attempts.append(1)
        raise TimeoutError("slow")

    provider = OpenAICompatProvider(ProviderConfig(model="m", retry_attempts=2, retry_backoff_s=0.5),
                                    transport=flaky, sleep=sleeps.append)
    result = provider.chat([], purpose="p")
    assert result.error is not None and result.attempts == 3
    assert len(attempts) == 3 and sleeps == [0.5, 1.0]  # 지수 백오프


def test_provider_budget_compresses_timeout():
    seen = {}

    def transport(payload, timeout_s, api_key, base_url):
        seen["timeout"] = timeout_s
        return _chat_body("{}")

    class Budget:
        def remaining(self):
            return 3.0

    provider = OpenAICompatProvider(ProviderConfig(model="m", timeout_s=30.0), transport=transport)
    provider.chat([], purpose="p", budget=Budget())
    assert seen["timeout"] == 3.0


def test_classify_screen_sender_injection_and_failure_degrades():
    cfg = ProviderConfig(model="m")
    verdict = classify_screen({"model": "m"}, cfg,
                              sender=lambda p, t, k, u: '{"type": "checkbox_v2", "confidence": 0.9}')
    assert verdict.vlm_type == "checkbox_v2"

    def boom(p, t, k, u):
        raise ConnectionError("refused")

    bad = classify_screen({"model": "m"}, cfg, sender=boom)
    assert bad.vlm_type == "unknown" and "ConnectionError" in bad.reason


def test_health_probe_semantics(monkeypatch):
    cfg = ProviderConfig(base_url="http://x/v1", model="m")
    assert probe_vlm_health(ProviderConfig()) == (True, "not configured")  # 미설정은 통과

    class OkResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def ok_urlopen(request, timeout):
        assert request.full_url.endswith("/models")
        return OkResponse()

    monkeypatch.setattr(classify.urllib.request, "urlopen", ok_urlopen)
    assert probe_vlm_health(cfg)[0] is True

    def http_401(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(classify.urllib.request, "urlopen", http_401)
    alive, detail = probe_vlm_health(cfg)
    assert alive is True and "401" in detail  # 서버가 답하면 살아 있음

    def conn_fail(request, timeout):
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(classify.urllib.request, "urlopen", conn_fail)
    ok, reason = probe_vlm_health(cfg)
    assert ok is False and "URLError" in reason  # 연결 실패만 게이트 발동


def test_dom_heuristic_verdict_markers():
    assert dom_heuristic_verdict("").degraded and dom_heuristic_verdict("").vlm_type == "unknown"
    consent = dom_heuristic_verdict("<div>consent.google.com 쿠키 동의</div>")
    assert consent.vlm_type == "consent" and consent.degraded
    grid = dom_heuristic_verdict("<iframe src='https://www.google.com/recaptcha/api2/bframe'></iframe>"
                                 "<td class='rc-imageselect-tile'>x</td>")
    assert grid.vlm_type == "grid" and grid.degraded
    texty = dom_heuristic_verdict("<div id='recaptcha'></div><input type='text'>")
    assert texty.vlm_type == "text"
    checkbox = dom_heuristic_verdict("<iframe src='https://www.google.com/recaptcha/api2/bframe'></iframe>")
    assert checkbox.vlm_type == "checkbox_v2"
    plain = dom_heuristic_verdict("<div>정상 결과 페이지</div>")
    assert plain.vlm_type == "unknown" and plain.degraded


def test_judge_sender_builds_image_payload():
    seen = {}

    def transport(payload, timeout_s, api_key, base_url):
        seen["payload"] = payload
        return _chat_body("1")

    provider = OpenAICompatProvider(ProviderConfig(model="m"), transport=transport)
    send = provider.judge_sender()
    out = send("지침 대상: bus", b"png", "solve:a1:tile_r1_t0_v0")
    assert out == "1"
    content = seen["payload"]["messages"][0]["content"]
    assert content[0]["type"] == "text" and content[1]["type"] == "image_url"
    assert build_judge_payload("p", None, ProviderConfig(model="m"))["messages"][0]["content"][0]["type"] == "text"
