"""pixels 시험 — PNG 디코딩 왕복 + 평탄 각형 체크박스 탐색(합성 픽스처)."""
import struct
import zlib

import pytest

from solverkit import pixels


def _scene(width=200, height=200, box=(20, 88, 44, 112), fill=(200, 200, 200), bg=(255, 255, 255)):
    rows = [[bg] * width for _ in range(height)]
    x0, y0, x1, y1 = box
    for y in range(y0, y1):
        for x in range(x0, x1):
            rows[y][x] = fill
    return width, height, rows


def _raw_png(width, height, color_type, channels, pixel_bytes_rows):
    """테스트용 최소 PNG 인코더(필터 0) — 회색/RGBA 디코딩 경로 검증용."""
    raw = bytearray()
    for row in pixel_bytes_rows:
        raw.append(0)
        raw += row

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (pixels.PNG_SIGNATURE + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


def test_rgb_roundtrip():
    width, height, rows = _scene()
    png = pixels.rgb_to_png(width, height, rows)
    decoded = pixels.png_to_rgb(png)
    assert decoded is not None
    w2, h2, rows2 = decoded
    assert (w2, h2) == (width, height)
    assert rows2[100][30] == (200, 200, 200)
    assert rows2[5][5] == (255, 255, 255)


def test_gray_and_rgba_decoding():
    gray_rows = [bytes([128]) * 4 for _ in range(4)]
    gray = pixels.png_to_rgb(_raw_png(4, 4, 0, 1, gray_rows))
    assert gray is not None and gray[2][1][2] == (128, 128, 128)
    rgba_rows = [bytes([10, 20, 30, 255]) * 2 for _ in range(2)]
    rgba = pixels.png_to_rgb(_raw_png(2, 2, 6, 4, rgba_rows))
    assert rgba is not None and rgba[2][0][1] == (10, 20, 30)


def test_unsupported_or_corrupt_inputs_return_none():
    assert pixels.png_to_rgb(None) is None
    assert pixels.png_to_rgb(b"not a png at all") is None
    width, height, rows = _scene()
    good = pixels.rgb_to_png(width, height, rows)
    assert pixels.png_to_rgb(good[: len(good) // 2]) is None  # 중간 절단
    assert pixels.png_to_rgb(good, max_pixels=100) is None     # 예산 조기 거부(400>100)
    # 지원 채널 수 조합(회색/RGB/RGBA)은 모두 예외 없이 처리된다 — 미지원 입력은 None일 뿐 크래시 없음
    for color_type, channels in ((0, 1), (2, 3), (4, 2), (6, 4)):
        raw_rows = [bytes(range(channels)) * 2 for _ in range(2)]
        decoded = pixels.png_to_rgb(_raw_png(2, 2, color_type, channels, raw_rows))
        assert decoded is None or (decoded[0], decoded[1]) == (2, 2)


def test_find_checkbox_detects_flat_box_on_panel():
    width, height, rows = _scene()
    found = pixels.find_checkbox_in_pixels(width, height, rows)
    assert found is not None
    x, y, w, h = found
    cx, cy = x + w / 2, y + h / 2
    assert 15 <= cx <= 50 and 83 <= cy <= 117  # 원본 상자(20..44, 88..112) 근처


def test_find_checkbox_rejects_checked_box():
    width, height, rows = _scene()
    for i in range(16):  # 안쪽 체크 표시 글리프 — 평탄함이 깨진다
        rows[92 + i][24 + i] = (40, 40, 40)
    found = pixels.find_checkbox_in_pixels(width, height, rows)
    # 체크 글리프가 평탄 성분을 쪼개서 채움/솔드코어 규칙으로 탈락한다(벤더 불변식).
    assert found is None or not (15 <= found[0] + found[2] / 2 <= 50 and 83 <= found[1] + found[3] / 2 <= 117 \
                                 and found[2] >= pixels.MIN_SIDE_PX)


def test_crop_is_tick_box_accepts_outline_rejects_marked_and_blank():
    size = 40
    # 미체크 상자 크롭: 외곽 2px 어두운 테두리 + 평탄한 연회색 내측
    outline_rows = [[(230, 230, 230)] * size for _ in range(size)]
    for y in range(size):
        for x in range(size):
            if x < 2 or y < 2 or x >= size - 2 or y >= size - 2:
                outline_rows[y][x] = (60, 60, 60)
    png = pixels.rgb_to_png(size, size, outline_rows)
    assert pixels.crop_is_tick_box(png) is True

    marked = [row[:] for row in outline_rows]
    for i in range(14):  # 체크 표시(두께 3) — 내측 명도 분포를 확실히 깬다(백분위 스프레드 규칙)
        for offset in (-1, 0, 1):
            marked[14 + i][14 + i + offset] = (40, 40, 40)
    assert pixels.crop_is_tick_box(pixels.rgb_to_png(size, size, marked)) is False

    blank = [[(255, 255, 255)] * size for _ in range(size)]  # 순백 백판 — 외곽선 대비 없음
    assert pixels.crop_is_tick_box(pixels.rgb_to_png(size, size, blank)) is False

    assert pixels.crop_is_tick_box(None) is False
    assert pixels.crop_is_tick_box(b"junk") is False
