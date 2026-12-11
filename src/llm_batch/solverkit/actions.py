"""유형별 행동(체크박스 위치 체인·격자 제출·문구 입력) + 벤더 판정 읽기.

출처: services/search_browser/actor.py(행동 함수·셀렉터 표)와 그 안의 증분 3 블록
(벤더 판정 read_verdict/VerdictWatcher, 체크박스 픽셀 폴백 체인). 벤더 파생 로직의 원저작은
CaptchaKraken(LGPL-3.0-only)이며 임계값·매핑 규칙을 그대로 보존한다(NOTICE.md 참조).

체크박스 위치 우선순위 체인: DOM 앵커 -> 구조 후보+픽셀 검증 -> 클립 픽셀 스캔 -> VLM 상대
좌표(호출자 몫). 소문자 문자열은 행동 태그(checkbox_click:<source>)에 실려 근거가 된다.
벤더 판정: 제출 라운드별 accepted/rejected/blocked(429)를 페이지 네트워크에서 읽어온다.
읽을 답을 주지 않는 벤더는 DOM 신호로 판단한다(벤더 규칙). 제한(429) 관측 시
VendorLimitedError(BudgetExceeded 서브클래스)를 올려 무한 재시도를 막는다.
"""
from __future__ import annotations

import json
import logging
import random
from typing import Any

from .motion import get_viewport, human_click, paced_page_wait, rel_center
from .pixels import (CROP_DECODE_MAX_PIXELS, MAX_ASPECT, MIN_SIDE_PX, crop_is_tick_box,
                     find_checkbox_in_pixels, png_to_rgb)
from .policy import BudgetExceeded, BudgetPacer
from .profiles import ProfileConfig

LOG = logging.getLogger("solverkit.actions")

# 셀렉터 표(호스트가 다른 챌린지 위젯을 쓰면 이 상수 사본을 확장한다).
TILE_SEL = "td.rc-imageselect-tile"
SUBMIT_SELECTORS = "#recaptcha-verify-button, button[id*='verify'], input[type='submit']"
REFRESH_SEL = "#recaptcha-refresh-btn, [class*=refresh], [aria-label*=Refresh]"
CHECKBOX_SELECTOR = "#recaptcha-anchor"
INPUT_SELECTORS = "input[type=text], input:not([type])"
MIN_TILE_PX = 40.0
STRUCTURAL_QUERY = "div, span, input, label, img, canvas"
CANDIDATE_MAX_SIDE_PX = 96   # 2x 위젯 체크박스(<=64px) 여유
CANDIDATE_SCAN_LIMIT = 400   # bounding_box 호출 상한(수천 요소 페이지 보호)


def recaptcha_frame(page: Any):
    for frame in getattr(page, "frames", []) or []:
        try:
            url = frame.url or ""
        except Exception:  # noqa: BLE001
            url = ""
        if "recaptcha" in url or ("google.com" in url and "iframe" in url):
            return frame
    return None


def _bounding(el: Any) -> dict | None:
    try:
        return el.bounding_box()
    except Exception:  # noqa: BLE001
        return None


def _checkbox_box_dom(page: Any) -> tuple[float, float] | None:
    """리캡차 체크박스(#recaptcha-anchor) 화면 좌표 중심점. 없으면 None(DOM 앵커 우선 근거)."""
    frame = recaptcha_frame(page)
    if frame is None:
        return None
    try:
        el = frame.query_selector(CHECKBOX_SELECTOR)
    except Exception:  # noqa: BLE001
        el = None
    if el is None:
        return None
    box = _bounding(el)
    if not box or not box.get("width") or not box.get("height"):
        return None
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def find_tile_elements(page: Any) -> list[tuple[int, Any, dict]]:
    """타일 요소(handle)와 bounding box를 id 순으로 반환한다(요소 스크린샷·중심 클릭용)."""
    best: list[tuple[int, Any, dict]] = []
    for frame in getattr(page, "frames", []) or []:
        try:
            tds = frame.query_selector_all(TILE_SEL)
        except Exception:  # noqa: BLE001
            continue
        got: list[tuple[int, Any, dict]] = []
        for td in tds:
            try:
                tid = td.get_attribute("id") or ""
            except Exception:  # noqa: BLE001
                continue
            box = _bounding(td)
            if tid.isdigit() and box and box.get("width", 0) > MIN_TILE_PX and box.get("height", 0) > MIN_TILE_PX:
                got.append((int(tid), td, box))
        if len(got) > len(best):
            best = sorted(got, key=lambda item: item[0])
    return best


