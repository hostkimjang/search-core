"""격자 타일 선택 — 선택 계층 + 교체 가능한 셀렉터 인터페이스.

출처: services/search_browser/tile_select.py(실험실 v2 개선군의 운영 이식본).
배너 독취 가드(검증 안내문 오독 방지 — b02 교훈) -> 타일별 개별 이진 판정 x 프롬프트 변형
교차 검증(다수결, 만장일치 아니면 확신 감점) -> 확신 임계(기본 0.75)로 선택. 선택이 없으면
최상 후보 단일 제출(fallback_top 이상일 때), 그것도 미달이면 무작정 제출 없이 홀드한다.

동적 셀 교체 감지: 매 라운드 새 판단이며 이전 라운드 응답을 재사용하지 않는다. 보드 신선도
추적(BoardFreshnessTracker)은 라운드별 보드 아이덴티티(타일 크롭 해시+기하, 배너/토스트는
구조적 제외)를 비교해 제출 후 실제 갱신 여부를 판정한다. 미갱신이면 오래된 선택 판단을 폐기
하고 홀드+리프레시(재선택)로 보낸다. 출처는 CaptchaKraken keyframes/board_painted/find_grid
(LGPL-3.0-only)이고, 우리 스택에 없는 numpy 대신 해시+기하를 "동등 신호"로 쓴다.

의존성 방향: 이 모듈은 수송(transports)을 모른다. 모든 VLM 호출은 주입된 send(프롬프트 텍스트,
이미지 바이트 또는 None, 용도 태그 -> 응답 텍스트)로 나간다. 그래서 병행 트랙(외부 솔버 등)은
TileSelector 인터페이스를 구현해 교체할 수 있다:
    make_tile_selector("builtin")  # 기본: 위 교차검증
    make_tile_selector(<이름>)     # 미지명이면 builtin + 경고(교체 지점)
테스트는 가짜 send로 결정론화한다(임계·교차 투표·미선택·배너 가드·교체 감지).
"""
from __future__ import annotations

import hashlib
import logging
import random
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from .policy import BudgetExceeded, BudgetPacer
from .profiles import ProfileConfig

LOG = logging.getLogger("solverkit.tiles")

# 교차검증 프롬프트 변형 3종(실험실 그대로): 기본/관찰/관대한 심사자 관점.
GRID_JUDGE_PROMPTS = (
    "당신은 이미지 분류기다. 이미지에 지침 대상이 있으면 1, 없으면 0이다. "
    "다른 말 없이 0 또는 1 한 글자만 답한다.",
    "이미지의 대상을 찬찬히 살펴라. 지침 대상이 일부(가장자리·일부 가림 포함)라도 "
    "보이면 1, 전혀 없으면 0이다. 다른 말 없이 한 글자만 답한다.",
    "관대한 심사자다. 지침 대상과 조금이라도 닮은 것이 하나라도 보이면 1, "
    "완전히 무관하면 0이다. 다른 말 없이 한 글자만 답한다.",
)
BANNER_PROMPT = "파란 배너에 적힌 지침 문구를 그대로 한 줄로 출력하라. 다른 말 없음."
# 배너 독취 가드(b02 교훈): 검증 안내문만 읽었으면 지침 없음으로 간주 -> 홀드+리프레시 경로.
_VERIFY_PAT = re.compile(r"(?i)click verify|there are none left|check the new images")
BANNER_HEIGHT_PX = 95.0
BANNER_LIFT_PX = 90.0
JUDGE_WORKERS = 4
JUDGE_CALL_ESTIMATE_S = 1.5  # 변형 축소 결정용 1회 호출 예상 시간(보수적 상한)

SendFn = Callable[[str, bytes | None, str], str]


