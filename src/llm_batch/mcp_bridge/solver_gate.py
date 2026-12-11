"""솔버 스택 접목 계층 — 브리지 재시도·차단 취급에 감지·게이트·영속화·장부를 붙인다.

출처: vulnforge solver-kit(services/search_browser 솔버 스택 + services/search_bridge/gate_store)의
이식물(src/llm_batch/solverkit). 이 모듈은 키트 위에서 브리지 호스트 계약을 조립한다:

  엔진별 차단 신호  — 키트 detect 규칙의 엔진 일반화. 구글 /sorry/ 규칙은 프리셋으로 보존하고
                      bing·네이버 신호는 저장소 관례(브라우저 서비스 GOOGLE_BLOCK_MARKERS 계열)에
                      맞게 보수적 기본값을 두며 MCP_SOLVER_BLOCK_SIGNALS(JSON)로 엔진별 확장한다.
  길(route) 게이트  — 엔진·엔드포인트별 solverkit.persist.LiveRouteState 모양 상태(strikes·
                      blocked·circuit). 차단 신호가 누적되면 쿨다운(지수 백오프·상한 클램프)과
                      서킷을 열고, 성공 신호는 카운터를 리셋한다.
  게이트 영속화     — solverkit.persist.GateStore(SQLite WAL)로 재시작 후 연속성 보존. 시계
                      변환(mono<->wall)·만료 버림·쓰기 실패 강등(메모리 전용)은 키트 규약 그대로.
                      경로는 MCP_SOLVER_GATE_STATE(기본 빈 값 = 메모리 전용).
  정규화 매핑       — solverkit.normalize 표의 사본을 저장소 엔진(bing·naver) 축으로 확장한다.
                      같은 차단이 SearXNG 경유(searxng)·브라우저(browser) 길에서 각각 관측돼도
                      공통 축(normalized_block/block_path)으로 환원된다.
  장부              — solverkit.ledger.JsonlLedger(랩 규약 attempts.jsonl)에 차단·게이트 판정
                      기록. 경로는 MCP_SOLVER_LEDGER_DIR(기본 빈 값 = 기록 없음).
  VLM·예산 계약     — 분류 프로바이더는 SOLVERKIT_* 설정(레거시 폴백) 주입(키트 규약 그대로).
                      예산 계약은 브리지가 요청 데드라인에서 만들어 체인에 주입한다. 헬스체크
                      게이트는 VLM 확인 실패를 예산 미소진 PENDING 에스컬레이션으로 돌려준다.

기본 off — SOLVERKIT_SOLVER_ENABLED(레거시 BROWSER_SOLVER_ENABLED 폴백)가 켜진 경우에만 요청
경로에서 동작한다. 꺼져 있으면 조회·기록이 전부 no-op이라 기존 재시도·백오프·보조 엔진 예산
코드가 그대로다(불변 — 시험 tests/test_solver_gate.py, tests/test_bridge_solver_graft.py).

준비 상태 정합(커밋 142b76e 계열): 솔버 건강 신호는 별도 필드로만 노출하고 전체 ok/degraded
판정을 뒤집지 않는다 — 선택 엔진 오류 처리 원칙(optional_unresponsive_engines)과 같다.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from llm_batch.solverkit.chain import SolverSettings
from llm_batch.solverkit.classify import ProviderConfig
from llm_batch.solverkit.detect import (
    BLOCK_TEXT_PATTERN,
    CONSENT_HOST,
    CONSENT_TEXT_MARK,
    DEFAULT_CAPTCHA_SELECTOR,
)
from llm_batch.solverkit.host import BudgetFromDeadline
from llm_batch.solverkit.ledger import JsonlLedger, attempt_record
from llm_batch.solverkit.normalize import NORMALIZED_BLOCKS
from llm_batch.solverkit.normalize import block_path as _kit_block_path
from llm_batch.solverkit.normalize import normalize_block as _kit_normalize_block
from llm_batch.solverkit.persist import CircuitLive, GateStore, LiveRouteState, restore_routes, serialize_routes
from llm_batch.solverkit.policy import health_gate as _kit_health_gate

LOG = logging.getLogger("mcp_bridge.solver_gate")

VISIBLE_TEXT_LIMIT = 4000


# ── 엔진별 차단 신호 프리셋 ──
# 출처: 브라우저 서비스 GOOGLE_BLOCK_MARKERS + 키트 detect 규칙(구글 /sorry/·consent wall·
# 문구 패턴). 문구 마커는 소문자 비교. unresponsive_reasons가 비어 있으면 정지 오류 세부
# 어디든 차단 신호로 본다(기본) — 키워드를 지정하면 그 일 때만 승격한다(좁히기).


@dataclass(frozen=True)
class EngineBlockSignals:
    """엔진 하나의 차단 신호 표. 기본 프리셋 + 환경 확장(MCP_SOLVER_BLOCK_SIGNALS)으로 구성된다."""

    engine: str
    url_hosts: Tuple[str, ...] = ()
    url_path_prefixes: Tuple[str, ...] = ()
    text_markers: Tuple[str, ...] = ()
    unresponsive_reasons: Tuple[str, ...] = ()


DEFAULT_ENGINE_SIGNALS: Dict[str, EngineBlockSignals] = {
    "google": EngineBlockSignals(
        engine="google",
        url_hosts=("sorry.google.com",),
        url_path_prefixes=("/sorry",),
        text_markers=("detected unusual traffic", "unusual traffic from your computer network"),
    ),
    "bing": EngineBlockSignals(
        engine="bing",
        text_markers=("captcha", "are you a human", "automated queries"),
    ),
    "naver": EngineBlockSignals(
        engine="naver",
        text_markers=("captcha",),
    ),
}


def load_engine_signals() -> Dict[str, EngineBlockSignals]:
    """기본 프리셋에 MCP_SOLVER_BLOCK_SIGNALS(JSON)를 부분 갱신해 반영한다.

    형식: {"엔진": {"text_markers": [...], "url_hosts": [...],
                    "url_path_prefixes": [...], "unresponsive_reasons": [...]}}
    제공된 키만 해당 프리셋을 교체하고(미지정 키는 기본값 유지), 새 엔진 키는 프리셋으로
    추가한다. 잘못된 JSON은 경고 후 기본 프리셋을 쓴다(설정 오류가 검색을 실패시키지 않는다).
    """
    signals = dict(DEFAULT_ENGINE_SIGNALS)
    raw = os.getenv("MCP_SOLVER_BLOCK_SIGNALS", "").strip()
    if not raw:
        return signals
    try:
        loaded = json.loads(raw)
    except ValueError:
        LOG.warning("MCP_SOLVER_BLOCK_SIGNALS is not valid JSON — using defaults")
        return signals
    if not isinstance(loaded, dict):
        LOG.warning("MCP_SOLVER_BLOCK_SIGNALS is not a JSON object — using defaults")
        return signals
    for engine, spec in loaded.items():
        name = str(engine).strip().lower()
        if not name or not isinstance(spec, dict):
            continue
        current = signals.get(name) or EngineBlockSignals(engine=name)
        fields: Dict[str, Tuple[str, ...]] = {}
        for attr in ("url_hosts", "url_path_prefixes", "text_markers", "unresponsive_reasons"):
            value = spec.get(attr)
            if isinstance(value, list):
                fields[attr] = tuple(str(item).strip().lower() for item in value if str(item).strip())
        signals[name] = replace(current, **fields)
    return signals


def detect_engine_block(
    engine: str,
    *,
    http_status: Optional[int] = None,
    unresponsive_detail: str = "",
    text: Optional[str] = None,
    url: Optional[str] = None,
    captcha_widget: bool = False,
    signals: Optional[Dict[str, EngineBlockSignals]] = None,
) -> Optional[str]:
    """엔진 하나의 차단 신호를 판정한다(화면·HTTP·정지 오류 세부 모두 입력 가능). 없으면 None.

    키트 detect.block_reason의 화면 신호 규칙(URL·위젯·문구)을 저장소 엔진 축으로 일반화한
    것이다. 구글 /sorry/ 규칙은 프리셋으로 보존된다. 반환값은 인시던트 block_type 어휘를
    따른다(정규화 매핑이 소비한다):
        consent_wall | captcha_sorry | captcha_widget | captcha_text
        http_403_access_denied | http_429_rate_limit | engine_unresponsive
    """
    table = signals if signals is not None else DEFAULT_ENGINE_SIGNALS
    spec = table.get((engine or "").strip().lower())
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    text_low = (text or "")[:VISIBLE_TEXT_LIMIT].lower()

    # 1) 공통 화면 신호(키트 detect와 같은 우선순위) — consent wall
    if host == CONSENT_HOST or CONSENT_TEXT_MARK in text_low:
        return "consent_wall"
    # 2) 엔진별 URL 신호(구글 /sorry/ 프리셋 포함)
    if spec is not None:
        if host and host in spec.url_hosts:
            return "captcha_sorry" if (engine or "").lower() == "google" else "captcha_text"
        if path and any(path.startswith(prefix) for prefix in spec.url_path_prefixes):
            return "captcha_sorry" if (engine or "").lower() == "google" else "captcha_text"
    # 3) 위젯(페이지 표면 기반 probing에서만 참이 된다)
    if captcha_widget:
        return "captcha_widget"
    # 4) 공통 문구 패턴(키트 BLOCK_TEXT_PATTERN)
    if text and BLOCK_TEXT_PATTERN.search(text[:VISIBLE_TEXT_LIMIT]):
        return "captcha_text"
    # 5) 엔진별 문구 마커
    if spec is not None and text:
        for marker in spec.text_markers:
            if marker and marker in text_low:
                return "captcha_text"
    # 6) HTTP 상태 신호
    if http_status == 429:
        return "http_429_rate_limit"
    if http_status == 403:
        return "http_403_access_denied"
    # 7) 정지 오류 세부 — 기본은 차단 신호로 본다. 엔진별 키워드 설정이 있으면 그 일 때만.
    detail_low = (unresponsive_detail or "").lower()
    if detail_low:
        if spec is not None and spec.unresponsive_reasons and not any(
            word in detail_low for word in spec.unresponsive_reasons
        ):
            return None
        return "engine_unresponsive"
    return None


# ── 정규화 매핑 확장(키트 표의 사본 — 저장소 엔진 축) ──
# 키트 규칙: 구글은 원표 그대로(위임), 그 외 엔진은 같은 block_type 계열을 <엔인>_<계열>로
# 환원한다. 표에 없는 엔진·유형은 "other"(키트 규약 — 인프라 오류 등은 그대로 둔다).


EXTENDED_NORMALIZED_BLOCKS = NORMALIZED_BLOCKS | frozenset(
    {
        "bing_captcha", "bing_rate_limit", "bing_access_denied",
        "naver_captcha", "naver_rate_limit", "naver_access_denied",
    }
)


def normalize_block_ext(engine: str, block_type: str, http_status: Optional[int] = None) -> str:
    """block_type(+http_status)를 normalized_block으로 환원한다(엔진 인시던트 축 확장).

    구글은 키트 매핑을 그대로 위임하고(기본 매핑 불변), bing·naver 등 저장소 엔진은 같은
    계열 접두(captcha_*, http_429_rate_limit, http_403_access_denied)를 <엔인>_<계열>로
    환원한다. 미확인 엔진·유형은 "other".
    """
    name = (engine or "").strip().lower()
    if name == "google":
        return _kit_normalize_block(name, block_type, http_status)
    kind = block_type or ""
    if kind.startswith("captcha_"):
        candidate = "%s_captcha" % name
    elif kind == "http_429_rate_limit" or http_status == 429:
        candidate = "%s_rate_limit" % name
    elif kind == "http_403_access_denied" or http_status == 403:
        candidate = "%s_access_denied" % name
    else:
        return "other"
    return candidate if candidate in EXTENDED_NORMALIZED_BLOCKS else "other"


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except Exception:
        value = default
    return max(low, min(high, value))


class SolverGate:
    """재시도·차단 취급 계층의 길 게이트 — 기본 off면 조회·기록이 전부 no-op이다.

    길(route) 키는 엔진 이름("bing", "naver", "google") 또는 엔드포인트 URL이다. 런타임
    상태는 monotonic, 저장은 벽시계로 환산한다(키트 시계 계약 — 재시작 후 잔여 복원).
    브리지 синc 서버는 요청을 스레드풀로 보내므로 모든 상태 접근은 락 안에서 한다.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        strike_threshold: int = 2,
        cooldown_sec: float = 900.0,
        cooldown_max_sec: float = 7200.0,
        circuit_failures: int = 3,
        store: Optional[GateStore] = None,
        ledger: Optional[JsonlLedger] = None,
        settings: Optional[SolverSettings] = None,
        signals: Optional[Dict[str, EngineBlockSignals]] = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        log: Optional[logging.Logger] = None,
    ) -> None:
        self._enabled = bool(enabled)
        self._strike_threshold = max(1, int(strike_threshold))
        self._cooldown_sec = max(0.0, float(cooldown_sec))
        self._cooldown_max_sec = max(self._cooldown_sec, float(cooldown_max_sec))
        self._circuit_failures = max(1, int(circuit_failures))
        self._store = store
        self._ledger = ledger
        self._settings = settings
        self._signals = dict(signals) if signals is not None else load_engine_signals()
        self._clock = clock
        self._wall = wall
        self._log = log or LOG
        self._routes: Dict[str, LiveRouteState] = {}
        self._episode_started: Dict[str, float] = {}
        self._last_vlm_health: Optional[Tuple[bool, str]] = None
        self._lock = threading.RLock()
        if store is not None:
            store.attach_export(self.export)

    # — 구성 —
    @classmethod
    def from_env(cls) -> "SolverGate":
        """환경에서 게이트를 조립한다. 마스터 스위치는 키트 규약(SOLVERKIT_SOLVER_ENABLED).

        브리지 운영 항목(MCP_SOLVER_*)은 저장소 관례대로 직접 읽는다:
            MCP_SOLVER_GATE_STATE      게이트 상태 SQLite 경로(기본 빈 값 = 메모리 전용)
            MCP_SOLVER_LEDGER_DIR      장부 디렉터리(기본 빈 값 = 기록 없음)
            MCP_SOLVER_BLOCK_SIGNALS   엔진별 차단 신호 확장(JSON)
            MCP_SOLVER_STRIKE_THRESHOLD / MCP_SOLVER_COOLDOWN_SEC /
            MCP_SOLVER_COOLDOWN_MAX_SEC / MCP_SOLVER_CIRCUIT_FAILS   게이트 정책
        켜져 있고 경로가 있으면 기동 시 저장된 상태를 복원한다(재시작 연속성 — 카운터·잔여).
        """
        settings = SolverSettings.from_env()
        store: Optional[GateStore] = None
        state_path = os.getenv("MCP_SOLVER_GATE_STATE", "").strip()
        if state_path:
            store = GateStore(
                state_path,
                flush_seconds=_env_float("MCP_SOLVER_GATE_FLUSH_SEC", 5.0, 0.05, 3600.0),
            )
        ledger = None
        ledger_dir = os.getenv("MCP_SOLVER_LEDGER_DIR", "").strip()
        if ledger_dir:
            ledger = JsonlLedger(ledger_dir)
        gate = cls(
            enabled=settings.enabled,
            strike_threshold=int(_env_float("MCP_SOLVER_STRIKE_THRESHOLD", 2, 1, 100)),
            cooldown_sec=_env_float("MCP_SOLVER_COOLDOWN_SEC", 900.0, 0.0, 86400.0),
            cooldown_max_sec=_env_float("MCP_SOLVER_COOLDOWN_MAX_SEC", 7200.0, 0.0, 604800.0),
            circuit_failures=int(_env_float("MCP_SOLVER_CIRCUIT_FAILS", 3, 1, 1000)),
            store=store,
            ledger=ledger,
            settings=settings,
        )
        if gate._enabled and store is not None:
            gate.restore()
        return gate

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def settings(self) -> Optional[SolverSettings]:
        return self._settings

    @property
    def ledger(self) -> Optional[JsonlLedger]:
        return self._ledger

    # — 조회(엔진 선택 필터) —
    def gated_engines(self, csv_engines: str) -> Tuple[str, List[Dict[str, Any]]]:
        """차단 중(쿨다운·서킷 오픈)인 엔진을 엔진 목록에서 빼낸다.

        반환 (보낼 엔진 CSV, 뺀 목록 [{engine, reason, retry_after_sec}]). 다 빼야 할 때는
        검색을 막지 위해 원래 목록을 그대로 보낸다(우회 로그는 남긴다 — 가용성 우선).
        서킷이 열린 뒤 만료된 길은 프로브 1회를 허용한다(반쪽 열림 — 성공하면 닫힌다).
        """
        if not self._enabled or not csv_engines:
            return csv_engines, []
        now = self._clock()
        kept: List[str] = []
        dropped: List[Dict[str, Any]] = []
        with self._lock:
            for name in [part.strip() for part in csv_engines.split(",") if part.strip()]:
                gate_info = self._route_gate_info(name, now)
                if gate_info is None:
                    kept.append(name)
                else:
                    dropped.append(
                        {"engine": name, "reason": gate_info[0], "retry_after_sec": gate_info[1]}
                    )
        if dropped and not kept:
            self._log.info("solver gate: all engines gated (%s) — proceeding unfiltered", csv_engines)
            return csv_engines, []
        return ",".join(kept), dropped

    def _route_gate_info(self, route: str, now: float) -> Optional[Tuple[str, float]]:
        """길 하나가 지금 차단이면 (사유, 남은 초). 통과면 None. 락-held 호출 전제."""
        state = self._routes.get(route)
        if state is None:
            return None
        blocked = state.blocked
        if blocked and float(blocked[0]) > now:
            return str(blocked[1] or "blocked"), round(float(blocked[0]) - now, 1)
        soft = state.soft_blocked
        if soft and float(soft[0]) > now:
            return str(soft[1] or "soft_throttle"), round(float(soft[0]) - now, 1)
        circuit = state.circuit
        if circuit is not None and circuit.state == "open" and float(circuit.until or 0.0) > now:
            return "circuit_open", round(float(circuit.until) - now, 1)
        return None


    def gated_endpoints(self, urls: List[str]) -> Tuple[List[str], List[Dict[str, Any]]]:
        """차단 중(쿨다운·서킷 오픈·소프트 스로틀)인 엔드포인트를 후보에서 뺀다.

        엔진 필터(gated_engines)와 같은 규약이다 — 다 막히면 검색을 막지 위해 원래 목록을
        그대로 쓴다(우회 로그는 남긴다). 엔드포인트 길의 신호는 403·429와 소프트 스로틀
        의심이 기록하며, 기존 인메모리 엔드포인트 백오프(_mark_endpoint_backoff)와 함께
        작동한다 — 게이트 쪽은 재시작 후 연속성과 장부 Trail이 추가됐다.
        """
        if not self._enabled or not urls:
            return list(urls), []
        now = self._clock()
        kept: List[str] = []
        dropped: List[Dict[str, Any]] = []
        with self._lock:
            for url in urls:
                gate_info = self._route_gate_info(url, now)
                if gate_info is None:
                    kept.append(url)
                else:
                    dropped.append({"endpoint": url, "reason": gate_info[0], "retry_after_sec": gate_info[1]})
        if dropped and not kept:
            self._log.info("solver gate: all endpoints gated (%s) — proceeding unfiltered", urls)
            return list(urls), []
        return kept, dropped


    # — 기록(신호 관측) —
    def observe_unresponsive(self, engine: str, detail: str = "", *, source: str = "searxng") -> None:
        """정지 오류 엔진(또는 브라우저 길 차단 보고)을 차단 신호로 기록한다(엔진 길)."""
        if not self._enabled:
            return
        reason = detect_engine_block(engine, unresponsive_detail=detail, signals=self._signals)
        if reason is None:
            return
        self._record_signal(engine, reason, detail=detail[:160], source=source)

    def observe_http_status(self, route: str, status: Optional[int], *, source: str = "searxng") -> None:
        """엔드포인트 길의 HTTP 상태 신호(403·429만 — 나머지는 기존 백오프가 담당)."""
        if not self._enabled or status not in (403, 429):
            return
        reason = "http_429_rate_limit" if int(status) == 429 else "http_403_access_denied"
        self._record_signal(route, reason, http_status=int(status), source=source)

    def observe_success(self, route: str) -> None:
        """결과가 나온 길의 카운터를 리셋하고 서킷을 닫는다."""
        if not self._enabled:
            return
        with self._lock:
            state = self._routes.get(route)
            if state is None:
                return
            changed = bool(
                state.strikes or state.soft_strikes or state.blocked or state.soft_blocked
                or (state.circuit is not None and state.circuit.state != "closed")
            )
            state.strikes = 0
            state.soft_strikes = 0
            state.blocked = None
            state.soft_blocked = None
            if state.circuit is not None:
                state.circuit.state = "closed"
                state.circuit.failures = 0
                state.circuit.until = 0.0
                state.circuit.probe_until = 0.0
            self._episode_started.pop(route, None)
            if changed:
                self._notify_store("periodic")

    def observe_soft_throttle(self, route: str) -> None:
        """200+빈결과+스로틀 의심 — 소프트 신호(지수 증가·서킷 없이 쿨다운)."""
        if not self._enabled:
            return
        now = self._clock()
        with self._lock:
            state = self._routes.setdefault(route, LiveRouteState())
            state.soft_strikes += 1
            outcome = "soft_strike"
            if state.soft_strikes >= self._strike_threshold:
                state.soft_blocked = (now + self._cooldown_sec, "soft_throttle")
                outcome = "soft_cooling"
            self._record_ledger(
                route, outcome, strikes=state.soft_strikes, reason="soft_throttle",
                detail="", source="searxng", duration_s=None,
            )
            self._notify_store("periodic")

    def record_escalation(self, route: str, category: str, *, detail: str = "", source: str = "searxng") -> None:
        """체인 에스컬레이션 결과(PENDING/FAILED 등)를 길에 반영한다.

        지터 재시도가 예산을 태우느라 쿨다운이 먼저 풀렸을 수 있다 — 실패로 끝났으면 차단
        상태를 다시 건다(에스컬레이션 직후 곧바로 다시 뚫리지 않게).
        """
        if not self._enabled:
            return
        now = self._clock()
        with self._lock:
            state = self._routes.setdefault(route, LiveRouteState())
            wait = min(self._cooldown_max_sec, self._cooldown_sec * (2 ** max(0, state.strikes)))
            state.blocked = (now + wait, category)
            started = self._episode_started.setdefault(route, now)
            self._record_ledger(
                route, "escalated", strikes=state.strikes, reason=category,
                detail=detail, source=source, duration_s=max(0.0, now - started),
            )
            self._notify_store("periodic")

    def _record_signal(
        self, route: str, reason: str, *, detail: str = "",
        http_status: Optional[int] = None, source: str = "searxng",
    ) -> None:
        """강신호 1건을 길에 기록한다 — strikes·쿨다운·서킷을 갱신하고 장부에 남긴다."""
        now = self._clock()
        with self._lock:
            state = self._routes.setdefault(route, LiveRouteState())
            was_open = bool(state.circuit is not None and state.circuit.state == "open")
            state.strikes += 1
            wait = min(self._cooldown_max_sec, self._cooldown_sec * (2 ** (state.strikes - 1)))
            state.blocked = (now + wait, reason)
            outcome = "cooling" if state.strikes >= self._strike_threshold else "strike"
            if state.strikes >= self._circuit_failures:
                circuit = state.circuit or CircuitLive()
                if was_open:
                    # 이미 열려 있는 중 추가 신호 — 폭주 방지를 위해 지수 증가 없이 연장만.
                    circuit.until = max(float(circuit.until or 0.0), now + self._cooldown_sec)
                    circuit.generation += 1
                    outcome = "circuit_reopen"
                else:
                    circuit.state = "open"
                    circuit.failures = state.strikes
                    circuit.until = now + self._cooldown_max_sec
                    outcome = "circuit_open"
                state.circuit = circuit
            started = self._episode_started.setdefault(route, now)
            self._record_ledger(
                route, outcome, strikes=state.strikes, reason=reason, detail=detail,
                http_status=http_status, source=source, duration_s=max(0.0, now - started),
            )
            self._notify_store("impact" if outcome.startswith("circuit") else "periodic")

    def _record_ledger(
        self, route: str, outcome: str, *, strikes: int, reason: str, detail: str,
        source: str, http_status: Optional[int] = None, duration_s: Optional[float] = None,
    ) -> None:
        """장부 한 행(랩 규약 attempts.jsonl + 호스트 확장 필드). 실패는 경고만 남긴다."""
        if self._ledger is None:
            return
        engine = route if route and "://" not in route and not route.startswith("http") else ""
        try:
            record = attempt_record(
                aid=route,
                mode="solver_gate",
                outcome=outcome,
                rounds=int(strikes),
                timeline=[{"round": 0, "type": "gate", "action": reason, "detail": detail[:160]}],
                duration_s=duration_s,
                engine=engine or None,
                block_type=reason,
                http_status=http_status,
                normalized_block=normalize_block_ext(engine, reason, http_status) if engine else "other",
                block_path=_kit_block_path(source),
                source=source,
            )
            self._ledger.append_attempt(record)
        except Exception:  # noqa: BLE001 — 장부 실패가 게이트 판정을 바꾸지 않는다
            self._log.warning("solver gate ledger append failed route=%s", route, exc_info=True)

    def _notify_store(self, kind: str) -> None:
        if self._store is not None:
            self._store.notify_change(kind)

    # — 영속화(키트 규약: 시계 변환·만료 버림·강등) —
    def export(self) -> dict:
        with self._lock:
            return serialize_routes(self._routes, mono_now=self._clock(), wall_now=self._wall())

    def restore(self) -> int:
        """저장된 게이트 상태를 복원한다(재시작 후 카운터·잔여 연속성). 반환 복원 길 수."""
        if self._store is None:
            return 0
        snapshot = self._store.load()
        if not snapshot:
            return 0
        with self._lock:
            count = restore_routes(
                self._routes, snapshot,
                mono_now=self._clock(), wall_now=self._wall(),
                cooldown_max=self._cooldown_max_sec,
            )
        if count:
            self._log.info("solver gate restored %d route(s) from %s", count, self._store.path)
        return count

    def flush_if_due(self) -> bool:
        if self._store is None:
            return False
        return self._store.flush_if_due()

    def final_flush(self) -> bool:
        if self._store is None:
            return False
        return self._store.final_flush()


    # — 상태 노출(준비 상태 정합 — 전체 ok/degraded 판정은 건드리지 않는다) —
    def status(self) -> dict:
        now = self._clock()
        with self._lock:
            routes: Dict[str, Any] = {}
            for route, state in sorted(self._routes.items()):
                entry: Dict[str, Any] = {"strikes": int(state.strikes), "soft_strikes": int(state.soft_strikes)}
                blocked = state.blocked
                if blocked and float(blocked[0]) > now:
                    entry["blocked_reason"] = str(blocked[1] or "")
                    entry["blocked_remaining_s"] = round(float(blocked[0]) - now, 1)
                soft = state.soft_blocked
                if soft and float(soft[0]) > now:
                    entry["soft_blocked_remaining_s"] = round(float(soft[0]) - now, 1)
                circuit = state.circuit
                if circuit is not None and (circuit.state != "closed" or circuit.failures):
                    entry["circuit"] = {
                        "state": circuit.state,
                        "failures": int(circuit.failures),
                        "generation": int(circuit.generation),
                        "open_remaining_s": round(max(0.0, float(circuit.until or 0.0) - now), 1),
                    }
                routes[route] = entry
        return {
            "enabled": self._enabled,
            "routes": routes,
            "persist": {
                "path": str(self._store.path) if self._store is not None else None,
                "degraded": bool(self._store.degraded) if self._store is not None else False,
            },
            "ledger": self._ledger is not None,
            "vlm": self._vlm_status(),
        }

    def _vlm_status(self) -> dict:
        provider = self._settings.provider if self._settings is not None else ProviderConfig()
        status: Dict[str, Any] = {"configured": bool(provider.configured)}
        if self._last_vlm_health is not None:
            ok, detail = self._last_vlm_health
            status["last_health"] = {"ok": bool(ok), "detail": detail[:160]}
        return status

    def note_vlm_health(self, ok: bool, detail: str) -> None:
        """헬스Probe 결과를 기록한다(준비 상태 노출용 — 준비 판정에는 반영하지 않는다)."""
        self._last_vlm_health = (bool(ok), str(detail or ""))

    # — 체인 연결(페이지 표면 주입 시) —
    def blocked_routes(self) -> List[Tuple[str, str]]:
        """지금 쿨다운 중인 길 [(길, 사유)]. 체인 연결 호출자가 페이지 확인에 사용한다.

        서킷 오픈 길의 반쪽 열림 프로브는 전송 시각의 엔진 필터(gated_engines)가 담당하고,
        여기서는 하드 쿨다운 중(차단 사유 포함)인 길만 돌려준다.
        """
        now = self._clock()
        with self._lock:
            out: List[Tuple[str, str]] = []
            for route, state in sorted(self._routes.items()):
                blocked = state.blocked
                if blocked and float(blocked[0]) > now:
                    out.append((route, str(blocked[1] or "")))
            return out

    def budget_contract(self, deadline: Optional[float]) -> BudgetFromDeadline:
        """호스트 예산 계약 — 데드라인(monotonic)에서 잔여를 계산한다.

        체인에는 같은 계약을 deadline 인자로 전달한다(solve_challenge가 내부에서 소진량을
        계산한다). 프로바이더를 직접 부르는 후속 연결자가 쓰는 표면이다.
        """
        return BudgetFromDeadline(deadline)


