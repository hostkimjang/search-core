"""행동 프로파일·웜업 티어 — 정책 구성 계층.

출처: services/search_browser/solver_profiles.py(운영 이식본) + 실험실 profiles.py(원 설계).
ablation 결론(웜업+속도 곡선이 결정적, 스크롤·포인터·가변 대기는 안전선)을 따라 안전선 3종은
각각 설정으로 분리했다. 가변 대기 기본값은 2026-12-11 통보된 범위 0.8~2.0초다(구 2.5~8.0초는
통과 기록 expv3_b05_065008 기준 값 — 차이는 보고서에 명기).

환경 변수(키트 접두 우선, 레거시 폴백):
    SOLVERKIT_PROFILE   / 레거시 BROWSER_SOLVER_PROFILE    프리셋 이름(기본 b)
    SOLVERKIT_WARMUP|VELOCITY|OVERSHOOT|DWELL|SCROLL|POINTER  요소별 on/off(레거시 BROWSER_SOLVER_*)
    SOLVERKIT_MAX_ROUNDS / 레거시 BROWSER_SOLVER_MAX_ROUNDS   격자 시도 상한
    SOLVERKIT_TILE_THRESHOLD|TILE_FALLBACK|TILE_VARIANTS      타일 임계·교차검증 변형 수
    SOLVERKIT_DWELL_MIN|MAX / 레거시 BPROFILE_DWELL_MIN|MAX   가변 대기 범위
    SOLVERKIT_WARMUP_QUERIES                                 쉼표 구분 웜업 질의
예산 페이서(BudgetPacer)는 policy 모듈에 있다 — 프로파일은 '구성', 페이서는 '실행'.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from . import envutil

LOG = logging.getLogger("solverkit.profiles")

WARMUP_FULL_COST_S = 36.0   # 웜업 질의 2건 x goto+대기+간격 최악치 예상 비용
WARMUP_CHEAP_COST_S = 4.0   # 저비용 티어 최소 예산
DEFAULT_WARMUP_QUERIES = ("what is a cve", "how to read a security bulletin")


def warmup_queries() -> tuple[str, ...]:
    raw = envutil.env_str("WARMUP_QUERIES", "")
    if not raw:
        return DEFAULT_WARMUP_QUERIES
    queries = tuple(q.strip() for q in raw.split(",") if q.strip())
    return queries or DEFAULT_WARMUP_QUERIES


@dataclass(frozen=True)
class ProfileConfig:
    """행동 프로파일 — 요소별 on/off와 기본값을 한 곳에서 관리한다."""
    name: str = "b"
    warmup_enabled: bool = True      # 웜업 질의 선행(b 필수 — 자동 티어가 예산으로 full/cheap/none 결정)
    velocity_curve: bool = True      # 속도 곡선 이동(b 필수 — ablation 결정적 요소)
    overshoot: bool = True           # 도착 후 과형 조정(안전선)
    variable_dwell: bool = True      # 클릭 전 가변 대기(안전선)
    dwell_lo: float = 0.8            # 2026-12-11 통보 새 범위(구 2.5 — 보고서 참조)
    dwell_hi: float = 2.0
    scroll_history: bool = True      # 스크롤 이력(안전선)
    pointer_warmup: bool = True      # 체크박스 전 포인터 워밍업(안전선)
    max_rounds: int = 3              # 격자 시도 상한(실험: 시도당 격자 최대 3라운드)
    tile_threshold: float = 0.75     # 셀 확신 임계(통과 기록의 최소신뢰도 0.95는 임계 이상)
    tile_fallback_top: float = 0.75  # 선택 없을 때 최상 후보 단일 제출 임계
    tile_variants: int = 3           # 교차검증 프롬프트 변형 수
    warmup_gap: tuple = (5.5, 7.5)   # 웜업 질의 간 대기(초)

    @property
    def dwell_range(self) -> tuple[float, float]:
        lo, hi = sorted((float(self.dwell_lo), float(self.dwell_hi)))
        return lo, hi


PRESETS: dict[str, ProfileConfig] = {
    "b": ProfileConfig(),
    "a": ProfileConfig(name="a", warmup_enabled=False, velocity_curve=False, overshoot=False,
                       variable_dwell=False, scroll_history=False, pointer_warmup=False),
}

_FLAG_OVERRIDES = (
    ("WARMUP", "warmup_enabled", ("BROWSER_SOLVER_WARMUP",)),
    ("VELOCITY", "velocity_curve", ("BROWSER_SOLVER_VELOCITY",)),
    ("OVERSHOOT", "overshoot", ("BROWSER_SOLVER_OVERSHOOT",)),
    ("DWELL", "variable_dwell", ("BROWSER_SOLVER_DWELL",)),
    ("SCROLL", "scroll_history", ("BROWSER_SOLVER_SCROLL",)),
    ("POINTER", "pointer_warmup", ("BROWSER_SOLVER_POINTER",)),
)


def _env_flag(name: str, legacy: tuple[str, ...]) -> bool | None:
    value = envutil.resolve(name, legacy=legacy)
    if value is None:
        return None
    low = value.lower()
    if low in envutil.TRUE_VALUES:
        return True
    if low in envutil.FALSE_VALUES:
        return False
    return None


def profile_from_env() -> ProfileConfig:
    """프리셋 + 요소별 환경 변수 overrides(override 우선). 기본은 검증된 b."""
    name = (envutil.env_str("PROFILE", "b", legacy=("BROWSER_SOLVER_PROFILE",)) or "b").strip().lower() or "b"
    base = PRESETS.get(name)
    if base is None:
        LOG.warning("unknown profile preset %r — using preset 'b'", name)
        base = PRESETS["b"]
    overrides: dict = {}
    for env_name, field_name, legacy in _FLAG_OVERRIDES:
        value = _env_flag(env_name, legacy)
        if value is not None:
            overrides[field_name] = value
    rounds = envutil.env_int("MAX_ROUNDS", base.max_rounds, legacy=("BROWSER_SOLVER_MAX_ROUNDS",))
    if rounds >= 1:
        overrides["max_rounds"] = rounds
    threshold = envutil.env_float("TILE_THRESHOLD", base.tile_threshold,
                                  legacy=("BROWSER_SOLVER_TILE_THRESHOLD",))
    if 0.0 < threshold <= 1.0:
        overrides["tile_threshold"] = threshold
    fallback = envutil.env_float("TILE_FALLBACK", base.tile_fallback_top,
                                 legacy=("BROWSER_SOLVER_TILE_FALLBACK",))
    if 0.0 < fallback <= 1.0:
        overrides["tile_fallback_top"] = fallback
    variants = envutil.env_int("TILE_VARIANTS", base.tile_variants,
                               legacy=("BROWSER_SOLVER_TILE_VARIANTS",))
    if variants >= 1:
        overrides["tile_variants"] = min(variants, 3)
    dwell_min = envutil.env_float("DWELL_MIN", base.dwell_lo, legacy=("BPROFILE_DWELL_MIN",))
    dwell_max = envutil.env_float("DWELL_MAX", base.dwell_hi, legacy=("BPROFILE_DWELL_MAX",))
    if dwell_min > 0.0 or dwell_max > 0.0:
        overrides["dwell_lo"], overrides["dwell_hi"] = dwell_min, dwell_max
    return replace(base, **overrides) if overrides else base


def warmup_tier_for(profile: ProfileConfig, budget_s: float) -> str:
    """auto 티어 결정: full=웜업 질의 실행, cheap=포인터/스크롤만, none=생략.

    운영 예산(기본 20초)에서는 통상 cheap 티어가 답이다 — full 티어의 예상 비용(36초)이
    예산보다 크기 때문이다. 실험 통과 기록(웜업 포함 119초)과의 차이는 보고서에 명기한다.
    """
    if not profile.warmup_enabled or budget_s <= 0:
        return "none"
    if budget_s >= WARMUP_FULL_COST_S:
        return "full"
    if budget_s >= WARMUP_CHEAP_COST_S:
        return "cheap"
    return "none"