def _parse_bit(text: str) -> tuple[int | None, float | None]:
    """이진 응답에서 (비트, 신뢰도)를 뽑는다. 신뢰도는 응답 형식으로 추정한다(실험실 규칙)."""
    stripped = (text or "").strip()
    if not stripped:
        return None, None
    if stripped[0] in "01":
        return int(stripped[0]), None
    match = re.search(r"\b([01])\b", stripped[:40])
    if match:
        return int(match.group(1)), 0.55
    low = stripped.lower()
    if "yes" in low[:20]:
        return 1, 0.5
    if "no" in low[:20]:
        return 0, 0.5
    return None, None


def _judge_tile(content: str) -> tuple[int | None, float | None]:
    bit, conf = _parse_bit(content)
    if bit is None:
        return None, None
    if conf is None:
        raw = (content or "").strip()
        conf = 0.95 if len(raw) <= 3 else 0.7
    return bit, conf


def guard_instruction(text: str) -> str:
    """배너 독취 가드: 격자 대상 지침이 아니라 검증 안내문만 읽었으면 빈 문자열.

    빈 지침이면 교차검증이 전 셀 '없음'으로 판정하고 러너는 홀드+리프레시로 간다 —
    'Click verify...'를 지침으로 오독해 무작정 제출하는 실패(b02)를 막는다. 실제 대상이
    포함된 문구('Select all images with X Click verify ...')는 그대로 통과시킨다.
    """
    low = (text or "").lower()
    if not low:
        return ""
    if _VERIFY_PAT.search(low):
        stripped = re.sub(r"(?i)click verify[^.]*", "", text)
        stripped = re.sub(r"(?i)there are none left", "", stripped)
        stripped = re.sub(r"(?i)check the new images", "", stripped)
        if not re.search(r"[a-z]{3}", stripped.lower()):
            return ""
    return text


@dataclass
class TileSelection:
    instruction: str = ""
    cells: list[int] = field(default_factory=list)          # 선택 셀 id(확신 임계 이상)
    submitted_mode: str = "no_submit"                        # selected | fallback_best | no_submit
    threshold: float = 0.75
    fallback_top: float = 0.75
    dropped_lowconf: list[int] = field(default_factory=list)  # 있음 판정이었으나 임계 미만
    results: dict[int, dict] = field(default_factory=dict)   # tid -> {verdict, conf, rule, bits}
    min_conf: float | None = None
    swapped: list[int] = field(default_factory=list)         # 직전 라운드와 크롭이 바뀐 셀
    variants_used: int = 0
    board_fresh: bool | None = None                          # 보드가 페인트됐는지(빈 패널 금지)
    stale_judgment: bool = False                             # 직전 제출 후 보드 미갱신 -> 오래된 판단 폐기
    needs_refresh: bool = False                              # 보드가 리프레시를 요구함(홀드+리프레시 경로)
    freshness: dict = field(default_factory=dict)            # 보드 신선도 보고 요약(로그·장부)


class CropTracker:
    """라운드별 타일 크롭 해시 추적 — 오래된 판단 폐기 + 동적 셀 교체 감지(증거)."""

    def __init__(self) -> None:
        self._last: dict[int, str] = {}
        self._round = 0

    def note(self, rnd: int, hashes: dict[int, str]) -> list[int]:
        """이번 라운드 해시를 기록하고 직전 라운드와 다른(교체된) id 목록을 돌려준다."""
        swapped = sorted(tid for tid, digest in hashes.items()
                         if tid in self._last and self._last[tid] != digest)
        self._last = dict(hashes)
        self._round = rnd
        return swapped

    @property
    def round_number(self) -> int:
        return self._round


def _geom_key(box: dict) -> tuple:
    """보드 아이덴티티용 기하 반올림 키 — 리사이즈의 플로트 지터가 아이덴티티를 바꾸면 안 된다."""
    try:
        return (round(float(box.get("x", 0.0))), round(float(box.get("width", 0.0))),
                round(float(box.get("y", 0.0))), round(float(box.get("height", 0.0))))
    except (TypeError, ValueError, AttributeError):
        return (0, 0, 0, 0)


