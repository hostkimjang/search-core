"""환경 변수 해석 — 키트 접두(SOLVERKIT_) 우선, 호스트 레거시 이름 폴백.

모든 설정 값은 이 모듈을 통해 읽는다: 엔드포인트·모델·임계값 하드코딩 0개.
키트 접두 변수가 있으면 그 값이 이기고, 없으면 호스트 저장소의 관례 이름(레거시)을
순서대로 시도한다. 기본 매핑(문서화: README 설정표):
    SOLVERKIT_LLM_BASE_URL  <- 레거시 LLM_BASE_URL
    SOLVERKIT_LLM_MODEL     <- 레거시 LLM_MODEL
    SOLVERKIT_LLM_API_KEY   <- 레거시 LLM_API_KEY
    SOLVERKIT_ACTIONS       <- 레거시 VULNFORGE_SOLVER_ACTIONS
호스트가 다른 별칭이 필요하면 각 설정 로딩부의 legacy=… 인자로 확장한다.
"""
from __future__ import annotations

import os
from typing import Iterable

KIT_PREFIX = "SOLVERKIT_"
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def kit_name(name: str) -> str:
    return KIT_PREFIX + name.strip().upper()


def _first_set(names: Iterable[str]) -> str | None:
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and raw.strip() != "":
            return raw.strip()
    return None


def resolve(name: str, *, legacy: Iterable[str] = ()) -> str | None:
    """키트 접두 이름 -> 레거시 이름 순으로 첫 비어있지 않은 값을 돌려준다."""
    return _first_set([kit_name(name), *legacy])


def env_str(name: str, default: str = "", *, legacy: Iterable[str] = ()) -> str:
    value = resolve(name, legacy=legacy)
    return default if value is None else value


def env_bool(name: str, default: bool, *, legacy: Iterable[str] = ()) -> bool:
    value = resolve(name, legacy=legacy)
    if value is None:
        return default
    low = value.lower()
    if low in TRUE_VALUES:
        return True
    if low in FALSE_VALUES:
        return False
    return default


def env_float(name: str, default: float, *, legacy: Iterable[str] = ()) -> float:
    value = resolve(name, legacy=legacy)
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def env_int(name: str, default: int, *, legacy: Iterable[str] = ()) -> int:
    value = resolve(name, legacy=legacy)
    if value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
