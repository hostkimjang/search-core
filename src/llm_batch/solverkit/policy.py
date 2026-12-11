"""예산 페이서·에스컬레이션 계약·액션 화이트리스트·헬스체크 게이트.

출처: services/search_browser/solver_profiles.py(BudgetPacer) + solver.py(액션 화이트리스트·
헬스체크 게이트·에스컬레이션 상태 상수).

무한 재시도 방지 계약(보안 노트 — 호스트 연동 체크리스트 참조):
  1. 해결 루프 전체는 예산 안에서만 돈다 — 소진 시 BudgetExceeded/PENDING으로 정상 복귀.
  2. 행동 라운드는 profile.max_rounds로 상한이 강제된다.
  3. 액션 화이트리스트: 구조 단계(capture/classify/retry/record/escalate)만 기본이고,
     클릭·입력을 수반하는 actor_* 토큰은 명시적으로 켜야 실행된다(기본 off).
  4. 헬스체크 게이트: VLM 엔드포인트 확인 실패는 예산을 태우지 않는 즉시 PENDING 에스컬레이션.
  5. 벤더 제한(429) 관측 시 actions.VendorLimitedError가 같은 에스컬레이션 계약으로 합류한다.
"""
from __future__ import annotations

import logging
import math
import random
import time
from typing import Any, Callable

from . import envutil
from .classify import ProviderConfig, probe_vlm_health

LOG = logging.getLogger("solverkit.policy")

# 에스컬레이션 상태(인시던트 block_type 기록값 — 원본 solver.py와 같은 문자열).
AUDIO_UNSUPPORTED = "captcha_audio_unsupported"
PENDING = "captcha_pending"
SOLVED = "captcha_solved"
FAILED = "captcha_failed"
GATE_VLM_UNAVAILABLE = "vlm_unavailable"

# 액션 화이트리스트. 구조 단계는 루프의 일부로 항상 수행되고, 조정 가능한 단계는
# classify(VLM 판정 호출)·retry(지터 자동 재시도 1회)다. actor_*는 클릭 권한 토큰 — 기본 off.
DEFAULT_ACTIONS = ("capture", "classify", "retry", "record", "escalate")
ACTOR_ACTIONS = ("actor_checkbox", "actor_grid", "actor_text", "actor_audio")
KNOWN_ACTIONS = DEFAULT_ACTIONS + ACTOR_ACTIONS


class BudgetExceeded(Exception):
    """행동 단계 중 해결 예산이 소진되었음을 알린다(호출자는 에스컬레이션으로 복귀)."""


def parse_actions(raw: str | None) -> tuple[frozenset, tuple]:
    """쉼표 구분 액션 목록을 읽는다. 빈 값=기본 집합, 미인식 토큰은 경고 후 무시 목록으로 돌려준다."""
    tokens = [token.strip() for token in (raw or "").split(",") if token.strip()]
    if not tokens:
        return frozenset(DEFAULT_ACTIONS), ()
    known = tuple(token for token in tokens if token in KNOWN_ACTIONS)
    unknown = tuple(token for token in tokens if token not in KNOWN_ACTIONS)
    return frozenset(known), unknown


def actions_from_env() -> tuple[frozenset, tuple]:
    """솔버 액션 집합을 환경 변수에서 읽는다(키트 접두 우선, 레거시 VULNFORGE_SOLVER_ACTIONS 폴백)."""
    return parse_actions(envutil.env_str("ACTIONS", "", legacy=("VULNFORGE_SOLVER_ACTIONS",)))


def health_timeout_s(config: ProviderConfig, *, default_s: float = 2.0) -> float:
    """헬스체크 프로브의 시간 제한(초): 기본 2초, VLM 시간초과를 넘지 않는다."""
    limit = envutil.env_float("HEALTH_TIMEOUT_S", default_s,
                              legacy=("BROWSER_SOLVER_HEALTH_TIMEOUT_S",))
    return max(0.25, min(limit, config.timeout_s))


def health_gate(config: ProviderConfig, *, timeout_s: float | None = None,
                prober: Callable[..., tuple[bool, str]] | None = None) -> tuple[bool, str]:
    """헬스체크 게이트 진입점. prober 주입으로 교체 가능(시험은 스텁)."""
    return (prober or probe_vlm_health)(config, timeout_s=timeout_s)


class BudgetPacer:
    """해결 예산을 행동 단계에 배분한다. 대기는 남은 예산의 share 안으로 압축되고 소진 시 예외.

    시간 계약: 해결 루프 전체는 min(기본 예산, 남은 시간-여유) 안에만 돈다(BudgetPacer가 그
    예산을 행동 단계에 배분). 대기 값은 남은 예산의 share 비율 안으로 압축되고, 행동 중 예산이
    떨어지면 BudgetExceeded를 던진다. 호출자(해결 체인)는 이를 잡아 에스컬레이션으로 정상 복귀
   시킨다. 예산 압축에서도 궤적의 형태(속도 곡선)는 보존되고 대기와 단계 수만 줄어든다.
    """

    def __init__(self, deadline: float | None, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, reserve_s: float = 0.0) -> None:
        self.deadline = deadline
        self._clock = clock
        self._sleep = sleep
        self.reserve_s = max(0.0, float(reserve_s))
        self.started = clock()

    def remaining(self) -> float:
        if self.deadline is None:
            return math.inf
        return self.deadline - self.reserve_s - self._clock()

    def exhausted(self) -> bool:
        return self.remaining() <= 0.0

    def check(self) -> None:
        if self.exhausted():
            raise BudgetExceeded("solve budget exhausted")

    def scaled(self, lo: float, hi: float, share: float = 1.0) -> tuple[float, float]:
        """대기 구간 [lo, hi]를 남은 예산의 share 비율 안으로 압축한다(lo<=hi 정규화 포함)."""
        lo = max(0.0, float(lo))
        hi = max(0.0, float(hi))
        if lo > hi:
            lo, hi = hi, lo
        remaining = self.remaining()
        if math.isinf(remaining):
            return lo, hi
        cap = max(0.0, remaining * max(0.0, min(1.0, share)))
        hi = min(hi, cap)
        lo = min(lo, hi)
        return lo, hi

    def wait(self, seconds: float) -> bool:
        """예산 안에서 잔다(초과분 절삭). 잠든 뒤에도 예산이 남으면 True를 돌려준다."""
        self.check()
        remaining = self.remaining()
        actual = max(0.0, min(float(seconds), remaining))
        if actual > 0:
            self._sleep(actual)
        return self.remaining() > 0.0

    def wait_range(self, lo: float, hi: float, rng: random.Random | None = None, share: float = 1.0) -> bool:
        lo2, hi2 = self.scaled(lo, hi, share)
        return self.wait((rng or random).uniform(lo2, hi2))
