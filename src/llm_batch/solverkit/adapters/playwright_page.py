"""호스트 어댑터 예제 — 플레이라이트 페이지를 PageHost 계약에ToFit.

플레이라이트 페이지는 계약 표를 이미 만족한다(구조적 타입). 이 어댑터가 제공하는 것:
  1. 준수 검사(as_page_host) — 누락 표면을 즉시 보고한다(런타임 AttributeError 대신).
  2. 예산 계약(PlaywrightBudget) — 데드라인으로부터 잔여를 계산해 체인·프로바이더에 주입.
  3. 컨텍스트 보조(warm tab·세션 스냅샷에 필요한 표면을 그대로 씀).
비플레이라이트 호스트(다른 브라우저 드라이버·CEF·수동 세션)는 같은 표를 만족하는 래퍼를
이 예제 모양으로 작성하면 된다 — 키트 본체는 어떤 드라이버에도 직접 의존하지 않는다.

사용(선택 의존성):
    pip install playwright
    from solverkit.adapters.playwright_page import as_page_host, PlaywrightBudget
    page = as_page_host(sync_page)          # 플레이라이트 Page -> 계약 검증 통과 객체
    outcome = solve_challenge(page, probe=..., captcha_selector=..., deadline=budget.deadline)
"""
from __future__ import annotations

import time
from typing import Any, Callable

from ..host import (PAGE_OPTIONAL_ATTRS, PAGE_REQUIRED_ATTRS, BudgetFromDeadline,
                    ContextHost)

# 체인이 실제로 읽는 표면(문서화·검사 겸용). 선택 표면이 없으면 해당 경로가 저하된다.
PLAYWRIGHT_BUDGET_DEFAULT_RESERVE_S = 0.0

# 별칭 — 읽기 좋은 쪽 이름을 권장한다.
PlaywrightBudget = BudgetFromDeadline


def missing_surface(obj: Any, required: tuple[str, ...] = PAGE_REQUIRED_ATTRS) -> list[str]:
    """페이지 계약에서 누락된 표면을 돌려준다(빈 목록이면 준수)."""
    return [name for name in required if not hasattr(obj, name)]


def as_page_host(page: Any, *, strict_optional: bool = False) -> Any:
    """플레이라이트(또는 호환) 페이지가 PageHost 표를 만족하는지 검사하고 그대로 돌려준다.

    strict_optional이 참이면 선택 표면(evaluate/inner_text/context/on/off)까지 요구한다 —
    벤더 판정 관찰·웜업 탭·세션 스냅샷을 쓸 계획일 때 켠다.
    """
    missing = missing_surface(page)
    if strict_optional:
        missing += missing_surface(page, PAGE_OPTIONAL_ATTRS)
    if missing:
        raise TypeError("page does not satisfy PageHost contract; missing: %s" % ", ".join(missing))
    return page


def require_playwright() -> None:
    """선택 의존성 안내 — 이 어댑터 모듈 자체는 플레이라이트를 import하지 않는다(구조적 타입)."""
    try:
        import playwright  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("adapter example targets Playwright pages; install with: pip install playwright") from exc


def deadline_budget(deadline: float | None, *, clock: Callable[[], float] = time.monotonic,
                    reserve_s: float = PLAYWRIGHT_BUDGET_DEFAULT_RESERVE_S) -> BudgetFromDeadline:
    """호스트 시간 계약(예: 검색 길이게 데드라인)으로부터 예산 계약 객체를 만든다."""
    return BudgetFromDeadline(deadline, clock=clock, reserve_s=reserve_s)


def context_surface_ok(context: Any) -> bool:
    """웜업 탭·세션 스냅샷에 필요한 컨텍스트 표면을 만족하는지."""
    required = ("new_page", "cookies", "storage_state")
    return all(callable(getattr(context, name, None)) for name in required)
