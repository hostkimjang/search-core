"""tiles 시험 — 교차검증·임계·배너 가드·신선도·교체 감지(가짜 send, 브라우저 없음)."""
import random
import re

import pytest

from solverkit.actions import TILE_SEL
from solverkit.host import StubElement, StubFrame, StubPage
from solverkit.policy import BudgetPacer
from solverkit.profiles import ProfileConfig
from solverkit.tiles import (BuiltinTileSelector, CropTracker, FreshnessReport, TileSelection,
                             TileSelector, guard_instruction, make_tile_selector, snapshot_board,
                             _judge_tile, _parse_bit, _vote)


class FakeClock:
    def __init__(self, start=0.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _tile_page(tids, png_for=None):
    elements = []
    for tid in tids:
        png = (png_for or (lambda t: ("png-%d" % t).encode()))(tid)
        elements.append(StubElement(box={"x": 100 + tid * 60, "y": 200, "width": 50, "height": 50},
                                    png=png, attributes={"id": str(tid)}))
    frame = StubFrame(url="https://www.google.com/recaptcha/api2/bframe",
                      elements={TILE_SEL: elements})
    page = StubPage(frames=[frame])
    from solverkit.actions import find_tile_elements
    return page, find_tile_elements(page)


def _scripted_send(votes, banner_text=None, seen=None):
    """purpose의 _t<tid>_v<vi> 접미사로 변형별 비트를 고른다. 배너 purpose면 배너 텍스트."""
    def send(prompt, image, purpose):
        if seen is not None:
            seen.append((prompt, purpose, image))
        if ":banner_r" in purpose:
            return banner_text if banner_text is not None else "0"
        match = re.search(r"_t(\d+)_v(\d+)$", purpose)
        if not match:
            return "0"
        tid, variant = int(match.group(1)), int(match.group(2))
        bits = votes.get(tid, [])
        return str(bits[variant]) if variant < len(bits) else "0"

    return send


def test_guard_instruction_drops_verify_only_banner():
    assert guard_instruction("Click verify once there are none left.") == ""
    assert guard_instruction("check the new images") == ""
    assert guard_instruction("") == ""
    kept = "Select all images with a bus Click verify once there are none left."
    assert guard_instruction(kept) == kept  # 실제 지침이 섞이면 통과


def test_parse_bit_and_judge_tile_rules():
    assert _parse_bit("1") == (1, None)
    assert _parse_bit(" answer: 0") == (0, 0.55)
    assert _parse_bit("yes") == (1, 0.5)
    assert _parse_bit("maybe") == (None, None)
    assert _parse_bit("") == (None, None)
    assert _judge_tile("1") == (1, 0.95)          # 짧은 응답은 높은 확신
    assert _judge_tile("1 입니다") == (1, 0.7)     # 긴 응답은 감점
    assert _judge_tile("노답") == (None, None)


def test_vote_rules_unanimous_majority_reject_unparsed():
    per_tile = {
        0: [{"bit": 1, "conf": 0.95}] * 3,
        1: [{"bit": 1, "conf": 0.95}, {"bit": 1, "conf": 0.95}, {"bit": 0, "conf": 0.95}],
        2: [{"bit": 0, "conf": 0.95}] * 3,
        3: [{"bit": None, "conf": None}],
    }
    out = _vote(per_tile)
    assert out[0]["rule"] == "unanimous" and out[0]["verdict"] == 1 and out[0]["conf"] == 0.95
    assert out[1]["rule"] == "majority" and out[1]["verdict"] == 1 and out[1]["conf"] == pytest.approx(0.57)
    assert out[2]["rule"] == "reject" and out[2]["verdict"] == 0
    assert out[3]["rule"] == "unparsed" and out[3]["conf"] == 0.0


def test_select_threshold_and_fallback_and_hold():
    page, tiles = _tile_page([0, 1, 2])
    votes = {0: ["1", "1", "1"], 1: ["1", "1", "0"], 2: ["0", "0", "0"]}
    selector = BuiltinTileSelector(_scripted_send(votes), profile=ProfileConfig())
    sel = selector.select(page, tiles, instruction_hint="bus", aid="a1", rnd=1,
                          pacer=BudgetPacer(None, clock=FakeClock()), rng=random.Random(0))
    assert sel.submitted_mode == "selected" and sel.cells == [0]
    assert sel.dropped_lowconf == [1]              # 다수결 감점(0.57)이 임계(0.75) 미만
    assert sel.min_conf == 0.95

    # 임계 0.9 / 폴백 0.5: 다수결 후보(0.57)는 임계 미달이나 폴백 이상 -> 최상 후보 단일 제출.
    # (거부 확정(conf 0.62)이 다수결 감점(0.57)보다 커질 수 있으므로 폴백 경로는 단일 타일로 고립 검증.)
    single_page, single_tiles = _tile_page([0])
    loose = BuiltinTileSelector(_scripted_send({0: ["1", "1", "0"]}),
                                profile=ProfileConfig(tile_threshold=0.9, tile_fallback_top=0.5))
    sel2 = loose.select(single_page, single_tiles, instruction_hint="bus", aid="a1", rnd=2,
                        pacer=BudgetPacer(None, clock=FakeClock()), rng=random.Random(0))
    assert sel2.submitted_mode == "fallback_best" and sel2.cells == [0]

    # 전부 미해석 -> 제출 없이 홀드
    hold = BuiltinTileSelector(_scripted_send({}), profile=ProfileConfig())
    sel3 = hold.select(page, tiles, instruction_hint="bus", aid="a1", rnd=3,
                       pacer=BudgetPacer(None, clock=FakeClock()), rng=random.Random(0))
    assert sel3.submitted_mode == "no_submit" and sel3.cells == []


def test_banner_read_through_guard_and_prompt():
    page, tiles = _tile_page([0])
    seen = []
    votes = {0: ["1", "1", "1"]}
    send = _scripted_send(votes, banner_text="Select all images with a bus", seen=seen)
    selector = BuiltinTileSelector(send, profile=ProfileConfig())
    sel = selector.select(page, tiles, instruction_hint="", aid="a1", rnd=1,
                          pacer=BudgetPacer(None, clock=FakeClock()), rng=random.Random(0))
    assert sel.instruction == "Select all images with a bus"
    tile_prompts = [prompt for prompt, purpose, _img in seen if ":tile_" in purpose]
    assert tile_prompts and all("지침 대상: \"Select all images with a bus\"" in p for p in tile_prompts)

    # 독취 가드: 검증 안내문만 읽었으면 지침 없음 -> 전 셀 없음 판정 + 홀드
    # (빈 지침 앞 실제 모델 응답은 전 셀 '0' — 그 결과를 모의한 투표)
    seen2 = []
    send2 = _scripted_send({0: ["0", "0", "0"]}, banner_text="Click verify once there are none left.", seen=seen2)
    selector2 = BuiltinTileSelector(send2, profile=ProfileConfig())
    sel2 = selector2.select(page, tiles, instruction_hint="", aid="a1", rnd=2,
                            pacer=BudgetPacer(None, clock=FakeClock()), rng=random.Random(0))
    assert sel2.instruction == ""
    assert sel2.submitted_mode == "no_submit"


def test_freshness_stale_judgment_after_unrefreshed_submit():
    page, tiles = _tile_page([0, 1])
    votes = {0: ["1", "1", "1"], 1: ["0", "0", "0"]}
    selector = BuiltinTileSelector(_scripted_send(votes), profile=ProfileConfig())
    pacer = BudgetPacer(None, clock=FakeClock())
    first = selector.select(page, tiles, instruction_hint="bus", aid="a1", rnd=1, pacer=pacer,
                            rng=random.Random(0))
    assert first.submitted_mode == "selected" and first.stale_judgment is False
    # 같은 보드(크롭 해시 동일) 재서비스 + 직전 제출 표시 -> 오래된 판단 폐기 + 홀드+리프레시
    second = selector.select(page, tiles, instruction_hint="bus", aid="a1", rnd=2, pacer=pacer,
                             rng=random.Random(0))
    assert second.stale_judgment is True
    assert second.needs_refresh is True
    assert second.submitted_mode == "no_submit" and second.cells == []


def test_swapped_tile_detection_across_rounds():
    page, tiles = _tile_page([0, 1])
    votes = {0: ["1", "1", "1"], 1: ["1", "1", "1"]}
    selector = BuiltinTileSelector(_scripted_send(votes), profile=ProfileConfig())
    pacer = BudgetPacer(None, clock=FakeClock())
    selector.select(page, tiles, instruction_hint="bus", aid="a1", rnd=1, pacer=pacer,
                    rng=random.Random(0))
    # 라운드 2에서 1번 타일 내용만 교체(같은 기하, 다른 크롭)
    for tid, element, _box in tiles:
        if tid == 1:
            element._png = b"png-changed"
    second = selector.select(page, tiles, instruction_hint="bus", aid="a1", rnd=2, pacer=pacer,
                             rng=random.Random(0))
    assert second.swapped == [1]
    assert second.freshness["board_changed"] is True


def test_variant_reduction_under_tight_budget():
    page, tiles = _tile_page(list(range(9)))
    votes = {tid: ["1", "1", "1"] for tid in range(9)}
    selector = BuiltinTileSelector(_scripted_send(votes), profile=ProfileConfig())
    clock = FakeClock(0.0)
    pacer = BudgetPacer(0.5, clock=clock)  # 잔여 0.5초 — 3변형 교차검증을 감당 못 함
    sel = selector.select(page, tiles, instruction_hint="bus", aid="a1", rnd=1, pacer=pacer,
                          rng=random.Random(0))
    assert sel.variants_used == 1  # 3->2->1 축소
    assert sel.submitted_mode in ("selected", "fallback_best")


def test_make_tile_selector_factory_and_interface():
    send = _scripted_send({})
    builtin = make_tile_selector("builtin", send)
    assert isinstance(builtin, BuiltinTileSelector)
    unknown = make_tile_selector("external-solver", send)
    assert isinstance(unknown, BuiltinTileSelector)  # 미지명 = builtin + 경고(교체 지점)
    interface = TileSelector()
    with pytest.raises(NotImplementedError):
        interface.select(StubPage(), [])


def test_tracker_and_snapshot_helpers():
    tracker = CropTracker()
    assert tracker.note(1, {0: "aaa"}) == []
    assert tracker.note(2, {0: "aaa", 1: "bbb"}) == []
    assert tracker.note(3, {0: "zzz", 1: "bbb"}) == [0]
    assert tracker.round_number == 3
    els = [(0, None, {"x": 0.0, "y": 0.0, "width": 10.0, "height": 10.0})]
    snap = snapshot_board(1, els, {0: "h"})
    assert snap.count == 1 and snap.tile_hashes == {0: "h"}
    report = FreshnessReport(compared=True, board_changed=False)
    assert report.comparable is True
