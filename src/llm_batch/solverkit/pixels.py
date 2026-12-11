"""체크박스 픽셀 폴백 — 모델 없이 평탄 색각형+외곽선 픽셀 연산으로 상자를 찾는다.

출처: services/search_browser/actor.py(png_to_rgb·find_checkbox_in_pixels·crop_is_tick_box 및
보조 함수) + 벤더 명세(CaptchaKraken tool_calls/find_checkbox.py, LGPL-3.0-only — 임계값은
벤더 실측치를 그대로 씀). 미체크 상자는 외곽선으로 둘러싸인 평탄 단색 각형; 체크된 상자는 안에
체크 표시(평탄 아님); 스피너/통과 배지는 원형; 격자 타일은 너무 크거나 위젯 패널 위에 있다.
페이크도 미스도 예외를 던지지 않는다(없으면 None — 벤더 계약).

재구현 차이: numpy/scipy/PIL 없이 순수 파이썬으로 — PNG 디코더(zlib, 8-bit 비인터레이스
회색/RGB/RGBA) + BFS 연결 성분; 모폴로지 닫힘·볼록 껍질·Pick 정리 면적 순서는 생략하고
bbox 채움+행/열 solid-core 규칙으로 동등 판정한다. 픽셀 디코딩에는 상한이 있다
(MAX_DECODE_PIXELS — 순수 파이썬 전 화면 디코딩은 예산 초과): 넘으면 호출자가 잘게 끊어
(clip) 전달해야 한다. 키트 추가물: rgb_to_png 인코더(시험 픽스처·호스트 픽셀 주입용).
"""
from __future__ import annotations

import logging
import struct
import zlib
from collections import deque

LOG = logging.getLogger("solverkit.pixels")

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_DECODE_PIXELS = 1_200_000
CROP_DECODE_MAX_PIXELS = 16_384  # 구조 후보 크롭(변 <=96px) 검증용 상한
OUTLINE_CONTRAST_LUMA = 24  # 크롭 검증: 외곽선 대 내측 명도 차이 하한

# 벤더 find_checkbox.py 실측 임계값(같은 이름·같은 값):
FLAT_GRADIENT = 24.0
MIN_FILL = 0.88
MIN_FILL_SOLID_CORE = 0.80
SOLID_ROW_FILL, MIN_SOLID_ROWS = 0.95, 0.65
SOLID_COL_FILL, MIN_SOLID_COLS = 0.80, 0.90
MAX_SPREAD = 8.0
LEADING_INSET = (0.3, 1.2)
PANEL_BAND = (0.25, 0.30)
MIN_PANEL_SIDES = 2
PANEL_SHARE = 0.85
MAX_CHROMA = 24
MAX_ENCLOSED = 0.01
MAX_ASPECT = 1.25
MIN_SIDE_OF_HEIGHT = 0.10
MAX_SIDE_OF_HEIGHT = 0.60
MAX_SIDE_OF_WIDTH = 0.23
MIN_SIDE_PX = 12