def find_tiles(page: Any) -> list[tuple[int, float, float, dict]]:
    """격자 타일 중심점 목록(id=행렬 번호). 기하-only 경로(요소 핸들 불필요)에서 쓴다."""
    return [(tid, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, box)
            for tid, _el, box in find_tile_elements(page)]


def submit_via_dom(page: Any) -> bool:
    for frame in getattr(page, "frames", []) or []:
        btn = frame.query_selector(SUBMIT_SELECTORS)
        if btn is not None:
            try:
                btn.click(timeout=2000)
                return True
            except Exception:  # noqa: BLE001
                pass
    return False


def refresh_via_dom(page: Any) -> bool:
    """격자 리프레시 버튼(DOM). 홀드 경로(선택 없음)에서 새 챌린지로 갱신할 때 쓴다."""
    for frame in getattr(page, "frames", []) or []:
        btn = frame.query_selector(REFRESH_SEL)
        if btn is not None:
            try:
                btn.click(timeout=2000)
                return True
            except Exception:  # noqa: BLE001
                pass
    return False


# ——— 벤더 결과 판정 읽기(원본: CaptchaKraken verdicts.py, LGPL-3.0-only) ———
VERDICT_ACCEPTED = "accepted"
VERDICT_REJECTED = "rejected"
VERDICT_NEW_CHALLENGE = "new-challenge"
VERDICT_BLOCKED = "blocked"  # 429류 — 오답이 아니라 서비스 거부
_VERDICT_DECISIVE = (VERDICT_ACCEPTED, VERDICT_REJECTED)
_TOO_MANY_REQUESTS = 429
_USERVERIFY_MARKERS = ("/recaptcha/api2/userverify", "/recaptcha/enterprise/userverify")
_RELOAD_MARKERS = ("/recaptcha/api2/reload", "/recaptcha/enterprise/reload")
_RATE_LIMIT_URL_HINTS = ("/recaptcha/",)

SUBMISSION_VERDICT_TIMEOUT_S = 2.0
VERDICT_POLL_S = 0.15


class VendorLimitedError(BudgetExceeded):
    """제출 후 벤더측 제한(429류) 관측 — 더 시도해도 헛수고니 에스컬레이션으로 복귀.

    BudgetExceeded 서브클래스라서 기존 에스컬레이션 계약(호출자가 잡아 PENDING 복귀)을 그대로
    재사용한다 — 파일 경계 안에서 "에스컬레이션 결정에 반영"을 달성한다.
    """


def _json_or_none(body: str) -> Any:
    try:
        return json.loads(body or "")
    except (ValueError, TypeError):
        return None


def read_verdict(url: str, status: int, body: str = "") -> str | None:
    """응답 하나를 벤더 판정 신호로 매핑한다(None = 읽을 신호 없음). 순수 함수 — 시험이 직접 구동한다.

    매핑: 429+캡처 URL -> blocked; userverify 본문 ["uvresp", token, 1, …] -> accepted /
    […, 0, …] -> rejected(XSSI )]}' 접두 허용); reload URL -> new-challenge(URL이 곧 신호);
    일반 JSON {"pass": bool}·{"data":{"result":bool}} -> accepted/rejected.
    그 외는 None(신호 없음 — 호출자는 기존 판단 유지).
    """
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        return None
    url = url or ""
    if status_code == _TOO_MANY_REQUESTS:
        return VERDICT_BLOCKED if any(hint in url for hint in _RATE_LIMIT_URL_HINTS) else None
    if any(marker in url for marker in _RELOAD_MARKERS):
        return VERDICT_NEW_CHALLENGE
    if any(marker in url for marker in _USERVERIFY_MARKERS):
        text_body = (body or "").strip()
        payload = text_body.split("\n", 1)[1] if text_body.startswith(")]}'") and "\n" in text_body else text_body
        arr = _json_or_none(payload)
        if isinstance(arr, list) and len(arr) >= 3 and arr[0] == "uvresp" and type(arr[2]) is int:
            return {1: VERDICT_ACCEPTED, 0: VERDICT_REJECTED}.get(arr[2])
        return None
    data = _json_or_none(body)  # 일반 형태(hCaptcha식 pass/성공) — 관대한 읽기
    if isinstance(data, dict):
        passed = data.get("pass")
        if isinstance(passed, bool):
            return VERDICT_ACCEPTED if passed else VERDICT_REJECTED
        inner = data.get("data")
        if isinstance(inner, dict) and isinstance(inner.get("result"), bool):
            return VERDICT_ACCEPTED if inner["result"] else VERDICT_REJECTED
    return None


