#!/usr/bin/env python3
"""生成本地演示样图（仅用标准库），输出到仓库 samples/ 目录。

产物：
  drawing.png             合规非隔行 8 位灰度 PNG（120x260），IDAT 拆成 256 字节
                          小块，五种行过滤类型循环使用
  drawing-truncated.png   在 drawing.png 尾部截断的残件（停在某个 IDAT 块中途）
  drawing-rescan.png      与残件严格配套的补扫图：起始行/宽度/行数刚好补齐缺行
  drawing-bad-crc.png     残件中某个**完整** IDAT 块的 CRC 被改坏，演示不可保留
  bad-magic.png           魔数首字节被改坏，演示没有可保留的行
  seed.png                与 drawing 内容不同的小图，作为 /api/archive 初始归档
"""

from __future__ import annotations

import os
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)

from app.png_parser import parse_residual  # noqa: E402

WIDTH = 120
HEIGHT = 260          # 长幅图
IDAT_PART = 256       # 小块 IDAT，制造大量块边界
FILTERS = (0, 1, 2, 3, 4)
SEED_WIDTH, SEED_HEIGHT = 72, 96
OUT_DIR = os.path.join(ROOT, "samples")


def gray_at(x: int, y: int) -> int:
    """与旧版一致的有层次长幅灰度图：纵向渐变 + 斜纹 + 刻度边框。"""
    base = int(40 + 170 * y / max(HEIGHT - 1, 1))
    stripe = 34 if ((x // 12 + y // 12) % 2 == 0) else 0
    band = 28 if (y // 40) % 2 == 0 else 0
    v = base + stripe - band
    if x < 4 or x >= WIDTH - 4 or y < 4 or y >= HEIGHT - 4:
        v = 255 if (x + y) % 10 < 5 else 0
    if y % 20 == 0 and x < WIDTH // 3:
        v = 255
    return max(0, min(255, v))


def all_recon_rows() -> list[bytes]:
    return [bytes(gray_at(x, y) for x in range(WIDTH)) for y in range(HEIGHT)]


def encode_filtered(recon: bytes, prev: bytes, ftype: int,
                    width: int = WIDTH) -> bytes:
    """把重建行反推为过滤后的扫描行（含 1 字节类型前缀）。"""
    raw = bytearray(width)
    for i in range(width):
        x = recon[i]
        a = recon[i - 1] if i >= 1 else 0
        b = prev[i] if prev else 0
        c = prev[i - 1] if (prev and i >= 1) else 0
        if ftype == 0:
            raw[i] = x
        elif ftype == 1:
            raw[i] = (x - a) & 0xFF
        elif ftype == 2:
            raw[i] = (x - b) & 0xFF
        elif ftype == 3:
            raw[i] = (x - ((a + b) >> 1)) & 0xFF
        else:
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
            raw[i] = (x - pr) & 0xFF
    return bytes([ftype]) + bytes(raw)


def chunk(ctype: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + ctype
        + data
        + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
    )


def build_full_png(rows: list[bytes], width: int, filters: bool = True) -> bytes:
    """按重建像素行编码完整 PNG；filters=True 时循环使用五种过滤类型。"""
    filtered = []
    prev = bytes(width)
    for y, recon in enumerate(rows):
        ftype = FILTERS[y % len(FILTERS)] if filters else 0
        filtered.append(encode_filtered(recon, prev, ftype, width))
        prev = recon
    ihdr = struct.pack(">IIBBBBB", width, len(rows), 8, 0, 0, 0, 0)
    payload = zlib.compress(b"".join(filtered), level=6)
    out = bytearray(b"\x89PNG\r\n\x1a\n")
    out += chunk(b"IHDR", ihdr)
    for i in range(0, len(payload), IDAT_PART):
        out += chunk(b"IDAT", payload[i:i + IDAT_PART])
    out += chunk(b"IEND", b"")
    return bytes(out)


def idat_block_ends(png: bytes) -> list[int]:
    """每个 IDAT 块（含 CRC）的文件结束偏移。"""
    pos, ends = 8, []
    while pos < len(png):
        length = struct.unpack(">I", png[pos:pos + 4])[0]
        ctype = png[pos + 4:pos + 8]
        end = pos + 8 + length + 4
        if ctype == b"IDAT":
            ends.append(end)
        pos = end
    return ends


def main() -> None:
    os.makedirs(OUT_DIR, exist_ok=True)
    rows = all_recon_rows()
    png = build_full_png(rows, WIDTH)
    ends = idat_block_ends(png)

    # ---- 残件：在约 60% 处截断，且必须落在某个块的体部/CRC 中途 ---------- #
    target = int(len(png) * 0.6)
    cut = next((e for e in ends if e > target), ends[-1]) - 7
    truncated = png[:cut]
    residual_info = parse_residual(truncated)
    assert 0 < residual_info["kept_rows"] < HEIGHT, "残件必须同时有保留行和缺行"
    kept = residual_info["kept_rows"]

    # ---- 补扫图：恰好覆盖残件缺行，起始行 = kept + 1 --------------------- #
    rescan_rows = rows[kept:]
    rescan_png = build_full_png(rescan_rows, WIDTH)

    # ---- 坏 CRC 残件：在第一个完整 IDAT 块的 CRC 末字节做翻转 ------------ #
    first_idat_end = ends[0]
    assert first_idat_end < cut, "被破坏的块必须完整存在于残件中"
    bad_crc = bytearray(truncated)
    bad_crc[first_idat_end - 1] ^= 0xFF

    # ---- 坏魔数 ---------------------------------------------------------- #
    bad_magic = bytearray(truncated)
    bad_magic[0] = 0x00

    # ---- 归档种子 -------------------------------------------------------- #
    seed_rows = [
        bytes(((x * 3 + y * 2) & 0xFF) for x in range(SEED_WIDTH))
        for y in range(SEED_HEIGHT)
    ]
    seed_png = build_full_png(seed_rows, SEED_WIDTH, filters=False)

    outputs = {
        "drawing.png": png,
        "drawing-truncated.png": bytes(truncated),
        "drawing-rescan.png": rescan_png,
        "drawing-bad-crc.png": bytes(bad_crc),
        "bad-magic.png": bytes(bad_magic),
        "seed.png": seed_png,
    }
    for name, data in outputs.items():
        with open(os.path.join(OUT_DIR, name), "wb") as f:
            f.write(data)

    print(f"已生成样图到 {OUT_DIR}")
    for name, data in outputs.items():
        print(f"  {name}: {len(data)} 字节")
    print(f"残件保留 {kept}/{HEIGHT} 行，补扫起始行 = {kept + 1}，"
          f"补扫行数 = {HEIGHT - kept}")


if __name__ == "__main__":
    main()