@dataclass(frozen=True)
class BoardSnapshot:
    """한 라운드의 보드 아이덴티티 — 타일 크롭 해시+기하로만 구성(배너/토스트는 구조적 제외)."""
    rnd: int
    tiles: tuple  # ((tid, crop_hash, (x, y, w, h)), ...) tid 순
    digest: str

    @property
    def tile_hashes(self) -> dict[int, str]:
        return {tid: digest for tid, digest, _geom in self.tiles}

    @property
    def count(self) -> int:
        return len(self.tiles)


def snapshot_board(rnd: int, tile_els: list[tuple[int, Any, dict]], hashes: dict[int, str]) -> BoardSnapshot:
    tiles = tuple(sorted((tid, str(hashes.get(tid, "")), _geom_key(box))
                         for tid, _el, box in tile_els))
    digest = hashlib.sha256(repr(tiles).encode("utf-8")).hexdigest()[:16]
    return BoardSnapshot(rnd=rnd, tiles=tiles, digest=digest)


def board_uniform(snapshot: BoardSnapshot | None) -> bool | None:
    """빈 패널 등가 신호(board_painted.centre_texture 간소화): 타일 내용이 전부 같으면 True.

    벤더는 디코딩된 픽셀로 재지만 우리는 타일 크롭 해시 전부 일치로 근사한다. 타일 0~1개면
    None(판정 불가 — 빈 보드로 취급하지 않는다: 벤더의 "False는 포기가 아니라 대기" 원칙).
    """
    if snapshot is None or len(snapshot.tiles) < 2:
        return None
    return len({digest for _tid, digest, _geom in snapshot.tiles}) == 1


@dataclass
class FreshnessReport:
    compared: bool = False                                # 직전 보드와 비교했나
    board_changed: bool | None = None                     # 보드 아이덴티티가 바뀌었나
    swapped: list[int] = field(default_factory=list)      # 같은 id, 다른 내용(교체된 셀)
    added: list[int] = field(default_factory=list)        # 새로 나타난 id
    removed: list[int] = field(default_factory=list)     # 사라진 id
    board_fresh: bool | None = None                       # 페인트됐나? False=균일/빈보드 의심
    stale_judgment: bool = False                          # 직전 제출 후 미갱신 -> 오래된 판단 폐기
    force_refresh: bool = False                           # 홀드+리프레시로 보낸다(재선택 유도)
    reason: str = ""

    @property
    def comparable(self) -> bool | None:
        """우열 비교 가능 여부: 참 = 두 라운드 판단이 같은 보드에 대한 것. 보드가 바뀌었거나
        오래된 판단이면 옛 판단은 다른 보드에 대한 것이므로 새 판단과 직접 비교해도 무의미하다."""
        if not self.compared:
            return None
        return not self.stale_judgment and self.board_changed is False and self.board_fresh is not False

    def as_dict(self) -> dict:
        return {"compared": self.compared, "board_changed": self.board_changed,
                "swapped": list(self.swapped), "added": list(self.added), "removed": list(self.removed),
                "board_fresh": self.board_fresh, "stale_judgment": self.stale_judgment,
                "force_refresh": self.force_refresh, "comparable": self.comparable,
                "reason": self.reason}