def _response_body(response: Any) -> str:
    for name in ("text", "body"):
        fn = getattr(response, name, None)
        if not callable(fn):
            continue
        try:
            value = fn()
        except Exception:  # noqa: BLE001 — 본문 읽기 실패는 신호 없음으로
            continue
        if isinstance(value, bytes):
            return value.decode("utf-8", "replace")
        if isinstance(value, str):
            return value
    return ""


class VerdictWatcher:
    """벤더 VerdictLog 최소판 — 페이지 응답에서 리캡차 판정 신호를 모아 준다.

    .on이 없는 페이지(시험 스텁, 일부 브라우저 래퍼)는 아무것도 기록하지 않는다(listening
    False) — 호출자는 기존대로 DOM/통과 검증으로 판단한다(벤더: "응답 관찰은 선택 사항").
    """

    def __init__(self, page: Any) -> None:
        self.verdicts: list[tuple[str, str]] = []  # (판정, URL) 수집 순서
        self.exchanges = 0
        self._page = page
        self._handler = self._on_response
        self._attached = False
        on = getattr(page, "on", None)
        if callable(on):
            try:
                on("response", self._handler)
                self._attached = True
            except Exception:  # noqa: BLE001
                self._attached = False

    def _on_response(self, response: Any) -> None:
        try:
            url = str(getattr(response, "url", "") or "")
            status = int(getattr(response, "status", 0) or 0)
        except Exception:  # noqa: BLE001
            return
        watched = any(marker in url for marker in _USERVERIFY_MARKERS + _RELOAD_MARKERS)
        if not watched and status != _TOO_MANY_REQUESTS:
            return
        body = _response_body(response) if watched else ""
        self.exchanges += 1
        verdict = read_verdict(url, status, body)
        if verdict is not None:
            self.verdicts.append((verdict, url))

    @property
    def listening(self) -> bool:
        return self._attached

    def decisive(self) -> str | None:
        """이번 라운드의 결말 — 가장 최근의 accepted/rejected."""
        for verdict, _url in reversed(self.verdicts):
            if verdict in _VERDICT_DECISIVE:
                return verdict
        return None

    def blocked(self) -> bool:
        return any(verdict == VERDICT_BLOCKED for verdict, _url in self.verdicts)

    def close(self) -> None:
        if not self._attached:
            return
        self._attached = False
        for name in ("remove_listener", "off"):
            detach = getattr(self._page, name, None)
            if callable(detach):
                try:
                    detach("response", self._handler)
                except Exception:  # noqa: BLE001
                    pass
                break


def _with_submission_verdict(page: Any, pacer: BudgetPacer, base_tag: str) -> str:
    """제출 직후 예산 안에서 벤더 판정 신호를 수집한다.

    제한(429) 관측 -> VendorLimitedError(에스컬레이션). accepted/rejected 관측 -> 태그에
    "+verdict=<신호>"를 붙여 로그·장부에 남긴다(통과/에스컬레이션 판단 자체는 통과 검증이
    담당). .on 미지원 페이지는 즉시 base_tag(동작 불변). 예산 소진 시 BudgetExceeded가
    그대로 올라간다(에스컬레이션 — 같은 귀결).
    """
    watcher = VerdictWatcher(page)
    if not watcher.listening:
        return base_tag
    try:
        waited = 0.0
        while (waited < SUBMISSION_VERDICT_TIMEOUT_S
               and not watcher.blocked() and watcher.decisive() is None):
            if not pacer.wait(VERDICT_POLL_S):
                break
            waited += VERDICT_POLL_S
        if watcher.blocked():
            raise VendorLimitedError("vendor rate-limited (429) after submit — escalate instead of retrying")
        verdict = watcher.decisive()
        return base_tag + "+verdict=" + verdict if verdict else base_tag
    finally:
        watcher.close()