def _kit_reason_to_block_type(reason: Optional[str]) -> Optional[str]:
    """키트 화면 판정 문구(block_reason/probe_page 반환값)를 인시던트 block_type 어휘로 환원한다.

    키트 detect는 사람 읽기 좋은 문구를 돌려준다("google sorry page", "block text: ..."). 체인
    연결 경계에서 이 모듈의 block_type 어휘(captcha_*/consent_wall)로 맞춘다 — 정규화 매핑과
    에스컬레이션 기록이 같은 축을 쓰게 하기 위해서다. 알려지지 않은 화면 차단은 챌린지 계열로
    본다(보수적 — 체인의 분류 단계가 유형을 가린다). consent wall은 별도 경로(체인 대상 아님).
    """
    if reason is None:
        return None
    if reason == "consent wall":
        return "consent_wall"
    if reason == "google sorry page":
        return "captcha_sorry"
    if reason == "captcha widget":
        return "captcha_widget"
    if reason.startswith("block text:"):
        return "captcha_text"
    return "captcha_text"


def observe_searxng_response(
    gate: SolverGate, data: Dict[str, Any],
    record: Optional[Dict[str, Any]] = None,
) -> None:
    """SearXNG 응답 하나에서 엔진 신호를 관측해 게이트에 기록한다.

    - unresponsive_engines(핵심 엔진만 — 보조 엔진은 선택 예산 체계가 담당) → 엔진 길 차단 신호
    - 결과를 낸 엔진(응답의 엔진 결과 집계 기준) → 성공(카운터 리셋) — 전송 목록과 실제
      결과 엔진이 어긋나도 결과 존재가 기준이다(차단된 엔진이 우회로 나간 경우의 복구).
    - 정지되지 않았지만 0건인 엔진은 신호 없음(빈 결과≠차단 — 재시도·필터 체계가 담당)
    """
    if not gate.enabled or not isinstance(data, dict):
        return
    counts: Dict[str, int] = {}
    if isinstance(record, dict):
        raw_counts = record.get("engine_result_counts")
        if isinstance(raw_counts, dict):
            counts = {str(key): int(value) for key, value in raw_counts.items() if isinstance(value, int)}
    for entry in data.get("unresponsive_engines") or []:
        name = entry[0] if isinstance(entry, (list, tuple)) and entry else entry
        name = str(name).strip()
        if not name:
            continue
        detail = ""
        if isinstance(entry, (list, tuple)) and len(entry) > 1:
            detail = str(entry[1])[:160]
        gate.observe_unresponsive(name, detail=detail, source="searxng")
    for engine, count in counts.items():
        if count > 0:
            gate.observe_success(engine)


