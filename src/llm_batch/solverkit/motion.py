"""속도 곡선 모션·가변 대기·휴먼 클릭·웜업 모션 — 행동 계층의 '몸'.

출처: services/search_browser/actor.py(move_path·human_click·variable_dwell·pointer_warmup·
scroll_history·warmup_searches·cheap_warmup·rel_center) + 실험실 profiles.py(원 설계).
모든 함수는 주입된 예산 페이서(BudgetPacer)·프로파일(ProfileConfig)·난수원(rng)만 안다.
호스트 페이지 객체는 아래 메서드만 가지면 된다(host.py PageHost 계약 참조):
    mouse.move(x,y) / mouse.down() / mouse.up() / mouse.wheel(dx,dy)
    wait_for_timeout(ms) / viewport_size / context.new_page() / goto(url, ...)
웜업 내비게이션은 별도 탭에서 보낸다 — 같은 탭이면 시드 챌린지가 사라지고 이후 행동·통과
검증이 다른 페이지를 보게 된다(엔드투엔드 2차 시행 실측 교훈). 탭을 못 열면 웜업 없이
진행한다(챌린지 보존이 웜업보다 우선 — 저비용 티어의 모션 웜업만 남는다).
"""
from __future__ import annotations

import logging
import math
import random
import time
from typing import Any, Callable

from .policy import BudgetPacer
from .profiles import ProfileConfig, warmup_queries

LOG = logging.getLogger("solverkit.motion")

DEFAULT_VIEWPORT = (1365.0, 1800.0)


def get_viewport(page: Any) -> tuple[float, float]:
    try:
        size = page.viewport_size or {}
        width = float(size.get("width") or 0.0)
        height = float(size.get("height") or 0.0)
        if width > 0.0 and height > 0.0:
            return width, height
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_VIEWPORT


def rel_center(rel: Any, viewport: tuple[float, float]) -> tuple[float, float] | None:
    """VLM 상대 좌표(0~1)를 화면 중심 좌표로. dict 박스(x/y/w/h)와 [x, y] 목록을 모두 받는다."""
    if not rel:
        return None
    width, height = viewport
    try:
        if isinstance(rel, (list, tuple)) and len(rel) == 2:
            return float(rel[0]) * width, float(rel[1]) * height
        if isinstance(rel, dict):
            x = float(rel.get("x") or 0.0) + float(rel.get("w") or 0.0) / 2.0
            y = float(rel.get("y") or 0.0) + float(rel.get("h") or 0.0) / 2.0
            return x * width, y * height
    except (TypeError, ValueError):
        return None
    return None


def _bezier_points(x0: float, y0: float, cx: float, cy: float,
                   x1: float, y1: float, steps: int) -> list[tuple[float, float]]:
    points = []
    for i in range(1, steps + 1):
        t = i / steps
        bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t * t * x1
        by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t * t * y1
        points.append((bx, by))
    return points


def paced_page_wait(page: Any, milliseconds: float, pacer: BudgetPacer) -> None:
    """페이지 내 대기(wait_for_timeout)도 예산 압축을 받는다. 예외는 호출자(행동 단계)가 흡수."""
    seconds = max(0.0, float(milliseconds) / 1000.0)
    pacer.wait(seconds)
    try:
        page.wait_for_timeout(max(0, int(seconds * 1000)))
    except Exception:  # noqa: BLE001
        pass


def move_path(page: Any, x: float, y: float, *, pacer: BudgetPacer, profile: ProfileConfig,
              rng: random.Random, overshoot: bool | None = None) -> None:
    """(x, y)로 이동. velocity_curve면 베지어 궤적(양 끝 감속·중반 가속)+선택적 과형 조정,
    아니면 직선 몇 걸음(기준선 a). 전체 이동 시간은 남은 예산의 절반 안으로 압축된다."""
    width, height = get_viewport(page)
    span_x = min(320.0, width * 0.24)
    span_y = min(240.0, height * 0.14)
    x0 = rng.uniform(max(5.0, x - span_x), min(width - 5.0, x + span_x))
    y0 = rng.uniform(max(5.0, y - span_y), min(height - 5.0, y + span_y))
    distance = math.hypot(x - x0, y - y0)
    if not profile.velocity_curve:
        page.mouse.move(x0, y0)
        page.mouse.move(x, y)
        return
    cx = (x0 + x) / 2 + rng.uniform(-0.18, 0.18) * distance
    cy = (y0 + y) / 2 + rng.uniform(-0.18, 0.18) * distance
    steps = max(14, int(distance / rng.uniform(9, 16)))
    points = _bezier_points(x0, y0, cx, cy, x, y, steps)
    use_overshoot = profile.overshoot if overshoot is None else overshoot
    if use_overshoot and distance > 140 and rng.random() < 0.75:
        # 과형 조정: 타겟을 살짝 지나쳐서 돌아온다(휴먼 미세 수정).
        over_x = x + rng.uniform(6, 26) * rng.choice([-1, 1])
        over_y = y + rng.uniform(6, 26) * rng.choice([-1, 1])
        back = _bezier_points(x, y, (x + over_x) / 2, (y + over_y) / 2, over_x, over_y,
                              rng.randint(4, 8))
        back2 = _bezier_points(over_x, over_y, over_x, over_y, x, y, rng.randint(5, 9))
        points = points + back + back2
    delays: list[float] = []
    for index in range(len(points)):
        t = (index + 1) / len(points)
        speed = 0.25 + 0.75 * math.sin(math.pi * t)  # 양 끝 감속, 중반 가속
        delays.append(rng.uniform(0.004, 0.016) / max(0.08, speed))
    allowed = max(0.0, pacer.remaining()) * 0.5
    scale = min(1.0, allowed / sum(delays)) if delays and sum(delays) > 0 else 1.0
    page.mouse.move(x0, y0)
    jitter = 1.2
    for index, (bx, by) in enumerate(points):
        pacer.wait(delays[index] * scale)
        page.mouse.move(bx + rng.uniform(-jitter, jitter), by + rng.uniform(-jitter, jitter))