# ——— 체크박스 픽셀 폴백 체인(원본: CaptchaKraken tool_calls/find_checkbox.py 계열) ———
def _widget_url_hint(url: str) -> bool:
    low = (url or "").lower()
    return any(hint in low for hint in ("anchor", "bframe", "captcha", "recaptcha"))


def checkbox_candidates_dom(page: Any, *, limit: int = CANDIDATE_SCAN_LIMIT) -> list[tuple[Any, dict]]:
    """체크박스 구조 후보(셀렉터 테이블 없음) — 임의 프레임의 정사각형 비슷 요소(12~96px).

    기하 단서만 모으고 진짜 체크박스 여부는 crop_is_tick_box 픽셀 검증이 결정한다. 위젯 URL
    힌트가 있는 프레임을 먼저 스캔하고 요소 검사 수에 상한을 둔다(수천 요소 페이지 보호).
    """
    out: list[tuple[Any, dict]] = []
    frames = list(getattr(page, "frames", []) or [])
    frames.sort(key=lambda f: 0 if _widget_url_hint(str(getattr(f, "url", "") or "")) else 1)
    remaining = max(0, int(limit))
    for frame in frames:
        if remaining <= 0:
            break
        try:
            elements = frame.query_selector_all(STRUCTURAL_QUERY)
        except Exception:  # noqa: BLE001
            continue
        for el in elements or []:
            if remaining <= 0:
                return out
            remaining -= 1
            box = _bounding(el)
            if not box:
                continue
            try:
                w = float(box.get("width", 0.0))
                h = float(box.get("height", 0.0))
            except (TypeError, ValueError):
                continue
            if w < MIN_SIDE_PX or h < MIN_SIDE_PX or w > CANDIDATE_MAX_SIDE_PX or h > CANDIDATE_MAX_SIDE_PX:
                continue
            if not 1 / MAX_ASPECT <= w / h <= MAX_ASPECT:
                continue
            out.append((el, box))
    return out


def checkbox_box_structural(page: Any, *, limit: int = 8) -> tuple[float, float] | None:
    """구조 후보 경로 — 후보를 차례로 픽셀 크롭 검증해 확정된 첫 중심점을 돌려준다(행동 태그: structure)."""
    for el, box in checkbox_candidates_dom(page)[:limit]:
        try:
            png = el.screenshot(type="png", timeout=2000)
        except Exception:  # noqa: BLE001
            continue
        if crop_is_tick_box(png):
            return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    return None


def find_checkbox_by_pixels(page: Any, clip: dict | None = None) -> tuple[float, float] | None:
    """위젯 클립 픽셀 스캔 경로 — 스크린샷 -> 디코딩 -> find_checkbox_in_pixels -> 중심점.

    클립은 선택(위젯 국소 영역 권장). 클립 없으면 전 화면: 뷰포트가 MAX_DECODE_PIXELS 초과면
    IHDR에서 조기 거부되고 호출자는 다음 소스로 넘어간다. 선행 단 inset 규칙 때문에 전 화면
    스캔은 위젯이 페이지 왼쪽 근처일 때만 유효하다(한계: 보고서 impl3 5항).
    """
    try:
        kwargs: dict = {"type": "png", "timeout": 5000}
        if clip:
            kwargs["clip"] = clip
        png = page.screenshot(**kwargs)
    except Exception:  # noqa: BLE001
        return None
    decoded = png_to_rgb(png)
    if decoded is None:
        return None
    width, height, rows = decoded
    found = find_checkbox_in_pixels(width, height, rows)
    if found is None:
        return None
    x, y, w, h = found
    return x + w / 2, y + h / 2