def rgb_to_png(width: int, height: int, rows: list) -> bytes:
    """(w, h, rows[(r,g,b)...])를 8-bit 비인터레이스 RGB PNG로 인코딩한다(필터 0).

    키트 추가물 — 단위 시험 픽스처와 호스트의 픽셀 주입(카메라·래스터 라이브러리 결과)용이다.
    """
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # 필터 타입 0(원본)
        for x in range(width):
            r, g, b = rows[y][x]
            raw += bytes((int(r) & 0xFF, int(g) & 0xFF, int(b) & 0xFF))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (PNG_SIGNATURE + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def png_to_rgb(data: bytes | None, *, max_pixels: int = MAX_DECODE_PIXELS) -> tuple[int, int, list] | None:
    """8-bit 비인터레이스 PNG(회색/RGB/RGBA/회색+알파)을 (w, h, rows) 픽셀 격자로 디코딩한다.

    rows[y][x] = (r, g, b). 미지원(팔레트/16-bit/인터레이스)·손상·max_pixels 초과 -> None
    (폴백 경로는 우아하게 포기한다 — 예외를 던지지 않는다, 벤더 계약). max_pixels는 압축
    해제 전에 IHDR에서 확인한다(비싼 작업 전 조기 거부).
    """
    try:
        if not data or not data.startswith(PNG_SIGNATURE):
            return None
        pos = len(PNG_SIGNATURE)
        width = height = depth = color = interlace = 0
        idat = bytearray()
        while pos + 8 <= len(data):
            length = struct.unpack(">I", data[pos:pos + 4])[0]
            ctype = data[pos + 4:pos + 8]
            chunk = data[pos + 8:pos + 8 + length]
            pos += 12 + length
            if ctype == b"IHDR" and length >= 13:
                width, height, depth, color, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk[:13])
            elif ctype == b"IDAT":
                idat += chunk
            elif ctype == b"IEND":
                break
        if not width or not height or depth != 8 or interlace != 0:
            return None
        channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color)
        if channels is None or width * height > max_pixels:
            return None
        raw = zlib.decompress(bytes(idat))
        stride = width * channels
        if len(raw) < (stride + 1) * height:
            return None
        rows: list = []
        prev = bytearray(stride)
        off = 0
        for _y in range(height):
            ftype = raw[off]
            off += 1
            line = bytearray(raw[off:off + stride])
            off += stride
            if ftype == 1:  # Sub
                for i in range(channels, stride):
                    line[i] = (line[i] + line[i - channels]) & 0xFF
            elif ftype == 2:  # Up
                for i in range(stride):
                    line[i] = (line[i] + prev[i]) & 0xFF
            elif ftype == 3:  # Average
                for i in range(stride):
                    left = line[i - channels] if i >= channels else 0
                    line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
            elif ftype == 4:  # Paeth
                for i in range(stride):
                    left = line[i - channels] if i >= channels else 0
                    up = prev[i]
                    upleft = prev[i - channels] if i >= channels else 0
                    line[i] = (line[i] + _paeth(left, up, upleft)) & 0xFF
            elif ftype != 0:
                return None
            rows.append(_scanline_to_rgb(line, channels))
            prev = line
        return width, height, rows
    except Exception:  # noqa: BLE001 — 손상/미지원 입력은 None
        return None


def _scanline_to_rgb(line: bytearray, channels: int) -> list:
    if channels == 3:
        return [(line[i], line[i + 1], line[i + 2]) for i in range(0, len(line), 3)]
    if channels == 4:
        return [(line[i], line[i + 1], line[i + 2]) for i in range(0, len(line), 4)]
    return [(line[i], line[i], line[i]) for i in range(0, len(line), channels)]


def _luma(rgb: tuple) -> int:
    return (rgb[0] * 299 + rgb[1] * 587 + rgb[2] * 114) // 1000


def find_checkbox_in_pixels(width: int, height: int, rows: list) -> tuple[float, float, float, float] | None:
    """픽셀 수준 체크박스 탐색 — find_checkbox.find_checkbox의 간소화 재구현. (x, y, w, h) 또는 None.

    절차는 벤더 그대로: 평탄 마스(이웃 gradient) -> 4-연결 성분 -> 가장자리·크기·종횡비 거부 ->
    각형 채움(또는 행/열 solid-core) -> 폐곡 비율 -> 내측 균일 -> 크로마 중성 -> 선행 단 inset ->
    패널 평탄 -> 남는 것 중 최댓값. 마지막에 평탄 내측을 pad로 상자까지 되돌린다.
    경계 2px는 gradient를 평가할 수 없어 평탄 아님으로 둔다(벤더는 평탄으로 두고 가장자리
    거부로 처리 — 판정 결과는 동등).
    """
    if width < 3 or height < 3 or not rows or len(rows) != height:
        return None
    grey = [[_luma(px) for px in row] for row in rows]
    flat = [[False] * width for _ in range(height)]
    for y in range(1, height - 1):
        row, up, down = grey[y], grey[y - 1], grey[y + 1]
        for x in range(1, width - 1):
            gx = row[x + 1] - row[x - 1]
            gy = down[x] - up[x]
            if (gx * gx + gy * gy) ** 0.5 < FLAT_GRADIENT:
                flat[y][x] = True
    seen = [[False] * width for _ in range(height)]
    best: tuple | None = None
    for y0 in range(height):
        for x0 in range(width):
            if not flat[y0][x0] or seen[y0][x0]:
                continue
            queue = deque([(y0, x0)])
            seen[y0][x0] = True
            pix: list[tuple[int, int]] = []
            min_x = max_x = x0
            min_y = max_y = y0
            while queue:
                y, x = queue.popleft()
                pix.append((y, x))
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
                for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                    if 0 <= ny < height and 0 <= nx < width and flat[ny][nx] and not seen[ny][nx]:
                        seen[ny][nx] = True
                        queue.append((ny, nx))
            box = _score_component(grey, rows, pix, min_x, min_y, max_x, max_y, width, height)
            if box is not None and (best is None or box[0] > best[0]):
                best = box
    if best is None:
        return None
    side, x0, y0, w, h = best
    pad = int(round(0.06 * side)) + 1
    x0 = max(0, x0 - pad)
    y0 = max(0, y0 - pad)
    return float(x0), float(y0), float(min(width - x0, w + 2 * pad)), float(min(height - y0, h + 2 * pad))


