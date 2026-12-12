"""profiles 시험 — 프리셋·환경 오버라이드·웜업 티어."""
from solverkit import profiles
from solverkit.profiles import ProfileConfig, profile_from_env, warmup_tier_for


def test_preset_b_is_validated_profile_and_a_is_baseline():
    b = profiles.PRESETS["b"]
    assert b.warmup_enabled and b.velocity_curve and b.variable_dwell
    assert b.dwell_range == (0.8, 2.0)
    a = profiles.PRESETS["a"]
    assert not a.warmup_enabled and not a.velocity_curve and not a.variable_dwell


def test_default_is_b(monkeypatch):
    monkeypatch.delenv("SOLVERKIT_PROFILE", raising=False)
    monkeypatch.delenv("BROWSER_SOLVER_PROFILE", raising=False)
    assert profile_from_env().name == "b"


def test_unknown_preset_falls_back_with_warning(monkeypatch):
    monkeypatch.setenv("SOLVERKIT_PROFILE", "zzz")
    cfg = profile_from_env()
    assert cfg.name == "b"


def test_kit_env_overrides_beat_legacy(monkeypatch):
    monkeypatch.setenv("BROWSER_SOLVER_MAX_ROUNDS", "5")
    monkeypatch.setenv("SOLVERKIT_MAX_ROUNDS", "2")
    assert profile_from_env().max_rounds == 2
    monkeypatch.delenv("SOLVERKIT_MAX_ROUNDS")
    assert profile_from_env().max_rounds == 5


def test_flag_overrides_and_dwell_range(monkeypatch):
    monkeypatch.setenv("SOLVERKIT_VELOCITY", "0")
    monkeypatch.setenv("BPROFILE_DWELL_MIN", "1.0")
    monkeypatch.setenv("BPROFILE_DWELL_MAX", "3.0")
    cfg = profile_from_env()
    assert cfg.velocity_curve is False
    assert cfg.dwell_range == (1.0, 3.0)


def test_dwell_range_normalizes_reversed(monkeypatch):
    monkeypatch.setenv("BPROFILE_DWELL_MIN", "3.0")
    monkeypatch.setenv("BPROFILE_DWELL_MAX", "1.0")
    assert profile_from_env().dwell_range == (1.0, 3.0)


def test_tile_threshold_bounds(monkeypatch):
    monkeypatch.setenv("SOLVERKIT_TILE_THRESHOLD", "1.5")  # 범위 밖 -> 기본 유지
    assert profile_from_env().tile_threshold == 0.75
    monkeypatch.setenv("SOLVERKIT_TILE_THRESHOLD", "0.5")
    assert profile_from_env().tile_threshold == 0.5
    monkeypatch.setenv("SOLVERKIT_TILE_VARIANTS", "9")
    assert profile_from_env().tile_variants == 3  # 변형 수는 프롬프트 수로 클램프


def test_warmup_tier_boundaries():
    cfg = ProfileConfig()
    assert warmup_tier_for(cfg, 0) == "none"
    assert warmup_tier_for(cfg, 3.9) == "none"
    assert warmup_tier_for(cfg, 4.0) == "cheap"
    assert warmup_tier_for(cfg, 35.9) == "cheap"
    assert warmup_tier_for(cfg, 36.0) == "full"
    off = ProfileConfig(warmup_enabled=False)
    assert warmup_tier_for(off, 100.0) == "none"


def test_warmup_queries_from_env(monkeypatch):
    monkeypatch.delenv("SOLVERKIT_WARMUP_QUERIES", raising=False)
    assert profiles.warmup_queries() == profiles.DEFAULT_WARMUP_QUERIES
    monkeypatch.setenv("SOLVERKIT_WARMUP_QUERIES", "q1, q2 ,,q3")
    assert profiles.warmup_queries() == ("q1", "q2", "q3")