def locate_checkbox(page: Any) -> tuple[tuple[float, float] | None, str]:
    """체크박스 위치 우선순위 체인: DOM 앵커 -> 구조 후보+픽셀 검증 -> 클립 픽셀 스캔.

    소문자 문자열은 행동 태그(checkbox_click:<source>)에 실려 근거가 된다. 모두 실패하면
    (None, "") — 호출자가 VLM 상대 좌표 최후 폴백을 시도한다.
    """
    point = _checkbox_box_dom(page)
    if point is not None:
        return point, "dom"
    point = checkbox_box_structural(page)
    if point is not None:
        return point, "structure"
    point = find_checkbox_by_pixels(page)
    if point is not None:
        return point, "pixels"
    return None, ""


def checkbox_box(page: Any) -> tuple[float, float] | None:
    """리캡차 체크박스 화면 좌표 중심점 — DOM 앵커 우선, 실패 시 폴백 체인."""
    return locate_checkbox(page)[0]


def act_checkbox(page: Any, verdict_detail: dict, *, pacer: BudgetPacer, profile: ProfileConfig,
                 rng: random.Random) -> str:
    """체크박스 v2(+3): DOM 앵커 -> 구조 후보+픽셀 검증 -> 클립 픽셀 스캔 -> VLM 상대 좌표.

    결과를 행동 태그로 돌려준다(checkbox_click:<source> — dom/structure/pixels/vlm).
    """
    point, source = locate_checkbox(page)
    if point is None:
        detail = verdict_detail or {}
        rel = rel_center(detail.get("checkbox_rel_box") or detail.get("checkbox_xy_rel"), get_viewport(page))
        if rel is not None:
            point, source = rel, "vlm"
    if point is None:
        return "no_target"
    human_click(page, point[0], point[1], pacer=pacer, profile=profile, rng=rng)
    return "checkbox_click:" + source


def act_grid(page: Any, cells: list[int], tile_els: list[tuple[int, Any, dict]], *,
             pacer: BudgetPacer, profile: ProfileConfig, rng: random.Random) -> str:
    """격자: 선택 셀(티아이디 목록) 중심을 휴먼 클릭하고 제출/DOM 실패 시 Enter로 대체한다."""
    position = {tid: index for index, (tid, _el, _box) in enumerate(tile_els)}
    clicked = 0
    for tid in cells:
        index = position.get(tid)
        if index is None:
            continue
        box = tile_els[index][2]
        human_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2,
                    pacer=pacer, profile=profile, rng=rng)
        paced_page_wait(page, float(rng.randint(300, 900)), pacer)
        clicked += 1
    if not clicked:
        return "grid_hold:empty_selection"
    if submit_via_dom(page):
        return _with_submission_verdict(page, pacer, "grid_click+submit_dom:" + str(clicked))
    try:
        page.keyboard.press("Enter")
        return _with_submission_verdict(page, pacer, "grid_click+enter:" + str(clicked))
    except Exception:  # noqa: BLE001
        return "grid_submit_failed:" + str(clicked)


def find_text_input(page: Any):
    """문구형 입력창(프레임 첫 번째 일치). 없으면 None."""
    for frame in getattr(page, "frames", []) or []:
        element = frame.query_selector(INPUT_SELECTORS)
        if element is not None:
            return element
    return None


def act_text(page: Any, verdict_detail: dict, *, pacer: BudgetPacer, profile: ProfileConfig,
             rng: random.Random) -> str:
    """문구형: 입력창을 찾고(없으면 VLM 상대 박스 클릭) 판독값을 지터 딜레이로 입력 후 제출."""
    detail = verdict_detail or {}
    answer = str(detail.get("answer_text") or "")
    element = find_text_input(page)
    if element is not None:
        try:
            element.click(timeout=2000)
        except Exception:  # noqa: BLE001
            pass
    else:
        rel = rel_center(detail.get("input_field_rel_box"), get_viewport(page))
        if rel is not None:
            human_click(page, rel[0], rel[1], pacer=pacer, profile=profile, rng=rng)
    if answer:
        try:
            page.keyboard.type(answer, delay=rng.randint(60, 140))
        except Exception:  # noqa: BLE001
            pass
    if submit_via_dom(page):
        return _with_submission_verdict(page, pacer, "text_type+submit_dom:" + repr(answer)[:80])
    try:
        page.keyboard.press("Enter")
        return _with_submission_verdict(page, pacer, "text_type+enter:" + repr(answer)[:80])
    except Exception:  # noqa: BLE001
        return "text_submit_failed:" + repr(answer)[:80]
