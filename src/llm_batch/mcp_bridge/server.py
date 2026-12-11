from __future__ import annotations

import os
import re
import time
import json
from html.parser import HTMLParser
from itertools import zip_longest
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import random
import base64
import threading

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import sys

from .openserp import ENGINE_LABEL as _OPENSERP_GOOGLE_ENGINE
from .openserp import OpenSerpError, search_google as search_openserp_google
from . import solver_gate

# ── UA 로테이션: 업스트림 차단 회피를 위해 실제 브라우저 UA를 순환 사용 ──
_BROWSER_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:134.0) Gecko/20100101 Firefox/134.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15",
]


def _random_browser_ua() -> str:
    return random.choice(_BROWSER_USER_AGENTS)


# ── 비한국어 노이즈 도메인 블랙리스트 ──
_NOISE_DOMAIN_BLACKLIST = {
    # 중국 포털/커뮤니티
    "zhihu.com", "www.zhihu.com", "zhuanlan.zhihu.com",
    "baidu.com", "www.baidu.com", "tieba.baidu.com", "baike.baidu.com", "zhidao.baidu.com",
    "bilibili.com", "www.bilibili.com",
    "douban.com", "www.douban.com",
    "weibo.com", "www.weibo.com",
    "sohu.com", "www.sohu.com",
    "sina.com.cn", "www.sina.com.cn",
    "163.com", "www.163.com",
    "qq.com", "www.qq.com",
    "csdn.net", "blog.csdn.net",
    "jianshu.com", "www.jianshu.com",
    "sogou.com", "www.sogou.com",
    "360.cn", "www.360.cn",
    "ifeng.com", "www.ifeng.com",
    "toutiao.com", "www.toutiao.com",
    "xiaohongshu.com", "www.xiaohongshu.com",
    "taobao.com", "www.taobao.com",
    "jd.com", "www.jd.com",
    "alipay.com", "www.alipay.com",
    "cnblogs.com", "www.cnblogs.com",
    "51cto.com", "www.51cto.com",
    "ithome.com", "www.ithome.com",
    # 인도 도메인
    "epfindia.gov.in",
}

# 블랙리스트 TLD 패턴 (중국 .cn, 인도 .in 정부 사이트 등)
_NOISE_TLD_PATTERNS = {".gov.in", ".gov.cn", ".edu.cn", ".ac.cn"}


def _is_blacklisted_host(hostname: str) -> bool:
    """도메인 블랙리스트 및 TLD 패턴 검사"""
    if hostname in _NOISE_DOMAIN_BLACKLIST:
        return True
    # 서브도메인도 검사 (예: xxx.zhihu.com)
    for bd in _NOISE_DOMAIN_BLACKLIST:
        if hostname.endswith("." + bd):
            return True
    # TLD 패턴 검사
    for tld in _NOISE_TLD_PATTERNS:
        if hostname.endswith(tld):
            return True
    return False


class SearchRequest(BaseModel):
    query: str
    num_results: int = 10  # 기본값: 10개 결과
    purpose: str = ""
    run_id: Optional[str] = None
    post_id: Optional[str] = None
    source_receipt: Optional[Dict[str, Any]] = None


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name, "1" if default else "0").strip().lower()
    return val in {"1", "true", "yes", "on"}


app = FastAPI(title="SearchXNG MCP Bridge")
SEARCHXNG_URL = os.getenv("SEARCHXNG_URL", "http://searchxng:8080")
DEFAULT_NUM_RESULTS = int(os.getenv("MCP_DEFAULT_NUM_RESULTS", "10"))
HEADLESS_SEARCH_ENABLED = _env_bool("HEADLESS_SEARCH_ENABLED", True)
HEADLESS_SEARCH_URL = os.getenv("HEADLESS_SEARCH_URL", "http://browser-search:8765/search").strip()
HEADLESS_COOLDOWN_SEC = 900
_HEADLESS_BACKOFF_UNTIL = 0.0
_RETRYABLE_SEARCH_STATUS = {403, 429, 500, 502, 503, 504}
_BLOCKED_ENGINES = {
    "yahoo",
    "yahoo_news",
    "wikidata",
    "wikipedia",
}
_DIRECTORY_ONLY_HOSTS = {
    "searx.space",
    "www.searx.space",
}
_ENDPOINT_BACKOFF_UNTIL: Dict[str, float] = {}
_DISCOVERY_CACHE: Dict[str, Any] = {"at": 0.0, "urls": []}

# 공개 인스턴스 발견 실패 시 사용할 하드코딩 폴백 인스턴스 목록
# - searx.space 접근 불가 시에도 최소한의 외부 인스턴스 사용 가능
# - 주기적으로 업데이트 필요 (searx.space에서 상위 안정 인스턴스 선별)
_HARDCODED_FALLBACK_INSTANCES: List[str] = [
    "https://search.im-in.space",
    "https://searxng.site",
    "https://search.mdosch.de",
    "https://searxng.website",
    "https://www.gruble.de",
]

# 한국어 결과로 취급하는 웹소설 플랫폼·커뮤니티·참고 사이트
_KOREAN_RESULT_DOMAINS = {
    # 위키/나무위키
    "namu.wiki", "ko.wikipedia.org",
    # 웹소설 공식 플랫폼
    "novelpia.com", "www.novelpia.com",
    "book.novelpia.com",
    "munpia.com", "mm.munpia.com", "m.munpia.com", "novel.munpia.com", "square.munpia.com",
    "series.naver.com", "m.series.naver.com",
    "ridibooks.com", "www.ridibooks.com",
    "kakaopage.com", "page.kakao.com",
    "joara.com", "www.joara.com",
    # 커뮤니티
    "arca.live",
    "gall.dcinside.com", "m.dcinside.com",
    "m.fmkorea.com", "www.fmkorea.com",
    "m.ruliweb.com", "www.ruliweb.com",
    "teamblind.com", "www.teamblind.com",
    # 블로그/리뷰
    "blog.naver.com", "m.blog.naver.com",
    "tistory.com",  # *.tistory.com 매칭용은 endswith 로직에서 처리
    "brunch.co.kr",
}

_OFFICIAL_PLATFORM_DOMAINS = {
    "novelpia.com", "www.novelpia.com",
    "book.novelpia.com",
    "munpia.com", "mm.munpia.com", "m.munpia.com", "novel.munpia.com", "square.munpia.com",
    "series.naver.com", "m.series.naver.com",
    "ridibooks.com", "www.ridibooks.com",
    "kakaopage.com", "page.kakao.com",
    "joara.com", "www.joara.com",
}

_COMMUNITY_DOMAINS = {
    "arca.live",
    "gall.dcinside.com", "m.dcinside.com",
    "m.fmkorea.com", "www.fmkorea.com",
    "m.ruliweb.com", "www.ruliweb.com",
    "teamblind.com", "www.teamblind.com",
}

_REFERENCE_DOMAINS = {
    "namu.wiki", "ko.wikipedia.org", "thewiki.kr",
    "blog.naver.com", "m.blog.naver.com", "brunch.co.kr",
}

_DIRECT_OFFICIAL_DETAIL_URL_RE = re.compile(
    r"(?i)"
    r"(?:novelpia\.com/novel/\d+|book\.novelpia\.com/novel/\d+|"
    r"(?:m\.)?novel\.munpia\.com/\d+|m\.munpia\.com/novel/detail/\d+|"
    r"(?:m|mm)\.munpia\.com/\?menu=novel&id=\d+|"
    r"page\.kakao\.com/content/\d+|"
    r"series\.naver\.com/novel/detail\.series\?productNo=\d+|"
    r"ridibooks\.com/books/\d+)"
)

_DIRECT_NON_DETAIL_URL_RE = re.compile(
    r"(?i)/(?:viewer|episode|search|ranking|rank|author|fanart|community|review|board|forum|arena|freeboard)(?:/|$)|"
    r"detailSearch|keyword=|tab_type=comment"
)

_QUERY_GENERIC_HANGUL_TOKENS = {
    "검색", "정식", "제목", "작품", "작품명", "작가", "추천", "리뷰", "후기",
    "웹소설", "소설", "문피아", "노벨피아", "시리즈", "카카오", "카카오페이지",
    "네이버", "플랫폼", "웹", "등장인물", "캐릭터", "정식제목", "의미", "뜻",
    "무슨", "어디", "나오는", "나오냐", "나오는지", "어디서", "정보",
}

def _get_searchxng_urls() -> List[str]:
    """
    SEARCHXNG_URLS(콤마구분)가 있으면 우선 사용, 없으면 SEARCHXNG_URL 단일값 사용.
    예: SEARCHXNG_URLS=http://searchxng:8080,https://searx.space
    """
    raw_list = os.getenv("SEARCHXNG_URLS", "").strip()
    urls: List[str] = []
    if raw_list:
        for u in raw_list.split(","):
            u2 = (u or "").strip().rstrip("/")
            if not u2:
                continue
            try:
                host = (urlparse(u2).hostname or "").lower()
            except Exception:
                host = ""
            # searx.space 자체는 인스턴스 디렉터리 포털이며 검색 API(/search)를 제공하지 않는다.
            # 잘못 추가되어도 자동 제외해 404 재시도를 방지한다.
            if host in _DIRECTORY_ONLY_HOSTS:
                continue
            if u2 not in urls:
                urls.append(u2)
    primary = (os.getenv("SEARCHXNG_URL", SEARCHXNG_URL) or "").strip().rstrip("/")
    if primary and primary not in urls:
        urls.insert(0, primary)

    # 공개 인스턴스 자동 발견 (옵션): searx.space instances.json 메타 기반 선별
    if _env_bool("MCP_DISCOVER_PUBLIC_INSTANCES", False):
        for u in _discover_public_instances():
            if u not in urls:
                urls.append(u)

    if not urls:
        urls = [SEARCHXNG_URL.rstrip("/")]
    return urls