def _score_component(grey: list, rows: list, pix: list, min_x: int, min_y: int,
                     max_x: int, max_y: int, width: int, height: int) -> tuple | None:
    """성분 하나가 체크박스 요건 (side, x0, y0, w, h)를 충족하는지 벤더 순서대로 판정한다."""
    if min_x == 0 or min_y == 0 or max_x == width - 1 or max_y == height - 1:
        return None  # 가장자리 접촉 — 배경/패널이지 상자가 아니다
    w = max_x - min_x + 1
    h = max_y - min_y + 1
    side = (w + h) / 2
    if min(w, h) < MIN_SIDE_PX:
        return None
    if not 1 / MAX_ASPECT <= w / h <= MAX_ASPECT:
        return None
    if not MIN_SIDE_OF_HEIGHT * height <= side <= MAX_SIDE_OF_HEIGHT * height:
        return None
    if side > MAX_SIDE_OF_WIDTH * width:
        return None
    filled = set(pix)
    fill = len(filled) / float(w * h)
    if fill < MIN_FILL and not _solid_core(filled, min_x, min_y, w, h):
        return None
    if _enclosed_share(filled, min_x, min_y, w, h) > MAX_ENCLOSED:
        return None  # 안에 체크 표시/그림이 없다(미체크 상자만 클릭 대상)
    shades = sorted(grey[y][x] for (y, x) in filled)
    if shades[int(0.95 * (len(shades) - 1))] - shades[int(0.05 * (len(shades) - 1))] > MAX_SPREAD:
        return None  # 사진의 평탄 패치(하늘/아스팔트)는 명도 스프레드가 크다
    chromas = sorted(max(rows[y][x]) - min(rows[y][x]) for (y, x) in filled)
    if chromas[len(chromas) // 2] > MAX_CHROMA:
        return None  # 색칠된 퍼즐 타일은 크로마가 높다
    if not _at_leading_edge(min_x, max_x + 1, side, width):
        return None
    if not _sits_on_a_panel(grey, min_x, min_y, max_x + 1, max_y + 1, side):
        return None
    return side, min_x, min_y, w, h


def _solid_core(filled: set, min_x: int, min_y: int, w: int, h: int) -> bool:
    """행/열 solid-core 규칙(벤더의 새는 꼬리 허용): 대부분 행이 거의 가득 차고 대부분 열이 대체로 가득."""
    if len(filled) / float(w * h) < MIN_FILL_SOLID_CORE:
        return False
    row_full = sum(1 for yy in range(min_y, min_y + h)
                   if sum(1 for xx in range(min_x, min_x + w) if (yy, xx) in filled) / w >= SOLID_ROW_FILL)
    if row_full / h < MIN_SOLID_ROWS:
        return False
    col_full = sum(1 for xx in range(min_x, min_x + w)
                   if sum(1 for yy in range(min_y, min_y + h) if (yy, xx) in filled) / h >= SOLID_COL_FILL)
    return col_full / w >= MIN_SOLID_COLS


def _enclosed_share(filled: set, min_x: int, min_y: int, w: int, h: int) -> float:
    """bbox 안 폐곡 홀의 성분 크기 대비 비율(벤더 fill_holes 차분 동등) — 체크 표시 글리프는 평탄 홀이 된다."""
    missing = w * h - len(filled)
    if missing <= 0:
        return 0.0
    reachable: set = set()
    queue: deque = deque()
    seeds = ([(min_y, xx) for xx in range(min_x, min_x + w)]
             + [(min_y + h - 1, xx) for xx in range(min_x, min_x + w)]
             + [(yy, min_x) for yy in range(min_y, min_y + h)]
             + [(yy, min_x + w - 1) for yy in range(min_y, min_y + h)])
    for point in seeds:
        if point not in filled and point not in reachable:
            reachable.add(point)
            queue.append(point)
    while queue:
        y, x = queue.popleft()
        for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
            if (min_x <= nx < min_x + w and min_y <= ny < min_y + h
                    and (ny, nx) not in filled and (ny, nx) not in reachable):
                reachable.add((ny, nx))
                queue.append((ny, nx))
    enclosed = missing - len(reachable)
    return enclosed / float(len(filled))


def _at_leading_edge(x0: int, x1: int, side: float, width: int) -> bool:
    lo, hi = LEADING_INSET
    return any(lo * side <= inset <= hi * side for inset in (x0, width - x1))


def _sits_on_a_panel(grey: list, x0: int, y0: int, x1: int, y1: int, side: float) -> bool:
    """박스 둘레 패널 평탄함(벤더 _sits_on_a_panel): 외곽선 바깥 띠의 최소 MIN_PANEL_SIDES 변이
    중간값 기준 MAX_SPREAD 이내 — 비율이지 범위가 아니다(라벨/경고가 한면을 좁혀도 통과)."""
    o = max(2, int(round(PANEL_BAND[0] * side)))
    k = max(3, int(round(PANEL_BAND[1] * side)))
    height = len(grey)
    width = len(grey[0]) if grey else 0
    bx0, by0 = max(0, x0 - o), max(0, y0 - o)
    bx1, by1 = min(width, x1 + o), min(height, y1 + o)
    flat_sides = 0
    for band in (_band(grey, max(0, by0 - k), by0, bx0, bx1),
                 _band(grey, by1, min(height, by1 + k), bx0, bx1),
                 _band(grey, by0, by1, max(0, bx0 - k), bx0),
                 _band(grey, by0, by1, bx1, min(width, bx1 + k))):
        if band and _band_is_flat(band):
            flat_sides += 1
    return flat_sides >= MIN_PANEL_SIDES


def _band(grey: list, ya: int, yb: int, xa: int, xb: int) -> list:
    return [row[xa:xb] for row in grey[ya:yb]]


def _band_is_flat(band: list) -> bool:
    values = sorted(v for row in band for v in row)
    if not values:
        return False
    median = values[len(values) // 2]
    near = sum(1 for v in values if abs(v - median) <= MAX_SPREAD)
    return near / len(values) >= PANEL_SHARE


def crop_is_tick_box(png: bytes | None) -> bool:
    """크롭 로컬 체크박스 검증(구조 후보용) — 평탄·균일·중성 색 내측 + 보이는 외곽선.

    find_checkbox_in_pixels와 다른 점: 후보 요소 자체의 스크린샷은 크롭 전체를 차지하므로
    가장자리/선행단/panel 규칙이 적용되지 않는다 — 대신 "내측이 평탄하고 테두리가 보인다"를
    확인한다. 체크된 상자(안쪽 체크 표시)는 평탄함이, 스피너/배지는 크로마 중성이,
    순백 백판은 외곽선 대비로 각각 탈락한다(벤더 반박 시험과 같은 불변식).
    """
    decoded = png_to_rgb(png, max_pixels=CROP_DECODE_MAX_PIXELS)
    if decoded is None:
        return False
    width, height, rows = decoded
    if width < MIN_SIDE_PX or height < MIN_SIDE_PX:
        return False
    cx0, cy0 = int(width * 0.2), int(height * 0.2)
    cx1, cy1 = int(width * 0.8), int(height * 0.8)
    if cx1 <= cx0 or cy1 <= cy0:
        return False
    interior = sorted(_luma(rows[y][x]) for y in range(cy0, cy1) for x in range(cx0, cx1))
    if interior[int(0.95 * (len(interior) - 1))] - interior[int(0.05 * (len(interior) - 1))] > MAX_SPREAD:
        return False
    chromas = sorted(max(rows[y][x]) - min(rows[y][x]) for y in range(cy0, cy1) for x in range(cx0, cx1))
    if chromas[len(chromas) // 2] > MAX_CHROMA:
        return False
    ring = sorted(_luma(rows[y][x]) for y in range(height) for x in range(width)
                  if x < 2 or y < 2 or x >= width - 2 or y >= height - 2)
    if not ring:
        return False
    return abs(ring[len(ring) // 2] - interior[len(interior) // 2]) >= OUTLINE_CONTRAST_LUMA
