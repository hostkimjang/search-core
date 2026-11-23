"""HTTP adapter for the OpenSERP v0.8.19 Google search endpoint."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from urllib.parse import SplitResult, urlsplit

import httpx


ENGINE_LABEL = "openserp google"


class OpenSerpError(Exception):
    """Classified failure for the bridge to handle without retrying here."""

    def __init__(self, code: str, *, retry_after_sec: float | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after_sec = retry_after_sec


def _http_url_parts(value: str) -> SplitResult | None:
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme in {"http", "https"}
        and parsed.hostname
        and parsed.username is None
        and port != 0
    ):
        return parsed
    return None


def _retry_after_seconds(value: str) -> float | None:
    value = value.strip()
    if not value:
        return None
    if value.isascii() and value.isdecimal():
        seconds = float(value)
        return seconds if isfinite(seconds) else None
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, OverflowError):
        return None


def _error_code(status: int, kind: object) -> str:
    if kind == "captcha_detected":
        return "captcha_detected"
    if status == 429:
        return "rate_limited"
    if status == 403 or kind == "blocked":
        return "blocked"
    if status in {408, 504} or kind in ("search_timeout", "request_timeout", "proxy_timeout"):
        return "timeout"
    if kind in ("parser_failure", "circuit_open"):
        return kind
    if status >= 500:
        return "upstream_error"
    return "http_error"


def _organic_results(rows: list, limit: int) -> list[dict]:
    results = []
    has_organic = False
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("type"), str):
            raise OpenSerpError("malformed_response")
        if row["type"] != "organic":
            continue
        has_organic = True
        if row.get("engine") != "google":
            raise OpenSerpError("unexpected_engine")
        raw_url = row.get("url")
        title = row.get("title")
        if not isinstance(raw_url, str) or not isinstance(title, str) or not title.strip():
            continue
        url = raw_url.strip()
        parts = _http_url_parts(url)
        if parts is None:
            continue
        # OpenSERP can return a wrapper when redirect resolution is disabled.
        if parts.hostname.removeprefix("www.").startswith("google.") and parts.path in {"/goto", "/url"}:
            continue
        snippet = row.get("snippet")
        result = {
            "url": url,
            "title": " ".join(title.split()),
            "content": " ".join(snippet.split()) if isinstance(snippet, str) else "",
            "engine": ENGINE_LABEL,
            "engines": [ENGINE_LABEL],
        }
        rank = row.get("rank")
        if type(rank) is int and rank > 0:
            result["rank"] = rank
        results.append(result)
    if has_organic and not results:
        raise OpenSerpError("no_usable_results")
    return results[:limit]


def search_google(base_url: str, query: str, limit: int, *, timeout_sec: float) -> list[dict]:
    """Fetch at most one page from a configured OpenSERP HTTP(S) origin."""
    base_url = base_url.strip()
    parts = _http_url_parts(base_url)
    if parts is None or parts.path not in {"", "/"} or "?" in base_url or "#" in base_url:
        raise OpenSerpError("invalid_base_url")
    limit = max(1, min(limit, 10))
    try:
        response = httpx.get(
            f"{base_url.rstrip('/')}/google/search",
            params={
                "text": query,
                "lang": "ko",
                "region": "KR",
                "limit": limit,
                "format": "json",
                "features": "false",
                "resolve_urls": "false",
                "extract": "0",
            },
            headers={"Accept": "application/json"},
            timeout=timeout_sec,
            follow_redirects=False,
            trust_env=False,
        )
    except httpx.TimeoutException:
        raise OpenSerpError("timeout") from None
    except httpx.RequestError:
        raise OpenSerpError("transport_error") from None
    except httpx.InvalidURL:
        raise OpenSerpError("invalid_base_url") from None

    try:
        payload = response.json()
    except ValueError:
        payload = None
    kind = payload.get("error") if isinstance(payload, dict) else None
    if kind == "empty_result" and response.status_code in {200, 404}:
        return []
    if response.status_code != 200 or kind is not None:
        raise OpenSerpError(
            _error_code(response.status_code, kind),
            retry_after_sec=_retry_after_seconds(response.headers.get("Retry-After", "")),
        )
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise OpenSerpError("malformed_response")
    query_echo, meta = payload.get("query"), payload.get("meta")
    if not isinstance(query_echo, dict) or not isinstance(meta, dict):
        raise OpenSerpError("malformed_response")
    if query_echo.get("engines_requested") != ["google"] or response.headers.get("X-Fallback-Engine"):
        raise OpenSerpError("unexpected_engine")
    if meta.get("engines_failed") or meta.get("engine_errors") or meta.get("partial"):
        raise OpenSerpError("incomplete_response")
    return _organic_results(payload["results"], limit)