def variable_dwell(pacer: BudgetPacer, profile: ProfileConfig, rng: random.Random) -> None:
    """클릭 전 가변 대기: 정규분포를 범위 안으로 클램프(기본값은 새 범위 0.8~2.0초).
    예산이 빠듯하면 share 0.25 안으로 압축된다."""
    if not profile.variable_dwell:
        return
    lo, hi = profile.dwell_range
    pacer.wait_range(lo, hi, rng=rng, share=0.25)


def human_click(page: Any, x: float, y: float, *, pacer: BudgetPacer, profile: ProfileConfig,
                rng: random.Random, overshoot: bool | None = None) -> None:
    """개선 휴먼 클릭(b 프로파일): 가변 대기 -> 속도 곡선 이동(+과형) -> 타겟 위 미세 체류 -> 클릭."""
    variable_dwell(pacer, profile, rng)
    move_path(page, x, y, pacer=pacer, profile=profile, rng=rng, overshoot=overshoot)
    pacer.wait_range(0.04, 0.22, rng=rng)  # 타겟 위 미세 체류
    page.mouse.down()
    pacer.wait_range(0.05, 0.16, rng=rng)  # 누르는 시간 분포
    page.mouse.up()
    pacer.wait_range(0.03, 0.12, rng=rng)  # 클릭 후 잔여 동작


def pointer_warmup(page: Any, pacer: BudgetPacer, profile: ProfileConfig, rng: random.Random) -> int:
    """타겟 밖의 무의미한 포인터 이동 2~4건(체크박스 전 워밍업). 수행 건수를 돌려준다."""
    if not profile.pointer_warmup:
        return 0
    width, height = get_viewport(page)
    moved = 0
    for _ in range(rng.randint(2, 4)):
        px = rng.uniform(120.0, max(121.0, width - 125.0))
        py = rng.uniform(120.0, max(121.0, height - 120.0))
        move_path(page, px, py, pacer=pacer, profile=profile, rng=rng, overshoot=False)
        pacer.wait_range(0.08, 0.35, rng=rng)
        moved += 1
    return moved


def scroll_history(page: Any, pacer: BudgetPacer, rng: random.Random) -> int:
    """작은 스크롤 이력 2~3건(내리지 않고 살짝 왕복)."""
    moved = 0
    for _ in range(rng.randint(2, 3)):
        dy = rng.choice([-1, 1]) * rng.randint(40, 140)
        try:
            page.mouse.wheel(0, dy)
        except Exception:  # noqa: BLE001
            break
        pacer.wait_range(0.15, 0.45, rng=rng)
        moved += 1
    return moved


def warmup_searches(page: Any, url_for: Callable[[str], str], *, pacer: BudgetPacer,
                    profile: ProfileConfig, rng: random.Random,
                    queries: tuple[str, ...] | None = None) -> int:
    """세션 초반 웜업 질의(full 티어일 때만 호출). 성공 수를 돌려준다.

    웜업 내비게이션은 별도 탭에서 보내고 곧장 닫는다(챌린지 보존). 탭을 못 열면 0을 반환하고
    호출자는 저비용 티어(모션 웜업)로 넘어간다.
    """
    queries = tuple(queries) if queries else warmup_queries()
    warm_page = None
    try:
        warm_page = page.context.new_page()
    except Exception:  # noqa: BLE001
        warm_page = None
    if warm_page is None:
        LOG.warning("solver warmup skipped: no separate tab available")
        return 0
    done = 0
    try:
        for query in queries:
            remaining_ms = max(1000.0, pacer.remaining() * 500.0)
            try:
                warm_page.goto(url_for(query), wait_until="domcontentloaded",
                               timeout=int(min(30000, remaining_ms)))
                paced_page_wait(warm_page, float(rng.randint(2500, 4500)), pacer)
                done += 1
            except Exception:  # noqa: BLE001
                pass
            gap_lo, gap_hi = profile.warmup_gap
            if not pacer.wait_range(gap_lo, gap_hi, rng=rng):
                break
    finally:
        try:
            warm_page.close()
        except Exception:  # noqa: BLE001
            pass
    return done


def cheap_warmup(page: Any, pacer: BudgetPacer, profile: ProfileConfig, rng: random.Random) -> list[str]:
    """저비용 티어(budget이 full을 감당 못 할 때): 포인터 워밍업+스크롤 이력만."""
    performed: list[str] = []
    if profile.pointer_warmup and pointer_warmup(page, pacer, profile, rng):
        performed.append("pointer")
    if profile.scroll_history and scroll_history(page, pacer, rng):
        performed.append("scroll")
    return performed
