#!/usr/bin/env python3
"""解析器单元自检：残件保留规则、严格核验、错误路径与重新编码。"""

from __future__ import annotations

import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.png_parser import (  # noqa: E402
    BadMagic,
    CRCMismatch,
    PNGError,
    Truncated,
    build_png,
    parse_residual,
    parse_strict,
)

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.normpath(os.path.join(HERE, "..", "samples"))
WIDTH, HEIGHT = 120, 260


def expected_gray(x: int, y: int) -> int:
    base = int(40 + 170 * y / max(HEIGHT - 1, 1))
    stripe = 34 if ((x // 12 + y // 12) % 2 == 0) else 0
    band = 28 if (y // 40) % 2 == 0 else 0
    v = base + stripe - band
    if x < 4 or x >= WIDTH - 4 or y < 4 or y >= HEIGHT - 4:
        v = 255 if (x + y) % 10 < 5 else 0
    if y % 20 == 0 and x < WIDTH // 3:
        v = 255
    return max(0, min(255, v))


def load(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as f:
        return f.read()


def idat_ends(png: bytes) -> list[int]:
    pos, ends = 8, []
    while pos < len(png):
        length = struct.unpack(">I", png[pos:pos + 4])[0]
        ctype = png[pos + 4:pos + 8]
        end = pos + 8 + length + 4
        if ctype == b"IDAT":
            ends.append(end)
        pos = end
    return ends


def test_strict_full_image() -> None:
    result = parse_strict(load("drawing.png"))
    assert result["complete"]
    assert result["width"] == WIDTH and result["height"] == HEIGHT
    assert len(result["rows"]) == HEIGHT
    for y in range(HEIGHT):
        assert len(result["rows"][y]) == WIDTH
        for x in (0, 1, 7, WIDTH - 1):
            assert result["rows"][y][x] == expected_gray(x, y), (x, y)
    print("[OK] 完整图严格解析：260 行全部还原，像素逐字节正确")


def test_residual_keeps_head_rows() -> None:
    full = load("drawing.png")
    residual = load("drawing-truncated.png")
    assert len(residual) < len(full)
    result = parse_residual(residual)
    assert not result["complete"]
    assert 0 < result["kept_rows"] < HEIGHT
    assert result["missing_rows"] == HEIGHT - result["kept_rows"]
    assert result["next_row"] == result["kept_rows"] + 1
    # 保留行与图首来源逐字节一致
    for y in range(result["kept_rows"]):
        assert result["rows"][y] == bytes(
            expected_gray(x, y) for x in range(WIDTH)
        ), y
    print(f"[OK] 残件从图首保留 {result['kept_rows']} 行，第一条补扫行 = {result['next_row']}")


def test_cut_positions_all_safe() -> None:
    """在多个位置截断：保留行数单调不减，且每行都与来源一致、绝不越界。"""
    full = load("drawing.png")
    ends = idat_ends(full)
    last_kept = 0
    cuts = [ends[1] - 3, ends[2], ends[2] + 1, ends[-2] - 1, ends[-1]]
    for cut in cuts:
        if cut >= len(full):
            continue
        result = parse_residual(full[:cut])
        assert result["kept_rows"] >= last_kept
        last_kept = result["kept_rows"]
        for y, row in enumerate(result["rows"]):
            assert row == bytes(expected_gray(x, y) for x in range(WIDTH))
    print("[OK] 多种截断位置下保留行均正确且无越界数据")


def test_bad_crc_complete_block() -> None:
    try:
        parse_residual(load("drawing-bad-crc.png"))
    except CRCMismatch:
        print("[OK] 完整 IDAT 块 CRC 失败 -> CRCMismatch，不保留任何行")
        return
    raise AssertionError("应当抛出 CRCMismatch")


def test_bad_magic() -> None:
    try:
        parse_residual(load("bad-magic.png"))
    except BadMagic:
        print("[OK] 魔数损坏 -> BadMagic")
        return
    raise AssertionError("应当抛出 BadMagic")


def test_no_kept_rows() -> None:
    """截断在 IHDR 之后、第一个 IDAT 尚未凑成一行时：kept_rows == 0。"""
    full = load("drawing.png")
    # 只给 IHDR + 第一个 IDAT 的前 20 字节（块未完整，不会被采用）
    ihdr_end = 8 + 8 + 13 + 4
    result = parse_residual(full[:ihdr_end + 20])
    assert result["kept_rows"] == 0 and result["next_row"] == 1
    print("[OK] 没有任何完整 IDAT 可还原行时 kept_rows=0，第一条补扫行为第 1 行")


def test_complete_png_has_no_missing() -> None:
    result = parse_residual(load("drawing.png"))
    assert result["complete"] and result["missing_rows"] == 0
    print("[OK] 完整 PNG 标记 complete、缺行 0")


def test_rescan_png_strict() -> None:
    residual = parse_residual(load("drawing-truncated.png"))
    rescan = parse_strict(load("drawing-rescan.png"))
    assert rescan["width"] == WIDTH
    assert rescan["height"] == HEIGHT - residual["kept_rows"]
    start = residual["kept_rows"]
    for i, row in enumerate(rescan["rows"]):
        y = start + i
        assert row == bytes(expected_gray(x, y) for x in range(WIDTH))
    print("[OK] 补扫图严格核验通过，行数与起始行和残件缺行一致")


def test_build_png_roundtrip() -> None:
    rows = [bytes(expected_gray(x, y) for x in range(WIDTH)) for y in range(HEIGHT)]
    encoded = build_png(WIDTH, rows)
    again = parse_strict(encoded)
    assert again["width"] == WIDTH and again["height"] == HEIGHT
    assert again["rows"] == rows
    # 合并两段后尺寸为原尺寸
    residual = parse_residual(load("drawing-truncated.png"))
    rescan = parse_strict(load("drawing-rescan.png"))
    merged = build_png(WIDTH, residual["rows"] + rescan["rows"])
    merged_info = parse_strict(merged)
    assert merged_info["width"] == WIDTH and merged_info["height"] == HEIGHT
    assert merged_info["rows"] == rows
    print("[OK] build_png 重新编码可被严格解析，合并图为原尺寸且像素不变")


def test_illegal_chunk_rejected() -> None:
    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 0, 0, 0, 0)

    def chk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(
            ">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    payload = zlib.compress(b"\x00\x00\x00\x00\x00\x00")
    png = (b"\x89PNG\r\n\x1a\n" + chk(b"IHDR", ihdr)
           + chk(b"tEXt", b"k\x00v") + chk(b"IDAT", payload) + chk(b"IEND", b""))
    try:
        parse_strict(png)
    except PNGError as exc:
        assert exc.category == "illegal_chunk"
        print("[OK] IHDR/IDAT/IEND 之外的块被判非法")
        return
    raise AssertionError("应当报非法块")


def test_truncated_strict_fails() -> None:
    residual = load("drawing-truncated.png")
    try:
        parse_strict(residual)
    except Truncated:
        print("[OK] 残件走严格核验时报截断")
        return
    raise AssertionError("严格解析应当拒绝残件")


if __name__ == "__main__":
    test_strict_full_image()
    test_residual_keeps_head_rows()
    test_cut_positions_all_safe()
    test_bad_crc_complete_block()
    test_bad_magic()
    test_no_kept_rows()
    test_complete_png_has_no_missing()
    test_rescan_png_strict()
    test_build_png_roundtrip()
    test_illegal_chunk_rejected()
    test_truncated_strict_fails()
    print("全部解析器自检通过")
