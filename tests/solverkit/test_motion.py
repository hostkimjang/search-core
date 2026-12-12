"""motion 시험 — 속도 곡선·가변 대기·웜업 모션(스텁 페이지, 브라우저 없음)."""
import random

import pytest

from solverkit import motion
from solverkit.host import StubPage
from solverkit.policy import BudgetExceeded, BudgetPacer
from solverkit.profiles import ProfileConfig

B = ProfileConfig()  # 검증된 b 프로파일


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _pacer():
    return BudgetPacer(None, clock=FakeClock(), sleep=lambda s: None)


def test_move_path_baseline_is_two_straight_moves():
    page = StubPage()
    baseline = ProfileConfig(name="a", velocity_curve=False)
    motion.move_path(page, 500, 600, pacer=_pacer(), profile=baseline, rng=random.Random(1))
    assert len(page.mouse.moves) == 2  # 기준선 a: 시작점+도착점 직선 두 걸음
    assert page.mouse.moves[-1] == (500.0, 600.0)


def test_move_path_velocity_curve_produces_curved_steps_near_target():
    page = StubPage()
    motion.move_path(page, 500, 600, pacer=_pacer(), profile=B, rng=random.Random(7))
    moves = page.mouse.moves
    assert len(moves) > 10  # 베지어 궤적+지터
    last_x, last_y = moves[-1]
    assert abs(last_x - 500) < 3.0 and abs(last_y - 600) < 3.0  # 지터(1.2) 안에서의 도착


def test_human_click_sequence_and_dwell_first():
    page = StubPage()
    clock = FakeClock()
    slept = []

    def sleeping(seconds):
        slept.append(seconds)
        clock.advance(seconds)

    pacer = BudgetPacer(None, clock=clock, sleep=sleeping)
    motion.human_click(page, 300, 400, pacer=pacer, profile=B, rng=random.Random(3))
    assert page.mouse.downs == 1 and page.mouse.ups == 1
    assert len(page.mouse.moves) > 5
    assert slept and 0.0 <= slept[0] <= 2.0 + 1e-9  # 첫 행동은 가변 대기(0.8~2.0 클램프)


def test_pointer_warmup_and_scroll_history_counts():
    page = StubPage()
    moved = motion.pointer_warmup(page, _pacer(), B, random.Random(5))
    assert 2 <= moved <= 4
    wheels = motion.scroll_history(page, _pacer(), random.Random(6))
    assert 2 <= wheels <= 3
    assert page.mouse.wheels


def test_warmup_searches_uses_separate_tab_and_closes_it():
    page = StubPage()
    warm_pages = []

    class Ctx:
        def new_page(self):
            fresh = StubPage(url="about:blank")
            warm_pages.append(fresh)
            return fresh

    page.context = Ctx()
    done = motion.warmup_searches(page, lambda q: "https://x/search?q=" + q,
                                  pacer=_pacer(), profile=B, rng=random.Random(2),
                                  queries=("q1", "q2"))
    assert done == 2
    assert len(warm_pages) == 1
    assert warm_pages[0].goto_calls == ["https://x/search?q=q1", "https://x/search?q=q2"]
    assert warm_pages[0].closed  # 챌린지 보존: 웜업 탭은 쓰고 닫는다


def test_warmup_skipped_without_separate_tab():
    page = StubPage()
    page.context = object()  # new_page 없는 컨텍스트
    done = motion.warmup_searches(page, lambda q: "https://x", pacer=_pacer(), profile=B,
                                  rng=random.Random(2), queries=("q1",))
    assert done == 0  # 챌린지 보존이 웜업보다 우선


def test_cheap_warmup_performed_list():
    page = StubPage()
    performed = motion.cheap_warmup(page, _pacer(), B, random.Random(4))
    assert performed and set(performed) <= {"pointer", "scroll"}
    off = ProfileConfig(pointer_warmup=False, scroll_history=False)
    assert motion.cheap_warmup(page, _pacer(), off, random.Random(4)) == []


def test_budget_exhaustion_surfaces_as_budget_exceeded():
    clock = FakeClock(100.0)
    pacer = BudgetPacer(100.0, clock=clock, sleep=lambda s: clock.advance(s))
    with pytest.raises(BudgetExceeded):
        motion.human_click(StubPage(), 10, 10, pacer=pacer, profile=B, rng=random.Random(1))
