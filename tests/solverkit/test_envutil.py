"""envutil 시험 — 키트 접두 우선, 레거시 폴백, 형식 파싱."""
from solverkit import envutil


def test_kit_prefix_takes_precedence_over_legacy(monkeypatch):
    monkeypatch.setenv("SOLVERKIT_LLM_BASE_URL", "http://kit:1/v1")
    monkeypatch.setenv("LLM_BASE_URL", "http://legacy:1/v1")
    assert envutil.resolve("LLM_BASE_URL", legacy=("LLM_BASE_URL",)) == "http://kit:1/v1"


def test_legacy_fallback_when_kit_unset(monkeypatch):
    monkeypatch.delenv("SOLVERKIT_LLM_MODEL", raising=False)
    monkeypatch.setenv("LLM_MODEL", "legacy-model")
    assert envutil.env_str("LLM_MODEL", "", legacy=("LLM_MODEL",)) == "legacy-model"


def test_empty_string_is_not_a_value(monkeypatch):
    monkeypatch.setenv("SOLVERKIT_LLM_MODEL", "   ")
    monkeypatch.setenv("LLM_MODEL", "fallback")
    assert envutil.env_str("LLM_MODEL", "default", legacy=("LLM_MODEL",)) == "fallback"


def test_default_when_nothing_set(monkeypatch):
    monkeypatch.delenv("SOLVERKIT_WHATEVER", raising=False)
    assert envutil.env_str("WHATEVER", "dflt") == "dflt"
    assert envutil.env_float("WHATEVER_F", 1.5) == 1.5
    assert envutil.env_int("WHATEVER_I", 7) == 7
    assert envutil.env_bool("WHATEVER_B", True) is True


def test_bool_parsing(monkeypatch):
    for raw, expected in (("1", True), ("true", True), ("YES", True), ("on", True),
                          ("0", False), ("off", False), ("no", False)):
        monkeypatch.setenv("SOLVERKIT_X", raw)
        assert envutil.env_bool("X", not expected) is expected


def test_bad_numbers_fall_back_to_default(monkeypatch):
    monkeypatch.setenv("SOLVERKIT_N", "nan-value")
    assert envutil.env_float("N", 2.5) == 2.5
    assert envutil.env_int("N", 3) == 3
