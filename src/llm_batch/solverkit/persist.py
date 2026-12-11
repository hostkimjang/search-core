"""상태 영속화 패턴 — 게이트 상태(SQLite WAL) + 세션 인덱스(JSON).

출처: services/search_bridge/gate_store.py(시계 변환·flush 규율·강등) +
services/search_browser/solver_sessions.py(세션 인덱스·지문·원자적 쓰기).

게이트 상태 패턴(재진입 폭풍 차단): 재시작 후에도 휴지 잔여·직전 호출 기록·서킷 프로브 유예·
스트라이크 카운터의 연속성이 살아 있어야 한다(카운터 연속성이 이 기능의 존재 이유 — 리셋하면
잠깐 열렸던 길이 다시 잠식한다). 시계 변환: 런타임 상태는 monotonic 기준이라 재시작 후
무의미하다 — 저장 시점에 미래 시각을 벽시계로 평행 이동시키고(wall = wall_now + (mono-mono_now)),
복원 시 역변환으로 현재 프로세스의 monotonic 잔여를 만든다. 만료된 값은 버리고 상한은 정책
최대값으로 클램프한다. 토큰 버킷은 (개수, 벽시계 갱신)을 저장해 복원 후 첫 조회 때 경과초만큼
충천시킨다. 규율: 더티 플래그 + 주기 flush, 고영향 전이에서는 즉시 flush 예약, 종료 시 최종
flush. 저장소 오류는 호스트 작업을 실패시키지 않는다: 경고 후 메모리 전용으로 강등되고 다음
주기에 다시 시도한다(영속화는 가용성 최적화이지 계약이 아니다).

세션 인덱스 패턴: 통과 세션의 쿠키 본문은 저장하지 않는다 — 지문(sha256)·만료·상태만 남긴다
(마스킹·보존 규약과 충돌하지 않게). 원자적 쓰기(임시 파일+os.replace), 만료 소멸(prune),
재사용 후보 조회(find_warm). 저장은 플래그 뒤 선택 사항이다 — 호스트가 켜야 요청 경로에서
호출된다(기본 off).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger("solverkit.persist")

SCHEMA = 2
PROBE_CAP_S = 180.0
SESSION_STATES = frozenset({"pending", "solved", "failed", "audio_unsupported"})
INDEX_NAME = "sessions.json"
DEFAULT_TTL_S = 3600.0  # 검증 쿠키 수명 추정(운영 튜닝 대상 — 보고서에 명기)


# ——— 게이트 상태: 런타임(monotonic) <-> 저장(벽시계) ———
@dataclass
class CircuitLive:
    """서킷 상태의 런타임 뷰(monotonic 시각). 게이트 구현이 이 모양으로 expon면 직렬화된다."""
    state: str = "closed"          # closed | open | half_open
    failures: int = 0
    generation: int = 0
    until: float = 0.0             # monotonic(열림 만료)
    probe_until: float = 0.0       # monotonic(프로브 유예 만료)


@dataclass
class LiveRouteState:
    """길(route) 하나의 런타임 상태. 호스트 게이트(휴지·스트라이크·버킷·서킷)를 이 모양으로 노출."""
    last_sent: float | None = None                 # monotonic
    blocked: tuple[float, str] | None = None       # (monotonic 만료, 사유)
    soft_blocked: tuple[float, str] | None = None
    strikes: int = 0
    soft_strikes: int = 0
    off_topic: int = 0
    tokens: tuple[float, float] | None = None      # (개수, monotonic 갱신)
    circuit: CircuitLive | None = None


def _shift_to_mono(wall_value: float, mono_now: float, wall_now: float) -> float:
    """저장 시점 벽시계 기준 값을 현재 프로세스 monotonic 영역으로 옮긴다(아핀 이동)."""
    return wall_value + (mono_now - wall_now)


def serialize_routes(states: dict[str, LiveRouteState], *, mono_now: float, wall_now: float) -> dict:
    """런타임 상태 집합을 길별로 직렬화한다. 미래 시각은 벽시계로 환산해 저장한다."""
    routes: dict[str, Any] = {}
    for route, state in sorted(states.items()):
        entry: dict[str, Any] = {}
        if state.last_sent is not None:
            entry["last_sent_wall"] = wall_now + (float(state.last_sent) - mono_now)
        for name, value in (("blocked", state.blocked), ("soft_blocked", state.soft_blocked)):
            if value and float(value[0]) > 0:
                entry[name] = {"wall_until": wall_now + (float(value[0]) - mono_now),
                               "reason": str(value[1])[:200]}
        for name in ("strikes", "soft_strikes", "off_topic"):
            count = int(getattr(state, name))
            if count:
                entry[name] = count
        if state.tokens is not None:
            count, updated = state.tokens
            entry["tokens"] = {"count": float(count),
                               "wall_updated": wall_now + (float(updated) - mono_now)}
        circuit = state.circuit
        if circuit is not None and (circuit.state != "closed" or circuit.failures or circuit.generation
                                    or circuit.until or circuit.probe_until):
            entry["circuit"] = {
                "failures": int(circuit.failures), "state": circuit.state, "generation": int(circuit.generation),
                "wall_until": wall_now + (float(circuit.until) - mono_now) if circuit.until else None,
                "wall_probe_until": wall_now + (float(circuit.probe_until) - mono_now) if circuit.probe_until else None}
        if entry:
            routes[route] = entry
    return {"schema": SCHEMA, "saved_at_wall": wall_now, "routes": routes}


def restore_routes(states: dict[str, LiveRouteState], snapshot: Any, *, mono_now: float, wall_now: float,
                   cooldown_max: float = 0.0, probe_cap_s: float = PROBE_CAP_S,
                   budgets: dict[str, tuple[float, float]] | None = None) -> int:
    """저장된 스냅샷을 런타임 상태로 복원한다. 반환값은 복원한 길 수. 한 행의 손상이 다른 길을 막지 않는다.

    budgets: 길별 (용량, 초당 충천량) — 토큰 버킷 복원 시 재시작 전 경과만큼 충천시킨다.
    """
    if not isinstance(snapshot, dict):
        return 0
    saved_wall = snapshot.get("saved_at_wall")
    if not isinstance(saved_wall, (int, float)) or saved_wall <= 0:
        return 0
    restored = 0

    def clamp_remaining(mono_value: float, cap: float) -> float | None:
        remaining = mono_value - mono_now
        if remaining <= 0:
            return None  # 만료 — 버린다
        return mono_now + (min(remaining, cap) if cap > 0 else remaining)

    for route, entry in (snapshot.get("routes") or {}).items():
        if not isinstance(entry, dict):
            continue
        state = states.get(route)
        if state is None:
            state = states[route] = LiveRouteState()
        try:
            last_sent = entry.get("last_sent_wall")
            if isinstance(last_sent, (int, float)) and not isinstance(last_sent, bool):
                # 미래로 보이는 것은 방금 보낸 것으로 보수적으로 본다(간격 규율 우회 방지).
                state.last_sent = min(mono_now, _shift_to_mono(float(last_sent), mono_now, wall_now))
            for name in ("blocked", "soft_blocked"):
                block = entry.get(name)
                if isinstance(block, dict) and isinstance(block.get("wall_until"), (int, float)):
                    mono_until = clamp_remaining(_shift_to_mono(float(block["wall_until"]), mono_now, wall_now),
                                                 cooldown_max)
                    if mono_until is not None:
                        setattr(state, name, (mono_until, str(block.get("reason") or "")[:200]))
            for name in ("strikes", "soft_strikes", "off_topic"):
                value = entry.get(name)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    setattr(state, name, value)
            tokens = entry.get("tokens")
            budget = (budgets or {}).get(route)
            if (isinstance(tokens, dict) and budget is not None
                    and isinstance(tokens.get("count"), (int, float))
                    and not isinstance(tokens.get("count"), bool)
                    and isinstance(tokens.get("wall_updated"), (int, float))):
                capacity, refill = float(budget[0]), float(budget[1])
                count = float(tokens["count"])
                wall_updated = float(tokens["wall_updated"])
                if refill > 0:
                    count += max(0.0, float(wall_now) - wall_updated) / refill  # 재시작 전 경과만큼 충천
                state.tokens = (max(0.0, min(capacity, count)), mono_now)
            circuit_entry = entry.get("circuit")
            if isinstance(circuit_entry, dict) and circuit_entry.get("state") in ("closed", "open", "half_open"):
                circuit = state.circuit or CircuitLive()
                failures = circuit_entry.get("failures")
                generation = circuit_entry.get("generation")
                circuit.failures = failures if isinstance(failures, int) and not isinstance(failures, bool) and failures >= 0 else 0
                circuit.generation = generation if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0 else 0
                circuit.state = circuit_entry["state"]
                for attr, key, cap in (("until", "wall_until", cooldown_max),
                                       ("probe_until", "wall_probe_until", probe_cap_s)):
                    wall_value = circuit_entry.get(key)
                    attr_value = 0.0
                    if isinstance(wall_value, (int, float)) and not isinstance(wall_value, bool):
                        mono_value = clamp_remaining(_shift_to_mono(float(wall_value), mono_now, wall_now), cap)
                        attr_value = mono_value if mono_value is not None else 0.0
                    setattr(circuit, attr, attr_value)
                state.circuit = circuit
            restored += 1
        except Exception:  # noqa: BLE001 — 열 하나 손상 나머지 보존
            LOG.warning("gate_state row skipped route=%s", route, exc_info=True)
    return restored


class GateStore:
    """게이트 상태 테이블의 동기 저장/복원 코어 + 더티 플래그 flush 규율.

    비동기 오케스트레이션(주기 루프·종료 플러시)은 호스트 이벤트 루프에서 이 동기 메서드를
    스레드로 오프로딩해 쓴다(run_flush_loop는 스레드 버전 예제). 저장 경로는 절대 예외를
    던지지 않는다 — 실패는 강등 플래그와 경고 로그로 드러난다.
    """

    def __init__(self, path: str | Path, *, flush_seconds: float = 5.0,
                 wall: Callable[[], float] = time.time, clock: Callable[[], float] = time.monotonic,
                 log: logging.Logger | None = None) -> None:
        self.path = Path(path)
        self.flush_seconds = max(0.05, float(flush_seconds))
        self._wall = wall
        self._clock = clock
        self._log = log or LOG
        self._dirty = False
        self._degraded = False
        self._failure_count = 0
        self._last_flush = 0.0
        self._export: Callable[[], dict] | None = None
        self._lock = threading.Lock()

    # — 변경 알림(호스트 게이트의 상태 변경 콜백으로 연결) —
    def notify_change(self, kind: str = "periodic") -> None:
        self._dirty = True
        # kind == "impact"(하드 휴지 진입·서킷 오픈)면 호스트가 즉시 flush를 예약한다 —
        # 이 구현에서는 다음 flush_if_due 호출이 주기를 기다리지 않고 반영한다.
        if kind == "impact":
            self._last_flush = 0.0

    request_flush = notify_change  # 명시적 즉각 flush 요청(동일 시맨틱)

    def attach_export(self, export: Callable[[], dict]) -> None:
        """저장 시 호출할 내보내기 함수(serialize_routes 부분 적용 등)를 연결한다."""
        self._export = export

    # — 동기 코어 —
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), timeout=5.0)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("CREATE TABLE IF NOT EXISTS gate_state"
                         "(route TEXT PRIMARY KEY, state_json TEXT NOT NULL, updated_at REAL NOT NULL)")
        return connection

    def save(self, export: dict) -> None:
        wall = float(export.get("saved_at_wall") or self._wall())
        rows = [(route, json.dumps(entry, ensure_ascii=False, sort_keys=True), wall)
                for route, entry in sorted((export.get("routes") or {}).items())]
        connection = self._connect()
        try:
            with connection:
                connection.execute("DELETE FROM gate_state")
                connection.executemany("INSERT INTO gate_state(route, state_json, updated_at) VALUES (?, ?, ?)", rows)
        finally:
            connection.close()

    def load(self) -> dict | None:
        if not self.path.exists():
            return None
        connection = self._connect()
        try:
            rows = connection.execute("SELECT route, state_json, updated_at FROM gate_state").fetchall()
        finally:
            connection.close()
        routes: dict[str, Any] = {}
        saved_wall = 0.0
        for route, raw, updated in rows:
            try:
                entry = json.loads(raw)
            except (ValueError, TypeError):
                self._log.warning("gate_state row unreadable route=%s", route)
                continue
            if isinstance(entry, dict):
                routes[route] = entry
                if isinstance(updated, (int, float)):
                    saved_wall = max(saved_wall, float(updated))
        if not routes:
            return None
        return {"schema": SCHEMA, "saved_at_wall": saved_wall, "routes": routes}

    # — flush 규율(더티 플래그 + 주기 + 최종) —
    def flush_if_due(self) -> bool:
        """더티이고 주기(또는 impact 직후)면 내보내기+저장을 수행한다. 성공 시 True."""
        if not self._dirty or self._export is None:
            return False
        now = self._clock()
        if now - self._last_flush < self.flush_seconds:
            return False
        return self.final_flush()

    def final_flush(self) -> bool:
        """즉시 저장(종료 시 반드시 호출 — 호스트 종료 훅에 연결한다)."""
        if self._export is None:
            return False
        try:
            self.save(self._export())
            self._dirty = False
            self._last_flush = self._clock()
            self._degraded = False
            return True
        except Exception as exc:  # noqa: BLE001 — 저장 실패는 강등(메모리 전용)으로
            self._degrade(exc, "flush")
            return False

    @property
    def degraded(self) -> bool:
        return self._degraded

    def run_flush_loop(self, stop: Any) -> None:
        """스레드 버전 주기 flush 루프 예제(호스트가 별도 스레드에서 호출). stop은 threading.Event."""
        while not stop.is_set():
            try:
                self.flush_if_due()
            except Exception:  # noqa: BLE001
                pass
            stop.wait(self.flush_seconds)

    def _degrade(self, exc: BaseException, stage: str) -> None:
        self._degraded = True
        self._dirty = True  # 다음 주기에 재시도
        self._failure_count += 1
        if self._failure_count == 1 or self._failure_count % 12 == 0:  # 로그 폭주 방지
            self._log.warning("gate_state %s failed, degrading to memory-only: %s", stage, exc)


# ——— 세션 인덱스(JSON) ———
def token_fingerprint(cookies: list[dict] | None) -> str:
    """쿠키 집합의 지문 — 본문은 저장하지 않고 대조만 한다(이름 정렬 후 값 포함 해시)."""
    joined = "\n".join(sorted("%s=%s" % (c.get("name", ""), c.get("value", "")) for c in cookies or []))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


class SessionLedger:
    """세션 인덱스(JSON) — 원자적 쓰기, 만료 소멸, 상태 검사. lane은 호스트 정의 경로 키다."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.Lock()
        self._path = self.directory / INDEX_NAME

    def _load(self) -> dict[str, Any]:
        if not self._path.is_file():
            return {"sessions": {}}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            LOG.warning("solver session index unreadable — starting fresh: %s", self._path)
            return {"sessions": {}}
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
            return {"sessions": {}}
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.directory,
                                             prefix=INDEX_NAME + ".", suffix=".part", delete=False)
        try:
            with handle:
                json.dump(data, handle, ensure_ascii=False, sort_keys=True)
            os.replace(handle.name, self._path)
        except OSError:
            Path(handle.name).unlink(missing_ok=True)
            raise

    def _prune(self, data: dict[str, Any], now: float) -> list[str]:
        expired = [sid for sid, row in data["sessions"].items()
                   if isinstance(row, dict) and float(row.get("expires_at") or 0.0) <= now]
        for sid in expired:
            data["sessions"].pop(sid, None)
        return expired

    def record(self, *, lane: str, state: str, attempts: int, solve_latency_ms: int,
               profile: str | None = None, exit_id: str | None = None, ttl_s: float = DEFAULT_TTL_S,
               token_fp: str | None = None, storage_state: str | None = None,
               query_sha256: str | None = None, now: float | None = None) -> dict[str, Any]:
        if state not in SESSION_STATES:
            raise ValueError("unknown solver session state: %r" % (state,))
        moment = now if now is not None else time.time()
        stamp = datetime.fromtimestamp(moment, UTC).strftime("%Y%m%dT%H%M%SZ")
        row = {"session_id": "ss_%s_%s" % (stamp, secrets.token_hex(4)),
               "lane": lane, "profile": profile, "exit_id": exit_id, "state": state,
               "attempts": int(attempts), "first_seen": moment, "last_used": moment,
               "expires_at": moment + max(0.0, float(ttl_s)),
               "solve_latency_ms": int(solve_latency_ms), "token_fingerprint": token_fp,
               "storage_state": storage_state, "query_sha256": query_sha256}
        with self._lock:
            try:
                data = self._load()
            except OSError:
                data = {"sessions": {}}
            self._prune(data, moment)
            data["sessions"][row["session_id"]] = row
            try:
                self._write(data)
            except OSError as exc:
                LOG.warning("solver session index write failed: %s", exc)
                raise
        return row

    def all_rows(self, now: float | None = None) -> list[dict[str, Any]]:
        moment = now if now is not None else time.time()
        with self._lock:
            data = self._load()
            self._prune(data, moment)
        return sorted(data["sessions"].values(), key=lambda row: float(row.get("last_used") or 0.0))

    def find_warm(self, lane: str, profile: str | None = None, *, now: float | None = None) -> dict | None:
        """재사용 후보: 같은 lane(프로필 일치 시)의 가장 최근 solved·미만료 행."""
        candidates = [row for row in self.all_rows(now=now)
                      if row.get("lane") == lane and row.get("state") == "solved"
                      and (profile is None or row.get("profile") == profile)]
        return candidates[-1] if candidates else None


def save_passed_session(context: Any, *, lane: str, ledger: SessionLedger, attempts: int,
                        solve_latency_ms: int, profile: str | None = None, ttl_s: float = DEFAULT_TTL_S,
                        query: str = "") -> dict | None:
    """통과 세션 저장: storage_state 스냅샷 파일 + 인덱스 행(지문·만료·상태). 실패는 경고만."""
    directory = ledger.directory
    try:
        directory.mkdir(parents=True, exist_ok=True)
        name = "state_%s_%s.json" % (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"), secrets.token_hex(3))
        snapshot = directory / name
        context.storage_state(path=str(snapshot))
        cookies = context.cookies() if hasattr(context, "cookies") else []
        row = ledger.record(lane=lane, state="solved", attempts=attempts,
                            solve_latency_ms=solve_latency_ms, profile=profile, ttl_s=ttl_s,
                            token_fp=token_fingerprint(cookies), storage_state=name,
                            query_sha256=hashlib.sha256(query.encode("utf-8")).hexdigest() if query else None)
        return row
    except Exception as exc:  # noqa: BLE001 — 영속화 실패가 검색을 실패시키지 않는다
        LOG.warning("solver session persist failed lane=%s: %s", lane, exc)
        return None