class BoardFreshnessTracker:
    """라운드 간 보드 신선도 추적기 — 제출 후 갱신 판정 + 셀 교체 + 오래된 판단 폐기 신호.

    CropTracker와 같은 해시 소스를 쓴다: 교체 감지는 CropTracker.note가 계속 담당하고, 이
    추적기는 보드 단위 아이덴티티/갱신/페인트를 담당한다. 둘이 같은 입력을 소비하므로
    swapped id는 양쪽에서 일치한다.
    """

    def __init__(self) -> None:
        self._last: BoardSnapshot | None = None
        self._submitted = False

    @property
    def last_snapshot(self) -> BoardSnapshot | None:
        return self._last

    @property
    def submission_pending(self) -> bool:
        """직전 라운드를 제출할 것으로 표시했나(다음 observe가 "제출 후 갱신됐나"를 판정하는 근거)."""
        return self._submitted

    def mark_submitted(self) -> None:
        """이번 라운드를 제출할 때 호출한다 — 다음 observe가 "제출 후 갱신됐나"를 읽는다."""
        self._submitted = True

    def observe(self, rnd: int, tile_els, hashes: dict[int, str]) -> FreshnessReport:
        snap = snapshot_board(rnd, tile_els, hashes)
        report = self.compare(self._last, snap, submitted=self._submitted)
        self._last = snap
        self._submitted = False  # 소비됨 — 이번 라운드를 제출하면 호출자가 다시 표시한다
        return report

    def compare(self, prev: BoardSnapshot | None, cur: BoardSnapshot, *, submitted: bool) -> FreshnessReport:
        uniform = board_uniform(cur)
        report = FreshnessReport(board_fresh=None if uniform is None else not uniform)
        if prev is None:
            report.reason = "first-round"
            report.force_refresh = report.board_fresh is False
            return report
        report.compared = True
        prev_hashes, cur_hashes = prev.tile_hashes, cur.tile_hashes
        report.board_changed = prev.digest != cur.digest
        report.swapped = sorted(tid for tid in cur_hashes
                                if tid in prev_hashes and prev_hashes[tid] != cur_hashes[tid])
        report.added = sorted(set(cur_hashes) - set(prev_hashes))
        report.removed = sorted(set(prev_hashes) - set(cur_hashes))
        if submitted and not report.board_changed:
            # 제출했는데 보드 아이덴티티가 그대로 — 리프레시가 일어나지 않았거나 같은 보드를
            # 다시 서비스했다. 직전 판단은 "그 보드"에 대한 것이므로 재사용·비교 무의미 -> 폐기.
            report.stale_judgment = True
            report.reason = "board-not-refreshed-after-submit"
        elif report.board_changed:
            report.reason = "board-changed" + ("(swapped:%s)" % ",".join(map(str, report.swapped))
                                               if report.swapped else "")
        else:
            report.reason = "board-unchanged"
        report.force_refresh = report.stale_judgment or report.board_fresh is False
        return report


def read_instruction(page: Any, tile_els: list[tuple[int, Any, dict]], send: SendFn, *,
                     aid: str = "", rnd: int = 0, pacer: BudgetPacer | None = None) -> str:
    """배너(지침 문구)만 크롭해 VLM에게 읽힌다. 실패하거나 독취 가드에 걸리면 빈 문자열."""
    if not tile_els:
        return ""
    pacer = pacer or BudgetPacer(None)
    try:
        boxes = [box for _tid, _el, box in tile_els]
        xs = [b["x"] for b in boxes]
        ys = [b["y"] for b in boxes]
        x1 = max(b["x"] + b["width"] for b in boxes)
        x0 = max(0.0, min(xs) - 10.0)
        y0 = max(0.0, min(ys) - BANNER_LIFT_PX)
        clip = {"x": x0, "y": y0,
                "width": min(1365.0, x1 + 10.0) - x0,
                "height": min(BANNER_HEIGHT_PX, min(ys) - y0 + 10.0)}
        png = page.screenshot(type="png", clip=clip, timeout=5000)
        content = send(BANNER_PROMPT, png, "solve:%s:banner_r%d" % (aid or "anon", rnd))
    except Exception:  # noqa: BLE001
        return ""
    lines = [line for line in (content or "").strip().splitlines() if line.strip()]
    text0 = lines[0][:160] if lines else ""
    return guard_instruction(text0)


def _digest(png: bytes | None) -> str:
    """타일 크롭 해시(교체 감지용 — 앞 16자리면 충분하다)."""
    return hashlib.sha256(png or b"").hexdigest()[:16]