def _discover_public_instances() -> List[str]:
    """searx.space 인스턴스 메타를 기반으로 공개 인스턴스 후보를 선별한다.

    주의:
    - 포털(searx.space) 자체는 제외한다.
    - 이 함수는 메타데이터로 거르기만 한다(능동 프로빙 없음).
    - 실제 요청 실패는 런타임 백오프로 자동 격리된다.
    """
    now = time.time()
    ttl_sec = max(60, min(int(os.getenv("MCP_DISCOVERY_CACHE_SEC", "1800")), 86400))
    if (now - float(_DISCOVERY_CACHE.get("at", 0.0))) < ttl_sec:
        cached = _DISCOVERY_CACHE.get("urls") or []
        return [u for u in cached if isinstance(u, str)]

    source_url = os.getenv("MCP_DISCOVERY_SOURCE_URL", "https://searx.space/data/instances.json").strip()
    max_urls = max(1, min(int(os.getenv("MCP_DISCOVERY_MAX_URLS", "3")), 10))
    min_search_success = float(os.getenv("MCP_DISCOVERY_MIN_SEARCH_SUCCESS", "80.0"))

    discovered: List[str] = []
    try:
        resp = httpx.get(source_url, timeout=8.0)
        resp.raise_for_status()
        payload = resp.json()
        instances = payload.get("instances") or {}
        scored: List[tuple[float, str]] = []

        for raw_url, meta in instances.items():
            if not isinstance(raw_url, str) or not isinstance(meta, dict):
                continue
            url = raw_url.strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                continue
            try:
                host = (urlparse(url).hostname or "").lower()
            except Exception:
                host = ""
            if host in _DIRECTORY_ONLY_HOSTS:
                continue
            if meta.get("network_type") != "normal":
                continue
            if not bool(meta.get("main", False)):
                continue
            http_status = int((meta.get("http") or {}).get("status_code") or 0)
            if http_status != 200:
                continue
            search_ok = float((((meta.get("timing") or {}).get("search") or {}).get("success_percentage")) or 0.0)
            if search_ok < min_search_success:
                continue
            latency = float(((((meta.get("timing") or {}).get("initial") or {}).get("all") or {}).get("value")) or 999.0)
            scored.append((latency, url))

        scored.sort(key=lambda x: x[0])
        for _, u in scored[:max_urls]:
            discovered.append(u)

    except Exception as e:
        try:
            print(f"[mcp-bridge] public instance discovery failed: {e!r}", file=sys.stderr, flush=True)
        except Exception:
            pass
        discovered = []

    # 발견 실패 시 하드코딩 폴백 인스턴스 사용
    if not discovered:
        fallback_count = max(1, min(max_urls, len(_HARDCODED_FALLBACK_INSTANCES)))
        discovered = list(_HARDCODED_FALLBACK_INSTANCES[:fallback_count])
        try:
            print(
                f"[mcp-bridge] using {len(discovered)} hardcoded fallback instances",
                file=sys.stderr, flush=True,
            )
        except Exception:
            pass

    _DISCOVERY_CACHE["at"] = now
    _DISCOVERY_CACHE["urls"] = discovered
    return discovered


def _mark_endpoint_backoff(endpoint: str, status_code: Optional[int] = None, exc: Optional[Exception] = None) -> None:
    if not endpoint:
        return
    ttl = 60
    if status_code == 404:
        ttl = 6 * 60 * 60
    elif status_code in {403, 429}:
        ttl = 15 * 60
    elif status_code in _RETRYABLE_SEARCH_STATUS:
        ttl = 3 * 60
    elif isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
        ttl = 90
    _ENDPOINT_BACKOFF_UNTIL[endpoint] = time.time() + ttl


def _active_searchxng_urls() -> List[str]:
    base = _get_searchxng_urls()
    now = time.time()
    active = [u for u in base if _ENDPOINT_BACKOFF_UNTIL.get(u, 0.0) <= now]
    return active or base


def _sanitize_engines(raw: str, default_csv: str) -> str:
    """Remove blocked engines and normalize comma-separated engine list."""
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    parts = [p for p in parts if p not in _BLOCKED_ENGINES]
    if not parts:
        parts = [p.strip() for p in default_csv.split(",") if p.strip()]
        parts = [p for p in parts if p not in _BLOCKED_ENGINES]
    return ",".join(parts)


def _optional_engine_names() -> set:
    """MCP_SEARCH_OPTIONAL_ENGINES의 엔진 이름 집합. 기본값은 빈 집합이다."""
    return {p.strip() for p in os.getenv("MCP_SEARCH_OPTIONAL_ENGINES", "").split(",") if p.strip()}


# 보조 엔진 예산. bridge는 shard마다 하나의 프로세스로 돌므로 이 상태가 shard별 예산이 된다.
# google cse는 같은 IPv6 /64로 요청이 쌓이면 429로 막히고, 막힘이 수십 분 이어진다(2026-11-18 시험).
_OPTIONAL_ENGINE_LOCK = threading.Lock()
_OPTIONAL_ENGINE_STATE: Dict[str, Dict[str, float]] = {}
_OPENSERP_GOOGLE_LOCK = threading.Lock()
_SEARXNG_GOOGLE_ENGINES = {"google", "google cse"}


def _optional_now() -> float:
    return time.monotonic()


def _optional_env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except Exception:
        value = default
    return max(low, min(high, value))


def _optional_engine_budget_config() -> Dict[str, float]:
    """보조 엔진 예산 설정. MCP_SEARCH_OPTIONAL_BUCKET이 0이면 예산 제한을 끄고 쿨다운만 쓴다."""
    return {
        "capacity": _optional_env_float("MCP_SEARCH_OPTIONAL_BUCKET", 8, 0, 1000),
        "refill_sec": _optional_env_float("MCP_SEARCH_OPTIONAL_REFILL_SEC", 240, 1, 86400),
        "cooldown_sec": _optional_env_float("MCP_SEARCH_OPTIONAL_COOLDOWN_SEC", 900, 0, 86400),
        "cooldown_max_sec": _optional_env_float("MCP_SEARCH_OPTIONAL_COOLDOWN_MAX_SEC", 7200, 0, 86400),
    }


def _new_optional_state(capacity: float, now: float) -> Dict[str, float]:
    return {"tokens": capacity, "updated": now, "cooldown_until": 0.0, "failures": 0}


def _reserve_optional_engines(engines: set) -> tuple:
    """이번 검색에 쓸 보조 엔진과 건너뛸 보조 엔진(사유 포함)을 정한다.

    쿨다운 중이거나 토큰이 없으면 그 엔진을 이번 검색에서 뺀다. 빠진 검색은 나머지 엔진으로 진행한다.
    """
    if not engines:
        return set(), []
    cfg = _optional_engine_budget_config()
    now = _optional_now()
    allowed: set = set()
    skipped: List[Dict[str, Any]] = []
    with _OPTIONAL_ENGINE_LOCK:
        for engine in sorted(engines):
            state = _OPTIONAL_ENGINE_STATE.setdefault(engine, _new_optional_state(cfg["capacity"], now))
            if cfg["capacity"] > 0:
                state["tokens"] = min(cfg["capacity"], state["tokens"] + (now - state["updated"]) / cfg["refill_sec"])
            state["updated"] = now
            if state["cooldown_until"] > now:
                skipped.append({"engine": engine, "reason": "cooldown", "retry_after_sec": round(state["cooldown_until"] - now, 1)})
                continue
            if cfg["capacity"] <= 0:
                allowed.add(engine)
                continue
            if state["tokens"] >= 1:
                state["tokens"] -= 1
                allowed.add(engine)
            else:
                skipped.append({"engine": engine, "reason": "budget", "retry_after_sec": round((1 - state["tokens"]) * cfg["refill_sec"], 1)})
    return allowed, skipped