def run_solver_for_route(
    gate: SolverGate,
    route: str,
    *,
    deadline: Optional[float],
    page_factory: Optional[Callable[[], Any]],
    captcha_selector: str = DEFAULT_CAPTCHA_SELECTOR,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[dict]:
    """차단된 길 하나에 대해 페이지 확인+솔버 체인을 부른다(페이지 표면이 주입된 경우에만).

    계약: 페이지 표면(SOLVER_PAGE_FACTORY)은 이미 대상 검색/차단 페이지에 있는 페이지를
    돌려줘야 한다(항법은 호스트가 담당). 이 함수는 먼저 화면 신호로 차단을 확인한다 —
    게이트의 HTTP 수준 신호와 달리 페이지가 정상이면 신호는 낡은 것으로 보고 카운터를
    리셋한다. 챌린지 계열 차단이면 체인을 수행하고, 그 외(consent 등)는 차단 상태를 둔다.

    예산 계약: 호출자(브리지)가 요청 데드라인을 만들어 deadline으로 주입한다 — 체인은
    min(기본 예산, 데드라인-현재-여유) 안에서만 돈다(키트 계약). 헬스Probe 결과는 게이트에
    기록되어 준비 상태 응답에 노출된다. 통과면 게이트 카운터를 리셋하고, 실패·대기는
    에스컬레이션으로 남긴다. 체인 실패·예외는 검색을 실패시키지 않고 None을 돌려준다.

    시간 계약: deadline과 clock은 같은 도메인(monotonic)이어야 한다 — 호출자는 요청 시작
    시점의 시계(time.monotonic)로 데드라인을 만들고 clock은 기본값으로 둔다(브리지 연동).

    페이지 표면 호스트는 선택적으로 solver_count_results 콜백을 제공해 재시도 후 행 수를
    확인할 수 있게 한다(삼중 통과 검증의 행 확인 — 없으면 행 0으로 간주된다).
    """
    if not gate.enabled or page_factory is None or gate.settings is None:
        return None
    from llm_batch.solverkit import chain as kit_chain
    from llm_batch.solverkit import detect as kit_detect

    if "://" in route or route.startswith("http"):
        return None  # 엔드포인트 길 — 페이지 확인 대상이 아니다
    engine = route
    try:
        page = page_factory()
    except Exception:  # noqa: BLE001 — 페이지 생성 실패가 검색을 실패시키지 않는다
        LOG.warning("solver page factory failed route=%s", route, exc_info=True)
        return None

    def probe(status: Optional[int]):
        counter = getattr(page, "solver_count_results", None)
        return kit_detect.probe_page(
            page, engine,
            captcha_selector=captcha_selector,
            count_results=counter if callable(counter) else None,
            http_status=status,
        )

    try:
        state = probe(None)
    except Exception:  # noqa: BLE001 — 페이지 확인 실패는 체인 없이 종료
        LOG.warning("solver page probe failed route=%s", route, exc_info=True)
        return None
    if state.blocked_reason is None:
        # 페이지가 정상이면 게이트 신호는 낡은 것 — 카운터를 리셋한다.
        gate.observe_success(route)
        return {"route": route, "cleared": True, "category": None, "stale": True}
    if _kit_reason_to_block_type(state.blocked_reason) == "consent_wall":
        return None  # consent wall — 챌린지 아님(체인 별도 경로), 차단 상태를 유지한 채 종료

    def health_probe(config, *, timeout_s=None):
        ok, detail = _kit_health_gate(config, timeout_s=timeout_s)
        gate.note_vlm_health(ok, detail)
        return ok, detail

    try:
        outcome = kit_chain.solve_challenge(
            page,
            probe=probe,
            captcha_selector=captcha_selector,
            profile=None,
            deadline=deadline,
            settings=gate.settings,
            ledger=gate.ledger,
            aid=route,
            health_probe=health_probe,
            clock=clock,
        )
    except Exception:  # noqa: BLE001 — 체인 실패가 검색을 실패시키지 않는다
        LOG.warning("solver chain failed route=%s", route, exc_info=True)
        return None
    solver = dict(outcome.solver or {})
    solver.update({"route": route, "cleared": bool(outcome.cleared), "category": outcome.category})
    if outcome.cleared:
        gate.observe_success(route)
    elif outcome.category:
        # 체인 에스컬레이션의 관측 경로는 페이지 표면 제공자가 달라 알 수 없다(키트 규약: other).
        gate.record_escalation(route, outcome.category, source="other",
                               detail=str(getattr(outcome.verdict, "reason", "") or "")[:160])
    return solver