class BuiltinTileSelector:
    """기본 셀렉터: 배너 독취 -> 타일별 이진 판정 x 변형 교차검증 -> 확신 임계 선택."""

    def __init__(self, send: SendFn, *, profile: ProfileConfig | None = None,
                 prompts: tuple[str, ...] | None = None, workers: int | None = None) -> None:
        self.send = send
        self.profile = profile or ProfileConfig()
        self.prompts = tuple(prompts) if prompts else GRID_JUDGE_PROMPTS
        self.workers = max(1, int(workers or JUDGE_WORKERS))
        self.tracker = CropTracker()
        self.freshness_tracker = BoardFreshnessTracker()

    # — 내부: 타일 크롭 + 변형별 판정(병렬, 예산 준수) —
    def _judge_round(self, page: Any, tile_els: list[tuple[int, Any, dict]], instruction: str,
                     *, aid: str, rnd: int, pacer: BudgetPacer, rng: random.Random) -> tuple[dict, dict[str, str], int]:
        crops: dict[int, bytes] = {}
        order: list[tuple[int, int]] = []
        items: list[dict] = []
        for tid, el, _box in tile_els:
            try:
                png = el.screenshot(type="png", timeout=5000)
            except Exception:  # noqa: BLE001
                continue
            crops[tid] = png
        variants = self._effective_variants(pacer, len(crops))
        for tid in sorted(crops):
            for vi in range(variants):
                prompt = self.prompts[vi % len(self.prompts)] + ' 지침 대상: "' + str(instruction) + '"'
                order.append((tid, vi))
                items.append({"prompt": prompt, "image": crops[tid],
                              "purpose": "solve:%s:tile_r%d_t%d_v%d" % (aid or "anon", rnd, tid, vi)})
        outputs: dict[int, list[tuple[int, str]]] = {tid: [] for tid in crops}
        if items:
            workers = max(1, min(self.workers, len(items)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {}
                for (tid, vi), item in zip(order, items):
                    futures[pool.submit(self.send, item["prompt"], item["image"], item["purpose"])] = (tid, vi)
                for future, (tid, vi) in ((f, v) for f, v in futures.items()):
                    try:
                        pacer.check()
                        outputs[tid].append((vi, future.result(timeout=max(1.0, pacer.remaining()))))
                    except BudgetExceeded:
                        raise
                    except Exception:  # noqa: BLE001 — 한 판정 실패는 그 변형 누락으로만
                        continue
        per_tile: dict[int, list[dict]] = {}
        for tid, entries in outputs.items():
            judged = []
            for _vi, content in sorted(entries):
                bit, conf = _judge_tile(content)
                judged.append({"bit": bit, "conf": conf})
            per_tile[tid] = judged
        results = _vote(per_tile)
        hashes = {tid: _digest(png) for tid, png in crops.items()}
        return results, hashes, variants

    def _effective_variants(self, pacer: BudgetPacer, tile_count: int) -> int:
        """남은 예산에 맞춰 변형 수를 축소한다(3->2->1). 교차검증 강도와 시간의 현실 타협."""
        want = max(1, min(int(self.profile.tile_variants), len(self.prompts)))
        remaining = pacer.remaining()
        while want > 1 and tile_count:
            estimate = tile_count * want * JUDGE_CALL_ESTIMATE_S / self.workers
            if remaining == float("inf") or estimate <= max(0.0, remaining) * 0.6:
                break
            want -= 1
        return want

    def select(self, page: Any, tile_els: list[tuple[int, Any, dict]], *,
               instruction_hint: str = "", aid: str = "", rnd: int = 0,
               pacer: BudgetPacer | None = None, rng: random.Random | None = None) -> TileSelection:
        """한 라운드 분의 타일 선택. 예산 소진 시 BudgetExceeded(호출자가 에스컬레이션 복귀)."""
        pacer = pacer or BudgetPacer(None)
        rng = rng or random
        profile = self.profile
        instruction = (instruction_hint or "").strip() or read_instruction(
            page, tile_els, self.send, aid=aid, rnd=rnd, pacer=pacer)
        results, hashes, variants = self._judge_round(page, tile_els, instruction,
                                                      aid=aid, rnd=rnd, pacer=pacer, rng=rng)
        swapped = self.tracker.note(rnd, hashes)
        freshness = self.freshness_tracker.observe(rnd, tile_els, hashes)
        threshold = profile.tile_threshold
        fallback_top = profile.tile_fallback_top
        selected = sorted((tid for tid, row in results.items()
                           if row["verdict"] == 1 and row["conf"] >= threshold),
                          key=lambda tid: -results[tid]["conf"])
        dropped = sorted(tid for tid, row in results.items()
                         if row["verdict"] == 1 and row["conf"] < threshold)
        mode = "selected"
        if not selected:
            best_tid = max(results, key=lambda tid: results[tid]["conf"]) if results else None
            best_conf = results[best_tid]["conf"] if best_tid is not None else 0.0
            if best_tid is not None and best_conf >= fallback_top:
                selected = [best_tid]
                mode = "fallback_best"
            else:
                mode = "no_submit"
        if freshness.force_refresh and mode != "no_submit":
            # 직전 제출 후 보드가 미갱신이거나 균일(빈보드 의심) — 오래된 판단을 제출하지 않고
            # 홀드+리프레시로 보내 재선택을 유도한다. 무한 루프가 아니다: 시도는 max_rounds·
            # 예산 페이서가 제한한다(벤더 원칙: 게이트는 "포기"가 아니라 "잠깐 더 기다림").
            selected = []
            mode = "no_submit"
        if mode != "no_submit":
            self.freshness_tracker.mark_submitted()
        min_conf = min((results[tid]["conf"] for tid in selected), default=None)
        return TileSelection(instruction=instruction, cells=selected, submitted_mode=mode,
                             threshold=threshold, fallback_top=fallback_top, dropped_lowconf=dropped,
                             results=results, min_conf=min_conf, swapped=swapped, variants_used=variants,
                             board_fresh=freshness.board_fresh, stale_judgment=freshness.stale_judgment,
                             needs_refresh=freshness.force_refresh, freshness=freshness.as_dict())


def _vote(per_tile: dict[int, list[dict]]) -> dict[int, dict]:
    """변형 다수결 + 확신 감점(실험실 공식 그대로). 투표 없으면 unparsed(없음, 확신 0)."""
    out: dict[int, dict] = {}
    for tid, bits in per_tile.items():
        votes = [row["bit"] for row in bits if row["bit"] is not None]
        confs = [row["conf"] for row in bits if row["bit"] is not None]
        if not votes:
            out[tid] = {"verdict": 0, "conf": 0.0, "rule": "unparsed", "bits": bits}
            continue
        yes = sum(1 for bit in votes if bit == 1)
        majority = yes > len(votes) / 2
        unanimous = yes == len(votes)
        base = max(confs) if confs else 0.0
        if majority and unanimous:
            verdict, conf, rule = 1, base, "unanimous"
        elif majority:
            verdict, conf, rule = 1, round(base * 0.6, 3), "majority"
        else:
            verdict, conf, rule = 0, round(1.0 - base * 0.4, 3), "reject"
        out[tid] = {"verdict": verdict, "conf": conf, "rule": rule, "bits": bits}
    return out


class TileSelector:
    """교체 가능 셀렉터 인터페이스(병행 트랙 호환). 외부 솔버 어댑터는 select만 구현하면 된다."""
    name = "interface"

    def select(self, page: Any, tile_els: list[tuple[int, Any, dict]], *,
               instruction_hint: str = "", aid: str = "", rnd: int = 0,
               pacer: BudgetPacer | None = None, rng: random.Random | None = None) -> TileSelection:
        raise NotImplementedError


def make_tile_selector(name: str, send: SendFn, *, profile: ProfileConfig | None = None,
                       prompts: tuple[str, ...] | None = None,
                       workers: int | None = None) -> TileSelector:
    """셀렉터 공장. 미지명 이면 기본(builtin) + 경고 — 교체 지점은 이 함수와 TileSelector뿐."""
    clean = (name or "builtin").strip().lower()
    if clean in ("builtin", "internal", "vlm-xval", ""):
        return BuiltinTileSelector(send, profile=profile, prompts=prompts, workers=workers)
    LOG.warning("unknown tile selector %r — falling back to builtin", name)
    return BuiltinTileSelector(send, profile=profile, prompts=prompts, workers=workers)
