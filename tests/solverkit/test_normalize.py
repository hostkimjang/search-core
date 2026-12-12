"""normalize 시험 — 정규화 매핑 표(포렌식 사본 공통 규칙)."""
from solverkit import normalize


def test_captcha_family_maps_to_google_captcha():
    for block_type in ("captcha_sorry", "captcha_widget", "captcha_text", "captcha_pending",
                       "captcha_solved", "captcha_failed", "captcha_audio_unsupported"):
        assert normalize.normalize_block("google", block_type) == "google_captcha"


def test_rate_limit_and_access_denied():
    assert normalize.normalize_block("google", "http_429_rate_limit") == "google_rate_limit"
    assert normalize.normalize_block("google", "other", http_status=429) == "google_rate_limit"
    assert normalize.normalize_block("google", "http_403_access_denied") == "google_access_denied"
    assert normalize.normalize_block("google", "other", http_status=403) == "google_access_denied"


def test_non_google_and_misc_map_to_other():
    assert normalize.normalize_block("bing", "captcha_sorry") == "other"
    assert normalize.normalize_block("google", "consent_wall") == "other"
    assert normalize.normalize_block("", "") == "other"


def test_block_path_known_and_unknown():
    assert normalize.block_path("browser") == "browser"
    assert normalize.block_path("SEARXNG") == "searxng"
    assert normalize.block_path("official_browser") == "official_browser"
    assert normalize.block_path("mystery") == "other"
    assert normalize.block_path("") == "other"


def test_apply_normalization_keeps_original_fields():
    out = normalize.apply_normalization({"engine": "google", "block_type": "captcha_sorry",
                                         "http_status": 200, "provider": "browser", "query": "q"})
    assert out["normalized_block"] == "google_captcha"
    assert out["block_path"] == "browser"
    assert out["block_type"] == "captcha_sorry" and out["query"] == "q"