def _record_optional_engine_outcome(
    used: set, failed_entries: Any, *, retry_after_sec: Optional[float] = None,
) -> None:
    """보조 엔진 결과를 기록한다. 실패하면 쿨다운을 시작하고 연속 실패마다 두 배로 늘린다. 성공하면 초기화한다."""
    if not used:
        return
    cfg = _optional_engine_budget_config()
    now = _optional_now()
    failed = set()
    for entry in failed_entries or []:
        name = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
        failed.add(str(name).strip())
    with _OPTIONAL_ENGINE_LOCK:
        for engine in used:
            state = _OPTIONAL_ENGINE_STATE.setdefault(engine, _new_optional_state(cfg["capacity"], now))
            if engine not in failed:
                state["failures"] = 0
                continue
            if state["cooldown_until"] > now:
                if retry_after_sec is not None:
                    state["cooldown_until"] = max(state["cooldown_until"], now + retry_after_sec)
                # 동시에 나간 요청들이 함께 실패한 경우다. 같은 막힘으로 보고 다시 늘리지 않는다.
                continue
            state["failures"] = int(state.get("failures") or 0) + 1
            wait = min(cfg["cooldown_max_sec"], cfg["cooldown_sec"] * (2 ** (int(state["failures"]) - 1)))
            if retry_after_sec is not None:
                wait = max(wait, retry_after_sec)
            state["cooldown_until"] = now + wait
            try:
                print(
                    f"[mcp-bridge] optional engine cooldown: engine={engine} wait={int(wait)}s failures={int(state['failures'])}",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass


def _log_optional_engine_usage(
    used: set, skipped: List[Dict[str, Any]], failed_entries: Any, attempt: int, *, page: int = 1,
) -> None:
    """검색마다 보조 엔진을 썼는지, 실패했는지, 왜 뺐는지를 JSON 한 줄로 남긴다.

    예산(budget)으로 뺀 검색은 쿨다운과 달리 따로 로그가 없어서, 런이 끝난 뒤 사용·건너뜀 비율을 세려면 이 줄이 필요하다.
    """
    if not used and not skipped:
        return
    failed: List[List[str]] = []
    for entry in failed_entries or []:
        if isinstance(entry, (list, tuple)) and entry:
            name = str(entry[0]).strip()
            detail = str(entry[1])[:80] if len(entry) > 1 else ""
        else:
            name, detail = str(entry).strip(), ""
        if name in used:
            failed.append([name, detail])
    record = {
        "used": sorted(used),
        "failed": failed,
        "skipped": [{"engine": item.get("engine"), "reason": item.get("reason")} for item in skipped],
        "attempt": int(attempt),
        "page": page,
    }
    try:
        print(f"[mcp-bridge] optional engines: {json.dumps(record, ensure_ascii=False)}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _drop_engines(csv: str, drop: set) -> str:
    return ",".join(name for part in csv.split(",") if (name := part.strip()) and name not in drop)


def _split_optional_unresponsive(data: Any, optional_engines: set) -> Any:
    """보조 엔진의 정지·오류를 unresponsive_engines에서 분리한다.

    파이프라인은 unresponsive_engines가 하나라도 있으면 그 검색을 실패로 닫고 결과를 버릴 수 있다.
    MCP_SEARCH_OPTIONAL_ENGINES에 든 엔진(예: 요청이 몰리면 429로 180초 정지되는 google cse)은
    결과가 있을 때만 보태는 보조 엔진이므로, 그 엔진만 멈춘 검색은 나머지 엔진 기준으로 판단한다.
    분리한 항목은 optional_unresponsive_engines에 남긴다.
    """
    if not optional_engines or not isinstance(data, dict):
        return data
    core: List[Any] = []
    optional: List[Any] = []
    for entry in data.get("unresponsive_engines") or []:
        name = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
        (optional if str(name).strip() in optional_engines else core).append(entry)
    if not optional:
        return data
    out = dict(data)
    out["unresponsive_engines"] = core
    out["optional_unresponsive_engines"] = list(out.get("optional_unresponsive_engines") or []) + optional
    return out


def _dispatch_searxng_page(
    endpoint: str, params: Dict[str, str], headers: Dict[str, str], timeout_sec: float,
    optional_engines: set, attempt: int, dispatches: List[Dict[str, Any]],
    solver_dropped: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    params = dict(params)
    engines = params.get("engines")
    requested = engines.split(",") if engines else []
    used, skipped = _reserve_optional_engines(set(requested) & optional_engines)
    if engines is not None:
        params["engines"] = _drop_engines(engines, {entry["engine"] for entry in skipped})
    page = int(params["pageno"])
    sent = [name for name in params.get("engines", "").split(",") if name] if engines is not None else None
    record = {
        "provider": "searxng", "endpoint": endpoint, "attempt": attempt, "page": page,
        "requested_engines": requested, "sent_engines": sent, "optional_used": sorted(used),
        "optional_skipped": skipped,
    }
    dispatches.append(record)
    if solver_dropped:
        record["solver_dropped"] = solver_dropped
    optional_failed = []
    started = time.monotonic()
    try:
        if sent == []:
            record["status"] = "skipped"
            return None
        response = httpx.get(f"{endpoint.rstrip('/')}/search", params=params, headers=headers, timeout=timeout_sec)
        response.raise_for_status()
        try:
            data = response.json() if response.content else None
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise httpx.RemoteProtocolError("SearXNG response did not contain a results list")
        data = _split_optional_unresponsive(data, optional_engines)
        optional_failed = data.get("optional_unresponsive_engines") or []
        _record_optional_engine_outcome(used, optional_failed)
        counts: Dict[str, int] = {}
        for item in data["results"]:
            if isinstance(item, dict):
                engines = item.get("engines")
                names = engines if isinstance(engines, list) and engines else [item.get("engine")]
                for name in {name for name in names if isinstance(name, str) and name}:
                    counts[name] = counts.get(name, 0) + 1
        record.update(
            status="response", http_status=response.status_code,
            unresponsive_engines=data.get("unresponsive_engines") or [],
            optional_unresponsive_engines=optional_failed, raw_result_count=len(data["results"]),
            engine_result_counts=counts,
        )
        return data
    except httpx.HTTPStatusError as exc:
        record.update(status="http_error", http_status=exc.response.status_code)
        raise
    except httpx.HTTPError as exc:
        record.update(status="request_error", error=type(exc).__name__)
        raise
    finally:
        record["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        _log_optional_engine_usage(used, skipped, optional_failed, attempt, page=page)


def _dispatch_openserp_google(
    base_url: str, query: str, limit: int, timeout_sec: float, dispatches: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    engine = _OPENSERP_GOOGLE_ENGINE
    record = {"provider": "openserp", "attempt": 1, "page": 1, "requested_engines": [engine], "sent_engines": []}
    dispatches.append(record)
    if timeout_sec < 0.1:
        record.update(status="skipped", optional_skipped=[{"engine": engine, "reason": "deadline"}])
        return []
    if not _OPENSERP_GOOGLE_LOCK.acquire(blocking=False):
        record.update(status="skipped", optional_skipped=[{"engine": engine, "reason": "busy"}])
        return []
    started = time.monotonic()
    try:
        used, skipped = _reserve_optional_engines({engine})
        if not used:
            record.update(status="skipped", optional_skipped=skipped)
            return []
        record.update(sent_engines=[engine], optional_used=[engine])
        try:
            rows = search_openserp_google(base_url, query, limit, timeout_sec=timeout_sec)
        except OpenSerpError as exc:
            failure = [[engine, exc.code]]
            _record_optional_engine_outcome(used, failure, retry_after_sec=exc.retry_after_sec)
            record.update(status="error", optional_unresponsive_engines=failure)
            return []
        _record_optional_engine_outcome(used, [])
        record.update(status="response", raw_result_count=len(rows), engine_result_counts={engine: len(rows)})
        return rows
    finally:
        record["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        _OPENSERP_GOOGLE_LOCK.release()


def _contains_hangul(text: str) -> bool:
    return bool(re.search(r"[\uac00-\ud7a3]", text or ""))


def _extract_hangul_tokens(text: str) -> List[str]:
    toks = re.findall(r"[\uac00-\ud7a3]{2,}", text or "")
    # 길이가 너무 짧거나 의미 약한 범용어는 제외
    stop = {"검색", "정식", "제목", "작품", "작가", "추천", "리뷰", "웹소설", "소설"}
    out: List[str] = []
    seen = set()
    for t in toks:
        cand = [t]
        # 합성어를 보수적으로 분해해 부분 일치(예: 즉사무림 -> 즉사, 무림) 허용
        if len(t) >= 4:
            cand.extend([t[:2], t[2:]])
        if len(t) >= 6:
            cand.extend([t[:3], t[3:]])
        for c in cand:
            if c in stop or len(c) < 2:
                continue
            if c not in seen:
                seen.add(c)
                out.append(c)
    return out


def _is_korean_friendly_host(url: str) -> bool:
    try:
        from urllib.parse import urlparse

        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    if not host:
        return False
    if host.endswith(".kr"):
        return True
    for dom in _KOREAN_RESULT_DOMAINS:
        _d = str(dom or "").lower()
        if host == _d or host.endswith("." + _d):
            return True
    return False


def _host_matches(hostname: str, allowed: set[str]) -> bool:
    if not hostname:
        return False
    for dom in allowed:
        _d = str(dom or "").lower()
        if hostname == _d or hostname.endswith("." + _d):
            return True
    return False


def _classify_korean_host(url: str) -> str:
    try:
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    if _host_matches(host, _OFFICIAL_PLATFORM_DOMAINS):
        return "official"
    if _host_matches(host, _COMMUNITY_DOMAINS):
        return "community"
    if _host_matches(host, _REFERENCE_DOMAINS) or host.endswith(".tistory.com"):
        return "reference"
    if host.endswith(".kr"):
        return "korean"
    return "other"


def _is_direct_official_detail_url(url: str) -> bool:
    return bool(_DIRECT_OFFICIAL_DETAIL_URL_RE.search(str(url or "")))


def _is_direct_non_detail_url(url: str) -> bool:
    text = str(url or "")
    if not text:
        return True
    try:
        host = (urlparse(text).hostname or "").lower()
    except Exception:
        host = ""
    if _host_matches(host, _REFERENCE_DOMAINS) or _host_matches(host, _COMMUNITY_DOMAINS):
        return True
    return bool(_DIRECT_NON_DETAIL_URL_RE.search(text))


def _extract_query_core_tokens(query: str) -> List[str]:
    toks = re.findall(r"[\uac00-\ud7a3]{2,}[\u3131-\u314e]?", query or "")
    out: List[str] = []
    seen = set()
    for tok in toks:
        if tok in _QUERY_GENERIC_HANGUL_TOKENS or len(tok) < 2:
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _query_token_fragments(token: str) -> List[str]:
    norm = re.sub(r"\s+", "", token or "")
    if len(norm) < 4:
        return []
    frags: List[str] = []
    for cand in (norm[:2], norm[-2:], norm[:3], norm[-3:]):
        if len(cand) < 2 or cand in _QUERY_GENERIC_HANGUL_TOKENS:
            continue
        if cand not in frags:
            frags.append(cand)
    return frags


_PURPOSE_RELAXED_TITLE_RESOLUTION = {
    "official_title_verify",
    "platform_title_search",
    "title_search_community",
    "alias_bridge_search",
    "known_abbr_fullname_search",
    "abbreviation_fullname_search",
    "abbreviation_verification",
    "decoder_recall_verification",
    "adaptive_official_url",
    "adaptive_wiki",
}

_PURPOSE_HEADLESS_ALLOWED = {
    "official_title_verify",
    "platform_title_search",
    "adaptive_official_url",
    "abbreviation_verification",
    "title_search_community",
    "alias_bridge_search",
    "known_abbr_fullname_search",
    "abbreviation_fullname_search",
    "decoder_recall_verification",
}

_PURPOSE_HEADLESS_CRITICAL_OFFICIAL = {
    "official_title_verify",
    "platform_title_search",
    "adaptive_official_url",
    "abbreviation_verification",
}

_PURPOSE_HEADLESS_EXCLUDED = {
    "trope_discussion",
    "genre_trope_discussion",
    "recommendation",
    "recommendation_request",
    "term_definition",
    "dictionary",
    "meaning",
    "counter_evidence_character_track",
}

_PURPOSE_STRICT_ANCHOR = {
    "community_chain_search",
    "community_chain_verify",
    "character_verify",
    "character_event_reverse_track",
    "counter_evidence_character_track",
}

_NOVEL_CUE_TOKENS = {
    "웹소설", "소설", "문피아", "노벨피아", "시리즈", "카카오페이지", "조아라",
    "리디", "작가", "연재", "완결", "줄거리", "선호작", "추천수", "#novel",
}


def _purpose_key(raw: str) -> str:
    return str(raw or "").split(":", 1)[0].strip().lower()


def _has_novel_cues(text: str) -> bool:
    norm = (text or "").lower()
    if not norm:
        return False
    return any(tok.lower() in norm for tok in _NOVEL_CUE_TOKENS)


def _source_bound_compound_wiki_character_role(
    query: str, item: Dict[str, Any], purpose: str,
) -> bool:
    """Keep an exact work wiki row when a compound query names its character.

    This is search-row retention only. It does not decide the work identity or
    bypass the later relation and publication gates.
    """
    if _purpose_key(purpose) != "title_anchor_exact_probe":
        return False
    query_text = str(query or "").strip()
    if not re.fullmatch(r"[가-힣]{6,20}", query_text):
        return False
    url = str(item.get("url") or "").strip()
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if (parsed.hostname or "").lower() not in {"namu.wiki", "thewiki.kr"}:
        return False
    if not parsed.path.startswith("/w/"):
        return False
    page_title = unquote(parsed.path[3:]).replace("_", " ").strip()
    row_title = str(item.get("title") or "").strip()
    normalize = lambda value: re.sub(r"[^0-9A-Za-z가-힣]", "", value.lower())
    if not page_title or "/" in page_title or normalize(page_title) != normalize(row_title):
        return False
    content = str(item.get("content") or "").strip()
    if not content:
        return False
    clauses = [part.strip() for part in re.split(r"(?<=[.!?。！？])|[\r\n]+", content) if part.strip()]
    nonaffirmative = re.compile(
        r"[?？]|다른\s*(?:작품|소설)|별개|비교(?!적)|아니|않|없|오인|혼동|착각|무관|"
        r"(?:일|인|했을)\s*수(?:도)?\s*있|가정|추정|소문|것\s*같|듯(?:하|싶)|"
        r"등장하지|나오지|(?:의부|스승|등장인물|주인공).{0,8}(?:아니|아님)"
    )
    for index, clause in enumerate(clauses):
        if nonaffirmative.search(clause):
            continue
        following = " ".join(clauses[index + 1:index + 3])
        if re.match(r"^(?:아니|정정|틀리|오류|그렇지\s*않)", following) or re.search(
            r"다른\s*(?:작품|소설)|별개|무관|"
            r"(?:이|해당)\s*작품.{0,12}(?:나오지|등장하지|아니)", following,
        ):
            continue
        for length in (2, 3, 4):
            if len(query_text) - length < 3:
                continue
            character = re.escape(query_text[-length:])
            if re.search(
                rf"(?<![0-9A-Za-z가-힣]){character}"
                r"(?:은|는|이|가|의)?\s*(?:작가|저자)(?:는|은|가|를|의)?(?![0-9A-Za-z가-힣])",
                clause,
            ):
                continue
            role = re.compile(
                rf"(?<![0-9A-Za-z가-힣]){character}"
                rf"(?:은|는|이|가|을|를|의|도|만)?(?![0-9A-Za-z가-힣]).{{0,24}}"
                r"(?:주인공|등장인물|캐릭터|인물|의부|스승)"
            )
            if role.search(clause):
                return True
    return False


def _non_korean_noise_reason(query: str, item: Dict[str, Any], purpose: str = "") -> Optional[str]:
    """
    한글 질의에서 한국 웹소설 문맥과 무관한 외국어 결과의 필터 사유를 반환한다.

    None 이면 유지, 문자열이면 해당 사유로 브릿지에서 제외한다.
    """
    if not _contains_hangul(query):
        return None
    url = str(item.get("url") or "")
    # 0) 노이즈 도메인 블랙리스트 (중국 포털, 인도 정부 등)
    try:
        _host = (urlparse(url).hostname or "").lower()
    except Exception:
        _host = ""
    if _is_blacklisted_host(_host):
        return f"blacklisted_host:{_host or 'unknown'}"
    title = str(item.get("title") or "")
    content = str(item.get("content") or "")
    merged = f"{title} {content}"
    host_kind = _classify_korean_host(url)
    purpose_key = _purpose_key(purpose)
    novel_cues = _has_novel_cues(merged)
    # 2) 한글이 전혀 없으면 바로 노이즈
    if not _contains_hangul(merged):
        return f"no_hangul:{host_kind}"
    # 3) 질의의 한글 핵심 토큰이 스니펫에 없으면 노이즈
    q_tokens = _extract_query_core_tokens(query)
    if q_tokens:
        merged_norm = re.sub(r"\s+", "", merged)
        full_overlap = any(tok in merged_norm for tok in q_tokens)
        frag_overlap = any(
            frag in merged_norm
            for tok in q_tokens
            for frag in _query_token_fragments(tok)
        )
        if purpose_key in _PURPOSE_RELAXED_TITLE_RESOLUTION:
            # 제목/플랫폼 검증 계열은 약칭→정식명 브리지가 필요한 경우가 많다.
            # 공식/커뮤니티/참고 도메인에서는 "웹소설/연재/작가/플랫폼" 단서가 있으면
            # 질의 토큰 직접 일치가 약해도 일단 후보를 남긴다.
            if host_kind == "official":
                if not (full_overlap or frag_overlap or novel_cues):
                    return f"token_mismatch:{host_kind}"
            elif host_kind in {"community", "reference", "korean"}:
                if not (full_overlap or frag_overlap or novel_cues):
                    return f"token_mismatch:{host_kind}"
            else:
                if not (full_overlap or frag_overlap):
                    return f"token_mismatch:{host_kind or 'other'}"
        elif purpose_key in _PURPOSE_STRICT_ANCHOR:
            # 캐릭터/체인 검색은 인명 일반어 노이즈가 많아서 더 엄격하게 본다.
            if not (full_overlap or frag_overlap):
                return f"strict_anchor_mismatch:{host_kind or 'other'}"
            if len(q_tokens) <= 1 and not novel_cues:
                return f"strict_anchor_without_novel_cue:{host_kind or 'other'}"
        elif host_kind == "official":
            if not (full_overlap or frag_overlap):
                return f"token_mismatch:{host_kind}"
        elif host_kind == "community":
            if not (full_overlap or frag_overlap):
                return f"token_mismatch:{host_kind}"
        elif host_kind in {"reference", "korean"}:
            if not full_overlap and not _source_bound_compound_wiki_character_role(
                query, item, purpose,
            ):
                return f"token_mismatch:{host_kind}"
        else:
            if not full_overlap:
                return f"token_mismatch:{host_kind or 'other'}"
    # 4) 중국어/일본어/베트남어 위주 콘텐츠 탐지 (한글이 있더라도 중국어가 더 많으면 노이즈)
    _cjk_non_hangul = len(re.findall(r'[\u4e00-\u9fff\u3040-\u309f\u30a0-\u30ff]', merged))
    _hangul_count = len(re.findall(r'[\uac00-\ud7a3]', merged))
    if _cjk_non_hangul > 0 and _cjk_non_hangul > _hangul_count * 2:
        return f"cjk_dominant:{host_kind or 'other'}"
    return None


def _is_non_korean_noise_result(query: str, item: Dict[str, Any], purpose: str = "") -> bool:
    return _non_korean_noise_reason(query, item, purpose) is not None


def _merge_count_map(dst: Dict[str, int], src: Dict[str, int]) -> None:
    for key, value in (src or {}).items():
        if not key:
            continue
        try:
            delta = int(value)
        except Exception:
            continue
        if delta <= 0:
            continue
        dst[key] = int(dst.get(key, 0)) + delta


def _filter_korean_noise(
    query: str,
    items: List[Dict[str, Any]],
    purpose: str = "",
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    kept: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    reason_counts: Dict[str, int] = {}

    for item in items or []:
        if not isinstance(item, dict):
            continue
        reason = _non_korean_noise_reason(query, item, purpose)
        if not reason:
            kept.append(item)
            continue
        reason_key = str(reason).split(":", 1)[0].strip() or "unknown"
        reason_counts[reason_key] = int(reason_counts.get(reason_key, 0)) + 1
        removed_item = dict(item)
        removed_item["filter_reason"] = reason
        removed.append(removed_item)

    return kept, removed, reason_counts


def _dedupe_search_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    deduped: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        key = (url, title)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _dedupe_by_url(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    deduped: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_title_url: set[tuple[str, str]] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if url:
            key_url = re.sub(r"#.*$", "", url)
            if key_url in seen_urls:
                continue
            seen_urls.add(key_url)
        else:
            key = (title, str(item.get("content") or "")[:80])
            if key in seen_title_url:
                continue
            seen_title_url.add(key)
        deduped.append(item)
    return deduped


_DIRECT_SEARCH_PROVIDERS = {"naver", "bing"}
_DIRECT_SEARCH_EXCLUDED_HOSTS = {
    "search.naver.com",
    "m.search.naver.com",
    "www.naver.com",
    "naver.com",
    "search.shopping.naver.com",
    "dict.naver.com",
    "map.naver.com",
    "m.map.naver.com",
    "book.naver.com",
    "ader.naver.com",
    "adcr.naver.com",
    "m.adcr.naver.com",
    "www.bing.com",
    "bing.com",
    "www.google.com",
    "google.com",
    "search.daum.net",
}


class _SearchAnchorParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._in_anchor = False
        self._href = ""
        self._parts: List[str] = []
        self.anchors: List[Dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "a":
            return
        attr_map = {str(k).lower(): str(v or "") for k, v in attrs}
        href = attr_map.get("href", "").strip()
        if not href:
            return
        self._in_anchor = True
        self._href = urljoin(self.base_url, href)
        self._parts = []

    def handle_data(self, data: str) -> None:
        if self._in_anchor and data:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or not self._in_anchor:
            return
        text = re.sub(r"\s+", " ", " ".join(self._parts)).strip()
        if text and self._href:
            self.anchors.append({"title": text, "url": self._href})
        self._in_anchor = False
        self._href = ""
        self._parts = []


def _decode_bing_redirect_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        encoded = (qs.get("u") or [""])[0]
        if not encoded:
            return url
        if encoded.startswith("a1"):
            encoded = encoded[2:]
        padded = encoded + "=" * (-len(encoded) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", "ignore")
        return decoded if decoded.startswith(("http://", "https://")) else url
    except Exception:
        return url


def _clean_direct_search_url(url: str) -> str:
    candidate = unquote(str(url or "").strip())
    if not candidate:
        return ""
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if host in {"www.bing.com", "bing.com"} and parsed.path.startswith("/ck/"):
        candidate = _decode_bing_redirect_url(candidate)
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower()
    if host in _DIRECT_SEARCH_EXCLUDED_HOSTS:
        qs = parse_qs(parsed.query)
        for key in ("url", "u", "r", "target"):
            for raw in qs.get(key, []):
                decoded = _decode_bing_redirect_url(unquote(raw))
                if decoded.startswith(("http://", "https://")):
                    return _clean_direct_search_url(decoded)
        return ""
    if not candidate.startswith(("http://", "https://")):
        return ""
    if re.search(r"\.(?:css|js|png|jpe?g|gif|svg|ico)(?:$|[?#])", candidate, re.IGNORECASE):
        return ""
    return candidate


def _is_naver_original_product_id_url(url: str) -> bool:
    """Search-form Series identifiers need normal fetch/redirect before detail use."""
    try:
        parsed = urlparse(str(url or ""))
        query = parse_qs(parsed.query, keep_blank_values=True)
        original_ids = [value for key, values in query.items()
                        if key.lower() == "originalproductid" for value in values]
        return bool(
            parsed.scheme == "https"
            and (parsed.hostname or "").lower() in {"series.naver.com", "m.series.naver.com"}
            and parsed.username is None and parsed.password is None
            and parsed.port is None and "#" not in url
            and parsed.path.lower() in {"/novel/detail.series", "/novel/detail.nhn"}
            and len(query) == 1 and len(original_ids) == 1
            and re.fullmatch(r"[0-9]+", original_ids[0]) is not None
        )
    except ValueError:
        return False


def _title_from_direct_url(url: str) -> str:
    try:
        parsed = urlparse(url or "")
        host = (parsed.hostname or "").lower()
        path = unquote(parsed.path or "")
    except Exception:
        return ""
    if host == "namu.wiki" and path.startswith("/w/"):
        title = path.split("/w/", 1)[1].split("/", 1)[0]
        return re.sub(r"[_\s]+", " ", title).strip()
    if host in {"arca.live"} and "/b/" in path:
        return ""
    return ""


def _is_direct_search_breadcrumb_title(title: str, url: str) -> bool:
    clean = re.sub(r"\s+", " ", title or "").strip()
    if not clean:
        return True
    lower = clean.lower()
    try:
        host = (urlparse(url or "").hostname or "").lower()
    except Exception:
        host = ""
    if clean in {"NAVER", "Bing", "Google", "Daum"}:
        return True
    if clean.endswith("›"):
        return True
    if "›" in clean and host:
        host_label = host.replace("www.", "").split(".", 1)[0]
        if host_label and host_label in lower and len(clean) <= 80:
            return True
    if host and lower in {host, host.replace("www.", ""), f"{host} ›"}:
        return True
    return False


def _direct_search_url(provider: str, query: str) -> str:
    from urllib.parse import urlencode

    if provider == "naver":
        return "https://search.naver.com/search.naver?" + urlencode({"query": query})
    if provider == "bing":
        return "https://www.bing.com/search?" + urlencode({"q": query})
    raise ValueError(f"unsupported direct search provider: {provider}")


def _normalize_direct_search_items(
    *,
    html: str,
    provider: str,
    base_url: str,
    query: str,
    purpose: str,
    limit: int,
) -> List[Dict[str, Any]]:
    parser = _SearchAnchorParser(base_url)
    try:
        parser.feed(html or "")
    except Exception:
        return []
    items: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()
    for anchor in parser.anchors:
        title = re.sub(r"\s+", " ", str(anchor.get("title") or "")).strip()
        url = _clean_direct_search_url(anchor.get("url") or "")
        if not title or len(title) < 2 or not url:
            continue
        clean_title = re.sub(r"\s*[-|:]\s*(네이버\s*검색|Bing|검색)$", "", title).strip()
        if _is_direct_search_breadcrumb_title(clean_title or title, url):
            recovered_title = _title_from_direct_url(url)
            if not recovered_title:
                continue
            clean_title = recovered_title
        item = {
            "title": clean_title or title,
            "url": url,
            "content": clean_title or title,
            "engine": f"direct_{provider}",
            "source_url_original": url,
            "official_detail_verified": False,
            "official_detail_verification_state": "hold_pending_normal_fetch_redirect",
        }
        if _non_korean_noise_reason(query, item, purpose):
            continue
        key = re.sub(r"#.*$", "", url)
        if key in seen_urls:
            continue
        seen_urls.add(key)
        items.append(item)
        if len(items) >= limit:
            break
    return items


def _direct_search_fallback_reason(
    *,
    filtered_items: List[Dict[str, Any]],
    degraded: bool,
    possible_throttle: bool,
    num_results: int,
    raw_items: Optional[List[Dict[str, Any]]] = None,
    filtered_out_items: Optional[List[Dict[str, Any]]] = None,
    filter_reason_counts: Optional[Dict[str, int]] = None,
) -> str:
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK", True):
        return ""
    accepted_count = len(filtered_items or [])
    raw_count = len(raw_items or [])
    reason_counts = filter_reason_counts or {}
    mismatch_count = sum(
        int(reason_counts.get(key, 0) or 0)
        for key in ("token_mismatch", "no_hangul", "blacklisted_host", "cjk_dominant")
    )
    noise_ratio = _foreign_noise_ratio(list(filtered_out_items or []) + list(raw_items or []))
    if accepted_count == 0:
        if raw_count >= 8 and mismatch_count >= max(4, raw_count // 2):
            return "low_bridge_after_filter"
        if raw_count >= 8 and noise_ratio >= 0.65:
            return "foreign_noise_dominant"
        return "empty_results"
    if (degraded or possible_throttle) and accepted_count < min(3, max(1, num_results // 3)):
        return "degraded_low_accepted"
    if raw_count >= 8 and accepted_count <= 2 and mismatch_count >= max(4, raw_count // 2):
        return "low_bridge_after_filter"
    if raw_count >= 8 and noise_ratio >= 0.65 and accepted_count < num_results:
        return "foreign_noise_dominant"
    return ""


def _run_exact_title_direct_fallback_reason(
    request: SearchRequest,
    *,
    filtered_items: List[Dict[str, Any]],
    raw_items: List[Dict[str, Any]],
    filtered_out_items: List[Dict[str, Any]],
) -> str:
    """Fail-closed direct-search gate for a scoped exact-title research bridge."""
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK", False):
        return ""
    if _purpose_key(request.purpose) != "official_title_verify":
        return ""
    if not _run_direct_source_binding_digest(request):
        return ""
    if filtered_items:
        return ""
    if not raw_items:
        return "run_exact_title_empty"
    if len(raw_items) != 10 or len(filtered_out_items) != 10:
        return ""
    unrelated_reasons = ("token_mismatch:", "no_hangul:", "blacklisted_host:", "cjk_dominant:")
    for raw, rejected in zip(raw_items, filtered_out_items):
        if not isinstance(raw, dict) or not isinstance(rejected, dict):
            return ""
        url = str(raw.get("url") or "").strip()
        if not url or "filter_reason" in raw:
            return ""
        # _filter_korean_noise copies the exact raw item and adds one reason.
        # A matching URL alone does not bind a rejection to its source row.
        if {key: value for key, value in rejected.items() if key != "filter_reason"} != raw:
            return ""
        reason = str(rejected.get("filter_reason") or "")
        if not reason.startswith(unrelated_reasons):
            return ""
        if _non_korean_noise_reason(request.query, raw, request.purpose) != reason:
            return ""
    return "run_exact_title_irrelevant10"


def _run_direct_source_binding_digest(request: SearchRequest) -> str:
    """Validate one pinned run/row and return its runtime source receipt digest."""
    run_id = str(request.run_id or "").strip()
    post_id = str(request.post_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", run_id):
        return ""
    if not re.fullmatch(r"[0-9]{1,20}", post_id):
        return ""
    if run_id != os.getenv("MCP_DIRECT_SEARCH_RUN_ID", "").strip():
        return ""
    if post_id != os.getenv("MCP_DIRECT_SEARCH_POST_ID", "").strip():
        return ""
    receipt = request.source_receipt
    fields = {
        "schema_version", "run_id", "post_id", "canonical_title",
        "author_alias_span", "author_source", "original_post_sha256",
        "alias_relation_evidence_ref", "alias_relation_evidence_sha256",
        "relation_kind", "required_site_query",
    }
    if not isinstance(receipt, dict) or set(receipt) != fields:
        return ""
    if any(not isinstance(receipt.get(key), str) for key in fields):
        return ""
    if (receipt["schema_version"] != "source_bound_canonical_title_v1"
            or receipt["relation_kind"] != "alias_of"
            or receipt["run_id"] != run_id
            or receipt["post_id"] != post_id
            or receipt["author_source"] not in {"author_title", "author_body"}):
        return ""
    normalized_query = re.sub(r"\s+", " ", request.query or "").strip()
    normalized_title = re.sub(r"\s+", " ", receipt["canonical_title"]).strip()
    if not normalized_query or normalized_query != normalized_title:
        return ""
    if re.search(r"(?i)(?:\bsite:|https?://|[\"“”‘’])", normalized_query):
        return ""
    if receipt["required_site_query"] not in {
        f'site:novelpia.com/novel "{normalized_title}"',
        f'site:munpia.com "{normalized_title}"',
    }:
        return ""
    if not 1 <= len(receipt["author_alias_span"].strip()) <= 120:
        return ""
    if not 1 <= len(receipt["alias_relation_evidence_ref"].strip()) <= 500:
        return ""
    if not all(re.fullmatch(r"[0-9a-f]{64}", receipt[key]) for key in (
        "original_post_sha256", "alias_relation_evidence_sha256",
    )):
        return ""
    from hashlib import sha256
    from json import dumps

    digest = sha256(dumps(
        receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return digest


def _direct_search_fallback_readyz_ok() -> bool:
    if _env_bool("MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY", False):
        return False
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK_READYZ_OK", False):
        return False
    if not _env_bool("MCP_DIRECT_SEARCH_FALLBACK", True):
        return False
    providers = [
        p.strip().lower()
        for p in os.getenv("MCP_DIRECT_SEARCH_PROVIDERS", "naver,bing").split(",")
        if p.strip().lower() in _DIRECT_SEARCH_PROVIDERS
    ]
    return bool(providers)


def _call_direct_search_fallback(query: str, num_results: int, purpose: str) -> Dict[str, Any]:
    providers_raw = os.getenv("MCP_DIRECT_SEARCH_PROVIDERS", "naver,bing")
    providers = list(dict.fromkeys(
        p.strip().lower()
        for p in providers_raw.split(",")
        if p.strip().lower() in _DIRECT_SEARCH_PROVIDERS
    )) or ["naver", "bing"]
    try:
        timeout_sec = max(3.0, min(float(os.getenv("MCP_DIRECT_SEARCH_TIMEOUT_SEC", "12")), 30.0))
    except Exception:
        timeout_sec = 12.0
    max_items = max(1, min(int(num_results or DEFAULT_NUM_RESULTS), 10))
    headers = {
        "User-Agent": _random_browser_ua(),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    used_providers: List[str] = []
    attempted_providers: List[str] = []
    for provider in providers:
        attempted_providers.append(provider)
        search_url = _direct_search_url(provider, query)
        try:
            resp = httpx.get(search_url, headers=headers, timeout=timeout_sec, follow_redirects=True)
            resp.raise_for_status()
            found = _normalize_direct_search_items(
                html=resp.text,
                provider=provider,
                base_url=search_url,
                query=query,
                purpose=purpose,
                limit=max_items,
            )
            if found:
                used_providers.append(provider)
                items = _dedupe_by_url(items + found)
            if len(items) >= max_items:
                break
        except Exception as exc:
            errors.append(f"{provider}:{exc}")
    return {
        "results": _rank_direct_search_items(items, query)[:max_items],
        "count": len(_rank_direct_search_items(items, query)[:max_items]),
        "providers": used_providers,
        "attempted_providers": attempted_providers,
        "errors": errors[-5:],
    }


def _rank_direct_search_items(items: List[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    def _rank(item: Dict[str, Any], idx: int) -> tuple[int, int, int]:
        url = str(item.get("url") or "")
        kind = _classify_korean_host(url)
        if _is_direct_official_detail_url(url):
            tier = 0
        elif kind == "official" and not _is_direct_non_detail_url(url):
            tier = 1
        else:
            tier = {
                "official": 2,
                "reference": 3,
                "community": 4,
                "korean": 5,
            }.get(kind, 6)
        merged = re.sub(r"\s+", "", f"{item.get('title') or ''} {item.get('content') or ''}")
        overlap = sum(1 for tok in _extract_query_core_tokens(query) if tok and tok in merged)
        return (tier, -overlap, idx)

    return [
        item
        for _, item in sorted(
            enumerate(items or []),
            key=lambda pair: _rank(pair[1], pair[0]),
        )
    ]


def _has_official_platform_result(items: List[Dict[str, Any]]) -> bool:
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            host = (urlparse(str(item.get("url") or "")).hostname or "").lower()
        except Exception:
            host = ""
        if _host_matches(host, _OFFICIAL_PLATFORM_DOMAINS):
            return True
    return False


def _is_short_generic_query(query: str) -> bool:
    tokens = _extract_query_core_tokens(query)
    if not tokens:
        return True
    non_generic = [tok for tok in tokens if tok not in _QUERY_GENERIC_HANGUL_TOKENS]
    if len(non_generic) == 1 and len(non_generic[0]) <= 2:
        return True
    return False


def _is_meaning_only_query(query: str, purpose: str) -> bool:
    purpose_key = _purpose_key(purpose)
    if purpose_key in {"term_definition", "dictionary", "meaning"}:
        return True
    q = str(query or "")
    if re.search(r"(뜻|의미|차이|무슨\s*뜻|무슨\s*의미)", q) and not re.search(
        r"(정식\s*제목|작품명|웹소설|소설|노벨피아|문피아|시리즈|카카오페이지)",
        q,
    ):
        return True
    return False


def _foreign_noise_ratio(items: List[Dict[str, Any]]) -> float:
    if not items:
        return 0.0
    noisy = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        reason = str(item.get("filter_reason") or "")
        if reason.startswith(("no_hangul", "blacklisted_host", "cjk_dominant", "token_mismatch")):
            noisy += 1
            continue
        merged = f"{item.get('title') or ''} {item.get('content') or ''}"
        hangul = len(re.findall(r"[\uac00-\ud7a3]", merged))
        cjk = len(re.findall(r"[\u4e00-\u9fff\u3040-\u30ff]", merged))
        latin = len(re.findall(r"[A-Za-z]", merged))
        if (cjk > hangul * 2 and cjk > 6) or (latin > max(20, hangul * 5)):
            noisy += 1
    return noisy / max(1, len(items))


def _headless_fallback_reason(
    *,
    request: SearchRequest,
    filtered_items: List[Dict[str, Any]],
    raw_items: List[Dict[str, Any]],
    filtered_out_items: List[Dict[str, Any]],
    filter_reason_counts: Dict[str, int],
    degraded: bool,
    possible_throttle: bool,
    num_results: int,
) -> Optional[str]:
    if not HEADLESS_SEARCH_ENABLED:
        return None
    if time.time() < _HEADLESS_BACKOFF_UNTIL:
        return None
    query = request.query.strip()
    purpose_key = _purpose_key(request.purpose)
    if not _contains_hangul(query):
        return None
    if purpose_key in _PURPOSE_HEADLESS_EXCLUDED:
        return None
    if _is_meaning_only_query(query, request.purpose):
        return None
    if _is_short_generic_query(query):
        return None

    accepted_count = len(filtered_items or [])
    raw_count = len(raw_items or [])
    official_missing = not _has_official_platform_result(filtered_items)
    allowed_purpose = purpose_key in _PURPOSE_HEADLESS_ALLOWED
    critical_official_purpose = purpose_key in _PURPOSE_HEADLESS_CRITICAL_OFFICIAL
    noise_ratio = _foreign_noise_ratio(list(filtered_out_items or []) + list(raw_items or []))
    mismatch_count = sum(
        int(filter_reason_counts.get(key, 0))
        for key in ("token_mismatch", "no_hangul", "blacklisted_host", "cjk_dominant")
    )

    if accepted_count == 0:
        return "empty_results"
    if (degraded or possible_throttle) and accepted_count < min(3, max(1, num_results // 3)):
        return "degraded_low_accepted"
    if raw_count >= 8 and accepted_count <= 2 and mismatch_count >= max(4, raw_count // 2):
        return "low_bridge_after_filter"
    if raw_count >= 8 and noise_ratio >= 0.65 and accepted_count < num_results:
        return "foreign_noise_dominant"
    if critical_official_purpose and official_missing and accepted_count < min(5, max(2, num_results // 2)):
        return "official_candidate_missing"
    if allowed_purpose and official_missing and (degraded or accepted_count < 3 or mismatch_count >= 5):
        return "official_candidate_missing"
    return None


def _call_headless_search(query: str, num_results: int, purpose: str) -> Dict[str, Any]:
    global _HEADLESS_BACKOFF_UNTIL
    try:
        response = httpx.post(
            HEADLESS_SEARCH_URL,
            json={
                "query": query,
                "num_results": max(1, min(int(num_results or 10), 10)),
                "purpose": purpose or "",
            },
            timeout=45.0,
        )
        response.raise_for_status()
        payload = response.json() if response.content else {}
        if bool(payload.get("blocked")):
            _HEADLESS_BACKOFF_UNTIL = time.time() + HEADLESS_COOLDOWN_SEC
        return payload if isinstance(payload, dict) else {"results": [], "blocked": False, "raw_total": 0}
    except Exception as exc:
        _HEADLESS_BACKOFF_UNTIL = time.time() + min(HEADLESS_COOLDOWN_SEC, 120)
        try:
            print(f"[mcp-bridge] headless fallback failed: {exc!r}", file=sys.stderr, flush=True)
        except Exception:
            pass
        return {"results": [], "blocked": False, "raw_total": 0, "error": str(exc)}


def _normalize_headless_items(payload: Dict[str, Any], query: str, purpose: str) -> List[Dict[str, Any]]:
    raw_results = payload.get("results") or []
    normalized: List[Dict[str, Any]] = []
    if not isinstance(raw_results, list):
        return normalized
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        candidate = {
            "title": str(item.get("title") or "").strip(),
            "url": str(item.get("url") or "").strip(),
            "content": str(item.get("content") or "").strip(),
            "engine": str(item.get("engine") or "headless_google").strip() or "headless_google",
        }
        if not candidate["title"] or not candidate["url"]:
            continue
        if _non_korean_noise_reason(query, candidate, purpose):
            continue
        normalized.append(candidate)
    return normalized


def _build_search_preview_items(items: List[Dict[str, Any]], *, limit: int = 5) -> List[Dict[str, Any]]:
    preview: List[Dict[str, Any]] = []
    try:
        safe_limit = max(1, min(int(limit), 10))
    except Exception:
        safe_limit = 5

    for item in (items or [])[:safe_limit]:
        if not isinstance(item, dict):
            continue
        preview.append(
            {
                "title": str(item.get("title") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "content": str(item.get("content") or "").strip()[:240],
                "engine": str(item.get("engine") or "").strip(),
                "filter_reason": str(item.get("filter_reason") or "").strip(),
            }
        )
    return preview


# ── 솔버 스택 접목: 차단 게이트(기본 off — SOLVERKIT_SOLVER_ENABLED로 켠다) ──
# 페이지 표면 주입 지점 — callable이면 차단된 경로에 솔버 체인을 부를 수 있다(기본 없음:
# 감지·게이트·기록·에스컬레이션 구조 단계만 동작). 브라우저 서비스/원격 CDP 래퍼 연결 지점.
SOLVER_PAGE_FACTORY: Optional[Callable[[], Any]] = None
_SOLVER_GATE = solver_gate.SolverGate.from_env()


@app.get("/readyz")
@app.get("/healthz/deep")
def readyz():
    """깊은 준비 상태 확인 — SearXNG/headless 연결까지 확인한다."""
    urls = _get_searchxng_urls()
    checks: List[Dict[str, Any]] = []
    any_ok = False
    for u in urls:
        try:
            resp = httpx.get(f"{u}/healthz", timeout=5.0)
            ok = bool(resp.status_code == 200)
            checks.append(
                {
                    "url": u,
                    "ok": ok,
                    "status_code": resp.status_code,
                    "backoff_until": _ENDPOINT_BACKOFF_UNTIL.get(u, 0.0),
                }
            )
            any_ok = any_ok or ok
        except Exception as e:
            checks.append(
                {
                    "url": u,
                    "ok": False,
                    "error": str(e),
                    "backoff_until": _ENDPOINT_BACKOFF_UNTIL.get(u, 0.0),
                }
            )
    headless_ok = _headless_health_ok()
    direct_fallback_ready = _direct_search_fallback_readyz_ok()
    payload: Dict[str, Any] = {
        "status": "ok" if (any_ok or headless_ok or direct_fallback_ready) else "degraded",
        "searxng": any_ok,
        "headless_search": headless_ok,
        "direct_search_fallback": direct_fallback_ready,
        "direct_search_degraded_provider": bool(direct_fallback_ready and not any_ok and not headless_ok),
        "checks": checks,
    }
    if _SOLVER_GATE.enabled:
        # 솔버 건강 신호는 별도 필드로만 노출한다 — 전체 ok/degraded 판정은 건드리지 않는다
        # (선택 엔진 오류 처리 원칙과 같은 계열, 커밋 142b76e의 준비 상태 정합).
        payload["solver"] = _SOLVER_GATE.status()
    return payload


def _headless_health_ok() -> bool:
    if not HEADLESS_SEARCH_ENABLED:
        return False
    try:
        url = HEADLESS_SEARCH_URL.rsplit("/", 1)[0].rstrip("/") + "/healthz"
        response = httpx.get(url, timeout=2.0)
        if response.status_code != 200:
            return False
        payload = response.json()
        return isinstance(payload, dict) and payload.get("status") == "ok"
    except Exception:
        return False


@app.post("/mcp/search")
def mcp_search(request: SearchRequest) -> Dict[str, Any]:
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="query is required")

    started = time.monotonic()
    num_results = request.num_results or DEFAULT_NUM_RESULTS
    params = {"q": request.query, "format": "json", "safesearch": "0", "pageno": "1"}
    default_language = os.getenv("MCP_SEARCH_LANGUAGE", "ko-KR").strip()
    if default_language:
        params["language"] = default_language
    try:
        max_retries = max(0, min(int(os.getenv("MCP_SEARCH_MAX_RETRIES", "1")), 8))
    except Exception:
        max_retries = 1
    try:
        max_pages = max(1, min(int(os.getenv("MCP_SEARCH_MAX_PAGES", "2")), 5))
    except Exception:
        max_pages = 2
    try:
        backoff_ms = max(50, min(int(os.getenv("MCP_SEARCH_RETRY_BACKOFF_MS", "250")), 5000))
    except Exception:
        backoff_ms = 250
    retry_on_empty = _env_bool("MCP_SEARCH_RETRY_ON_EMPTY", True)
    soft_fail = _env_bool("MCP_SEARCH_SOFT_FAIL", True)
    timeout_sec = float(os.getenv("MCP_SEARCH_TIMEOUT_SEC", "20"))
    endpoint_candidates = _active_searchxng_urls()
    if _SOLVER_GATE.enabled:
        # 솔버 게이트: 차단 중(쿨다운·서킷·소프트 스로틀)인 엔드포인트를 후보에서 뺀다(기본 off — 불변).
        kept_urls, dropped_endpoints = _SOLVER_GATE.gated_endpoints(endpoint_candidates)
        if dropped_endpoints and kept_urls:
            endpoint_candidates = kept_urls
            try:
                print(
                    "[mcp-bridge] solver gate: endpoints skipped: "
                    + json.dumps(dropped_endpoints, ensure_ascii=False),
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass
    # 기본 엔진을 명시해 인스턴스 기본값(yahoo/wikidata 등) 유입을 방지한다.
    # presearch는 access denied가 반복되어 모든 검색을 degraded로 만들 수 있어 기본값에서 제외한다.
    # CAPTCHA가 잦은 startpage/duckduckgo/brave는 기본값에서 제외한다.
    _query_has_hangul = _contains_hangul(request.query)
    _default_primary = "google,bing,webcrawler,naver"
    _default_fallback = "webcrawler,google,bing,naver"
    primary_engines = _sanitize_engines(
        os.getenv("MCP_SEARCH_ENGINES", _default_primary).strip(),
        _default_primary,
    )
    fallback_engines = _sanitize_engines(
        os.getenv("MCP_SEARCH_FALLBACK_ENGINES", _default_fallback).strip(),
        _default_fallback,
    )
    optional_engines = _optional_engine_names()
    openserp_google_url = os.getenv("MCP_OPENSERP_GOOGLE_URL", "").strip()
    if openserp_google_url:
        primary_engines = _drop_engines(primary_engines, _SEARXNG_GOOGLE_ENGINES)
        fallback_engines = _drop_engines(fallback_engines, _SEARXNG_GOOGLE_ENGINES)
    dispatches: List[Dict[str, Any]] = []

    # SearXNG botdetection은 X-Forwarded-For / X-Real-IP 헤더가 없으면 에러/차단을 유발할 수 있음.
    # 실제 브라우저 UA 로테이션으로 업스트림 검색엔진 차단 회피
    headers = {
        "User-Agent": _random_browser_ua(),
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
        "X-Forwarded-Proto": "http",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    data: Dict[str, Any] = {}
    attempts = 0
    possible_throttle = False
    retry_errors: List[str] = []
    used_endpoint = endpoint_candidates[0] if endpoint_candidates else SEARCHXNG_URL.rstrip("/")
    local_endpoint = used_endpoint
    remote_candidates = endpoint_candidates[1:] if len(endpoint_candidates) > 1 else []

    _local_degraded = False  # 로컬 인스턴스에서 연속 저하 감지
    pages_fetched = 0
    raw_items: List[Dict[str, Any]] = []
    filtered_items: List[Dict[str, Any]] = []
    filtered_out_items: List[Dict[str, Any]] = []
    filter_reason_counts: Dict[str, int] = {}

    for attempt in range(max_retries + 1):
        attempts = attempt + 1
        raw_items = []
        filtered_items = []
        filtered_out_items = []
        filter_reason_counts = {}
        pages_fetched = 0
        # 재시도 전략:
        # 1) local + primary engines
        # 2) local + fallback engines (단, 로컬 저하면 즉시 remote로 전환)
        # 원격 기본 엔진은 bridge가 엔진 목록을 제어할 필요가 없는 경우에만 사용한다.
        if attempt == 0:
            used_endpoint = local_endpoint
        elif attempt == 1 and not _local_degraded:
            used_endpoint = local_endpoint
        else:
            if remote_candidates:
                # 로컬 저하 시 attempt=1부터 바로 원격 사용
                ridx = (attempt - (1 if _local_degraded else 2)) % len(remote_candidates)
                used_endpoint = remote_candidates[ridx]
            else:
                used_endpoint = local_endpoint
        req_params = dict(params)
        if used_endpoint == local_endpoint or optional_engines or openserp_google_url:
            req_params["engines"] = primary_engines if attempt == 0 else fallback_engines
        # 원격 인스턴스에서는 site: 접두어를 제거한 단순 쿼리 사용
        # (공개 인스턴스는 site: 연산자 지원이 불안정할 수 있음)
        if used_endpoint != local_endpoint and "site:" in req_params.get("q", ""):
            _orig_q = req_params["q"]
            _clean_q = re.sub(r"site:\S+\s*(?:OR\s+site:\S+\s*)*", "", _orig_q).strip()
            if _clean_q:
                req_params["q"] = _clean_q
        # 솔버 게이트: 차단 중(쿨다운·서킷 오픈)인 엔진을 이번 전송에서 뺀다(기본 off — 불변).
        solver_dropped: List[Dict[str, Any]] = []
        if _SOLVER_GATE.enabled:
            kept_csv, solver_dropped = _SOLVER_GATE.gated_engines(req_params.get("engines", ""))
            if solver_dropped and kept_csv:
                req_params["engines"] = kept_csv
        try:
            response_data = _dispatch_searxng_page(
                used_endpoint, req_params, headers, timeout_sec, optional_engines, attempts, dispatches,
                solver_dropped=solver_dropped,
            )
            if response_data is None:
                data = {"errors": ["no_eligible_searxng_engines"]}
                break
            data = response_data
            # 솔버 게이트: 응답에서 엔진 신호를 관측한다(정지 오류→차단, 결과 있음→리셋).
            if _SOLVER_GATE.enabled:
                solver_gate.observe_searxng_response(_SOLVER_GATE, data, dispatches[-1])
        except httpx.HTTPError as exc:
            # 원인을 파악할 수 있게 stderr에 세부 내용을 남긴다.
            try:
                print(
                    f"[mcp-bridge] searchxng request failed: endpoint={used_endpoint} err={exc!r}",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception:
                pass
            retry_errors.append(str(exc))
            status_code = None
            if isinstance(exc, httpx.HTTPStatusError):
                status_code = int(exc.response.status_code)
            # 솔버 게이트: 엔드포인트 길의 상태 신호(403·429)를 기록한다(기본 off — 불변).
            if _SOLVER_GATE.enabled:
                _SOLVER_GATE.observe_http_status(used_endpoint, status_code)
            # 일부 퍼블릭 인스턴스는 /search JSON API를 비활성화(404)한다.
            # 이런 경우 현재 인스턴스를 건너뛰고 다음 시도로 넘어간다.
            if status_code == 404 and attempt < max_retries:
                _mark_endpoint_backoff(used_endpoint, status_code=status_code)
                retry_errors.append("http:404(search_api_unsupported)")
                sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                time.sleep(sleep_sec)
                continue
            if status_code in _RETRYABLE_SEARCH_STATUS:
                possible_throttle = True
                _mark_endpoint_backoff(used_endpoint, status_code=status_code)
                if attempt < max_retries:
                    sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                    time.sleep(sleep_sec)
                    continue
            if attempt < max_retries and isinstance(exc, (httpx.ConnectError, httpx.TimeoutException)):
                _mark_endpoint_backoff(used_endpoint, status_code=status_code, exc=exc)
                sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                time.sleep(sleep_sec)
                continue
            if soft_fail:
                data = {
                    "results": [],
                    "errors": retry_errors[-5:],
                    "unresponsive_engines": [],
                }
                break
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        # 1페이지가 비한국어/브릿지 필터로 비거나, accepted 결과가 부족해도
        # 짧은 추가 페이지를 훑어 관련 결과를 보충한다. 과도한 page/retry는
        # direct/headless fallback 진입을 늦춰 큰 런의 flush를 막을 수 있다.
        raw_items = list(data.get("results", []) or [])
        if _query_has_hangul:
            filtered_items, _removed_items, _removed_counts = _filter_korean_noise(
                request.query,
                raw_items,
                request.purpose,
            )
            filtered_out_items = list(_removed_items)
            filter_reason_counts = dict(_removed_counts)
        else:
            filtered_items = list(raw_items)
        pages_fetched = 1
        all_filtered_first_page = bool(raw_items) and not filtered_items

        if max_pages > 1 and (len(filtered_items) < num_results or all_filtered_first_page):
            for page_no in range(2, max_pages + 1):
                page_params = dict(req_params)
                page_params["pageno"] = str(page_no)
                try:
                    page_data = _dispatch_searxng_page(
                        used_endpoint, page_params, headers, timeout_sec, optional_engines, attempts, dispatches,
                        solver_dropped=solver_dropped,
                    )
                except httpx.HTTPError as exc:
                    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    if status in _RETRYABLE_SEARCH_STATUS:
                        possible_throttle = True
                        _mark_endpoint_backoff(used_endpoint, status_code=status)
                    reason = f"http:{status}" if status is not None else type(exc).__name__
                    data["errors"] = [*(data.get("errors") or []), f"page{page_no}:{reason}"]
                    if all_filtered_first_page and page_no < max_pages and status not in {403, 429}:
                        continue
                    break
                if page_data is None:
                    break
                for key in ("unresponsive_engines", "optional_unresponsive_engines", "errors"):
                    if page_data.get(key):
                        merged = list(data.get(key) or [])
                        merged.extend(entry for entry in page_data[key] if entry not in merged)
                        data[key] = merged

                page_raw_items = list(page_data.get("results", []) or [])
                if not page_raw_items:
                    if all_filtered_first_page and page_no < max_pages:
                        continue
                    break
                if _query_has_hangul:
                    page_filtered_items, _page_removed, _page_removed_counts = _filter_korean_noise(
                        request.query,
                        page_raw_items,
                        request.purpose,
                    )
                    filtered_out_items.extend(_page_removed)
                    _merge_count_map(filter_reason_counts, _page_removed_counts)
                else:
                    page_filtered_items = list(page_raw_items)
                raw_items.extend(page_raw_items)
                filtered_items.extend(page_filtered_items)
                pages_fetched = page_no
                if len(filtered_items) >= num_results:
                    break

        raw_items = _dedupe_search_items(raw_items)
        filtered_items = _dedupe_search_items(filtered_items)
        data = dict(data or {})
        data["results"] = filtered_items

        unresponsive_engines = data.get("unresponsive_engines") or []
        engine_errors = data.get("errors") or []
        degraded = bool(unresponsive_engines) or bool(engine_errors)
        empty_result = len(filtered_items) == 0

        # 로컬 인스턴스에서 저하/빈결과 감지 시 → 다음 시도부터 원격으로 전환
        if used_endpoint == local_endpoint and (degraded or (empty_result and possible_throttle)):
            _local_degraded = True
        if _SOLVER_GATE.enabled and empty_result and possible_throttle:
            # 200+빈결과+스로틀 의심 — 소프트 신호(짧은 쿨다운, 서킷은 열지 않는다).
            _SOLVER_GATE.observe_soft_throttle(used_endpoint)

        # 한국어 질의에서 naver 단독 무결과일 때는 1회 fallback 엔진으로 재시도한다.
        if (
            empty_result
            and _query_has_hangul
            and attempt == 0
            and fallback_engines
            and fallback_engines != primary_engines
            and max_retries > 0
        ):
            sleep_sec = max(0.05, backoff_ms / 1000.0)
            time.sleep(sleep_sec)
            continue
        if empty_result and retry_on_empty and attempt < max_retries:
            # 200 + 빈 결과가 연속될 때, 엔진 지연/차단 가능성을 고려해 짧게 재시도
            if degraded:
                possible_throttle = True
            if degraded or possible_throttle:
                sleep_sec = (backoff_ms / 1000.0) * (attempt + 1)
                time.sleep(sleep_sec)
                continue
        break

    _unresponsive = data.get("unresponsive_engines") or []
    _engine_errors = data.get("errors") or []
    degraded = bool(_unresponsive) or bool(_engine_errors)
    optional_unresponsive = list(data.get("optional_unresponsive_engines") or [])
    searxng_skipped = dispatches[-1]["status"] == "skipped" and pages_fetched == 0
    if openserp_google_url:
        configured_timeout = _optional_env_float("MCP_OPENSERP_GOOGLE_TIMEOUT_SEC", 5, 0.1, 30)
        openserp_timeout = min(configured_timeout, timeout_sec - (time.monotonic() - started))
        openserp_items = _dispatch_openserp_google(
            openserp_google_url, request.query, num_results, openserp_timeout, dispatches,
        )
        optional_unresponsive.extend(dispatches[-1].get("optional_unresponsive_engines", []))
        if openserp_items:
            openserp_filtered = openserp_items
            if _query_has_hangul:
                openserp_filtered, removed, reasons = _filter_korean_noise(
                    request.query, openserp_items, request.purpose,
                )
                filtered_out_items.extend(removed)
                _merge_count_map(filter_reason_counts, reasons)
            raw_items = _dedupe_search_items(raw_items + openserp_items)
            filtered_items = _dedupe_search_items([
                item for pair in zip_longest(filtered_items, openserp_filtered)
                for item in pair if item is not None
            ])
    headless_used = False
    headless_reason = ""
    headless_count = 0
    headless_blocked = False
    headless_error = ""
    direct_search_used = False
    direct_search_reason = ""
    direct_search_count = 0
    direct_search_held_candidates: List[Dict[str, Any]] = []
    direct_search_providers: List[str] = []
    direct_search_attempted_providers: List[str] = []
    direct_search_errors: List[str] = []

    fallback_reason = "" if openserp_google_url or searxng_skipped else _headless_fallback_reason(
        request=request,
        filtered_items=filtered_items,
        raw_items=raw_items,
        filtered_out_items=filtered_out_items,
        filter_reason_counts=filter_reason_counts,
        degraded=degraded,
        possible_throttle=possible_throttle,
        num_results=num_results,
    )
    if fallback_reason:
        headless_reason = fallback_reason
        headless_payload = _call_headless_search(request.query, num_results, request.purpose)
        headless_blocked = bool(headless_payload.get("blocked"))
        headless_error = str(headless_payload.get("error") or "")
        if headless_blocked and _SOLVER_GATE.enabled:
            # 브라우저 길의 차단 보고를 게이트에 합류시킨다 — 같은 차단을 searxng·browser
            # 경로에서 각각 관측해도 정규화 축(normalized_block/block_path)으로 환원된다.
            provider = str(headless_payload.get("provider") or "").strip().lower()
            engine = "naver" if provider == "naver" else "google"
            _SOLVER_GATE.observe_unresponsive(
                engine, detail="headless blocked (provider=%s)" % (provider or "unknown"), source="browser",
            )
        headless_items = _normalize_headless_items(headless_payload, request.query, request.purpose)
        headless_count = len(headless_items)
        headless_used = True
        if headless_items:
            filtered_items = _dedupe_by_url(list(filtered_items or []) + headless_items)
            raw_items = _dedupe_by_url(list(raw_items or []) + headless_items)
        try:
            print(
                "[mcp-bridge] headless_google fallback: "
                f"reason={fallback_reason}, accepted={headless_count}, "
                f"blocked={headless_blocked}, error={headless_error[:120]}",
                file=sys.stderr,
                flush=True,
            )
        except Exception:
            pass

    direct_search_pre_raw_total = len(raw_items)
    direct_search_pre_accepted_total = len(filtered_items)
    direct_search_source_receipt_sha256 = ""
    if _env_bool("MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY", False):
        if _purpose_key(request.purpose) == "official_title_verify":
            direct_search_source_receipt_sha256 = _run_direct_source_binding_digest(request)
        direct_reason = _run_exact_title_direct_fallback_reason(
            request,
            filtered_items=filtered_items,
            raw_items=raw_items,
            filtered_out_items=filtered_out_items,
        )
    else:
        direct_reason = _direct_search_fallback_reason(
            filtered_items=filtered_items,
            raw_items=raw_items,
            filtered_out_items=filtered_out_items,
            filter_reason_counts=filter_reason_counts,
            degraded=degraded,
            possible_throttle=possible_throttle,
            num_results=num_results,
        )
    if direct_reason and not searxng_skipped:
        direct_search_reason = direct_reason
        direct_payload = _call_direct_search_fallback(request.query, num_results, request.purpose)
        direct_items = []
        for item in (direct_payload.get("results") or []):
            if not isinstance(item, dict):
                continue
            if _is_naver_original_product_id_url(str(item.get("url") or "")):
                direct_search_held_candidates.append({
                    "title": item.get("title"),
                    "url": item.get("url"),
                    "source_url_original": item.get("source_url_original") or item.get("url"),
                    "engine": item.get("engine"),
                    "official_detail_verified": False,
                    "official_detail_verification_state": "hold_pending_normal_fetch_redirect",
                })
            else:
                direct_items.append(item)
        direct_search_count = len(direct_items)
        direct_search_providers = list(direct_payload.get("providers") or [])
        direct_search_attempted_providers = list(direct_payload.get("attempted_providers") or [])
        direct_search_errors = list(direct_payload.get("errors") or [])
        direct_search_used = True
        if direct_items:
            filtered_items = _dedupe_by_url(list(filtered_items or []) + direct_items)
            raw_items = _dedupe_by_url(list(raw_items or []) + direct_items)
        try:
            print(
                "[mcp-bridge] direct_search fallback: "
                f"reason={direct_reason}, accepted={direct_search_count}, "
                f"providers={direct_search_providers}, errors={direct_search_errors[:2]}",
                file=sys.stderr,
                flush=True,
            )
        except Exception:
            pass

    # 솔버 체인: 페이지 표면이 주입된 경우에만 차단 경로를 해결 시도한다(기본 없음 —
    # 구조 단계만 동작). 통과면 게이트 카운터를 리셋하고, 실패·대기는 에스컬레이션으로 남긴다.
    if _SOLVER_GATE.enabled and SOLVER_PAGE_FACTORY is not None:
        deadline = started + timeout_sec  # 호스트 예산 계약: 요청 데드라인을 체인에 주입
        for route, _category in _SOLVER_GATE.blocked_routes():
            outcome = solver_gate.run_solver_for_route(
                _SOLVER_GATE, route, deadline=deadline,
                page_factory=SOLVER_PAGE_FACTORY,
            )
            if outcome is not None:
                try:
                    print(
                        "[mcp-bridge] solver: route=%s cleared=%s category=%s"
                        % (route, outcome.get("cleared"), outcome.get("category")),
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception:
                    pass

    results: List[Dict[str, Any]] = []
    # 요청한 개수만큼만 반환 (SearXNG가 더 많이 반환할 수 있음)
    for item in filtered_items[:num_results]:
        result_item = {
            "title": item.get("title"),
            "url": item.get("url"),
            "content": item.get("content"),
            "engine": item.get("engine"),
        }
        if str(item.get("engine") or "").startswith("direct_"):
            result_item.update({
                "source_url_original": item.get("source_url_original") or item.get("url"),
                "official_detail_verified": False,
                "official_detail_verification_state": "hold_pending_normal_fetch_redirect",
            })
        results.append(result_item)
    fallback_recovered = bool((headless_used and headless_count > 0) or (direct_search_used and direct_search_count > 0))
    degraded_recovered = bool((degraded or possible_throttle) and fallback_recovered and results)
    optional_used = {name for dispatch in dispatches for name in dispatch.get("optional_used", [])}
    optional_skipped = [
        {**entry, "attempt": dispatch["attempt"], "page": dispatch["page"]}
        for dispatch in dispatches for entry in dispatch.get("optional_skipped", [])
    ]
    final_first_page = next(
        dispatch for dispatch in reversed(dispatches)
        if dispatch["provider"] == "searxng" and dispatch["page"] == 1
    )
    if _SOLVER_GATE.enabled:
        _SOLVER_GATE.flush_if_due()
    return {
        "query": request.query,
        "results": results,
        "total": len(filtered_items),
        "raw_total": len(raw_items),
        "raw_preview": _build_search_preview_items(raw_items, limit=5),
        "filtered_preview": _build_search_preview_items(filtered_out_items, limit=5),
        "lang_filtered": max(0, len(raw_items) - len(filtered_items)),
        "lang_filter_reasons": filter_reason_counts,
        "attempts": attempts,
        "retry_count": max(0, attempts - 1),
        "pages_fetched": pages_fetched,
        "possible_throttle": possible_throttle,
        "degraded": degraded,
        "partial": degraded and bool(results),
        "engines": ",".join(final_first_page["sent_engines"] or []),
        "requested_language": default_language,
        "request_accept_language": headers.get("Accept-Language", ""),
        "provider_url": used_endpoint,
        "provider_candidates": endpoint_candidates,
        "unresponsive_engines": _unresponsive if isinstance(_unresponsive, list) else [],
        "optional_unresponsive_engines": optional_unresponsive,
        "optional_engines_used": sorted(optional_used),
        "optional_engines_skipped": optional_skipped,
        "search_dispatches": dispatches,
        "engine_errors": _engine_errors if isinstance(_engine_errors, list) else retry_errors[-5:],
        "headless_used": headless_used,
        "headless_reason": headless_reason,
        "headless_count": headless_count,
        "headless_blocked": headless_blocked,
        "headless_error": headless_error,
        "fallback_recovered": fallback_recovered,
        "degraded_recovered": degraded_recovered,
        "direct_search_used": direct_search_used,
        "direct_search_binding_verified": bool(direct_search_source_receipt_sha256),
        "direct_search_source_receipt_sha256": direct_search_source_receipt_sha256,
        "direct_search_degraded_provider": direct_search_used,
        "direct_search_pre_raw_total": direct_search_pre_raw_total,
        "direct_search_pre_accepted_total": direct_search_pre_accepted_total,
        "direct_search_reason": direct_search_reason,
        "direct_search_count": direct_search_count,
        "direct_search_held_count": len(direct_search_held_candidates),
        "direct_search_held_candidates": direct_search_held_candidates[:num_results],
        "direct_search_providers": direct_search_providers,
        "direct_search_attempted_providers": direct_search_attempted_providers,
        "direct_search_errors": direct_search_errors,
    }


@app.get("/health")
@app.get("/healthz")
def health_check() -> Dict[str, Any]:
    """프로세스 상태를 반환한다. 검색 수집기 연결은 /readyz에서 확인한다."""
    return {
        "status": "ok",
        "bridge": True,
        "searchxng_url": SEARCHXNG_URL,
        "headless_search_enabled": HEADLESS_SEARCH_ENABLED,
    }


@app.on_event("shutdown")
def _shutdown_solver_gate() -> None:
    """종료 시 게이트 상태 최종 저장(키트 flush 규율 — 종료 훅에 연결)."""
    try:
        _SOLVER_GATE.final_flush()
    except Exception:
        pass


def main() -> None:
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("MCP_PORT", "3333")))


if __name__ == "__main__":
    main()
