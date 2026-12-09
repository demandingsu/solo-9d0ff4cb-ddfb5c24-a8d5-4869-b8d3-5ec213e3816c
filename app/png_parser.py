"""PNG 解析与重建（仅标准库）。

本模块服务于“长幅图纸断电残件补扫”流程，输入保证为仅含 IHDR / IDAT / IEND
的非隔行 8 位灰度 PNG，提供两条解析路径：

* :func:`parse_residual` —— 容忍模式。只把**整条且 CRC 通过**的 IDAT 块送入
  zlib 解压器，从图首连续还原完整像素行；块在 CRC 之前截断时直接停手，已还原
  的行全部来自通过校验的块。任何“已到齐却未通过校验”的块都抛错，不保留任何行。
* :func:`parse_strict` —— 严格模式。要求文件结构完整、全部块 CRC 通过、zlib
  流正常结束、扫描行数与 IHDR 声明的高度一致，用于补扫图整图核验。

另提供 :func:`build_png`，把若干重建后的像素行重新编码为合规灰度 PNG
（统一使用 filter None，保证输出像素与输入逐字节一致）。
"""

from __future__ import annotations

import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ALLOWED_CHUNKS = (b"IHDR", b"IDAT", b"IEND")


class PNGError(Exception):
    """所有解析错误的基类，category 供界面与测试稳定识别。"""

    category = "parse_error"

    def __init__(self, message: str, category: str | None = None):
        super().__init__(message)
        if category is not None:
            self.category = category


class BadMagic(PNGError):
    category = "bad_magic"


class IllegalChunk(PNGError):
    category = "illegal_chunk"


class CRCMismatch(PNGError):
    category = "crc_failed"


class Truncated(PNGError):
    category = "truncated"


class UnsupportedImage(PNGError):
    category = "unsupported"


class DecodeError(PNGError):
    category = "decode_error"


def paeth(a: int, b: int, c: int) -> int:
    """PNG 规范的 Paeth 预测函数。"""
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


# --------------------------------------------------------------------------- #
# 扫描行反过滤
# --------------------------------------------------------------------------- #
class RowReconstructor:
    """从解压后的过滤字节流里逐条取出重建像素行。"""

    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height
        self.stride = width + 1
        self._pending = bytearray()
        self._prev_row = b""
        self.rows: list[bytes] = []

    def feed(self, inflated: bytes) -> None:
        if inflated:
            self._pending.extend(inflated)
        while len(self._pending) >= self.stride:
            if len(self.rows) >= self.height:
                raise DecodeError("解压出的扫描行多于 IHDR 声明的高度")
            filter_type = self._pending[0]
            raw = bytes(self._pending[1:self.width + 1])
            row = self._reconstruct(filter_type, raw)
            del self._pending[:self.stride]
            self._prev_row = row
            self.rows.append(row)

    @property
    def pending(self) -> bytes:
        """已解压但尚不足以凑成一整行的字节。"""
        return bytes(self._pending)

    def _reconstruct(self, filter_type: int, raw: bytes) -> bytes:
        width = self.width
        prev = self._prev_row
        out = bytearray(width)

        if filter_type == 0:  # None
            out[:] = raw
        elif filter_type == 1:  # Sub
            for i in range(width):
                left = out[i - 1] if i >= 1 else 0
                out[i] = (raw[i] + left) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(width):
                out[i] = (raw[i] + (prev[i] if prev else 0)) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(width):
                left = out[i - 1] if i >= 1 else 0
                up = prev[i] if prev else 0
                out[i] = (raw[i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(width):
                a = out[i - 1] if i >= 1 else 0
                b = prev[i] if prev else 0
                c = prev[i - 1] if (prev and i >= 1) else 0
                out[i] = (raw[i] + paeth(a, b, c)) & 0xFF
        else:
            raise DecodeError(f"未知的 PNG 行过滤类型：{filter_type}")
        return bytes(out)


# --------------------------------------------------------------------------- #
# 块结构处理
# --------------------------------------------------------------------------- #
def _parse_ihdr(data: bytes) -> tuple[int, int]:
    if len(data) != 13:
        raise IllegalChunk(f"IHDR 块长度非法：应为 13 字节，实际 {len(data)}")
    (width, height, depth, color, compression, filter_method,
     interlace) = struct.unpack(">IIBBBBB", data)
    if width == 0 or height == 0:
        raise UnsupportedImage("图像宽高必须大于 0")
    if depth != 8:
        raise UnsupportedImage(f"仅支持 8 位灰度图像，收到位深 {depth}")
    if color != 0:
        raise UnsupportedImage(f"仅支持灰度图像（color type 0），收到类型 {color}")
    if compression != 0 or filter_method != 0:
        raise UnsupportedImage("仅支持 PNG 标准压缩/过滤方法（取值 0）")
    if interlace != 0:
        raise UnsupportedImage("不支持隔行扫描（Adam7）图像，请改用非隔行 PNG")
    return width, height


def _check_chunk_order(ctype: bytes, *, seen_ihdr: bool,
                       seen_idat: bool, seen_iend: bool) -> None:
    if ctype == b"IHDR":
        if seen_ihdr:
            raise IllegalChunk("IHDR 块只允许出现一次")
        if seen_idat:
            raise IllegalChunk("IHDR 必须位于 IDAT 之前")
    elif ctype == b"IDAT":
        if not seen_ihdr:
            raise IllegalChunk("IDAT 不允许出现在 IHDR 之前")
        if seen_iend:
            raise IllegalChunk("IEND 之后不允许再出现 IDAT")
    else:  # IEND
        if not seen_idat:
            raise IllegalChunk("IEND 之前缺少 IDAT 图像数据")
        if seen_iend:
            raise IllegalChunk("IEND 块只允许出现一次")


def _read_header_and_first_chunk_info(data: bytes, pos: int):
    """读取块头（长度+类型），返回 (length, ctype, new_pos)；字节不足返回 None。"""
    if pos + 8 > len(data):
        return None
    length = struct.unpack(">I", data[pos:pos + 4])[0]
    ctype = bytes(data[pos + 4:pos + 8])
    return length, ctype, pos + 8


# --------------------------------------------------------------------------- #
# 残件解析（容忍模式）
# --------------------------------------------------------------------------- #
def parse_residual(data: bytes) -> dict:
    """解析尾部截断的残件 PNG，保留从图首可完整还原的全部像素行。

    规则：
      * PNG 签名、IHDR 必须完整且通过校验；
      * 只消费**整条到齐且 CRC 通过**的块，IDAT 数据按顺序送入 zlib；
      * 块在数据或 CRC 中途截断：停止解析，已还原的行照常返回；
      * 块完整但 CRC 不符：抛 :class:`CRCMismatch`，不保留任何行；
      * 结尾带 IEND 且行数恰好等于声明高度：视为“已无缺行”。
    """
    if len(data) < 8 or data[:8] != PNG_SIGNATURE:
        raise BadMagic("PNG 魔数错误，收到的不是 PNG 文件")

    pos = 8
    info = _read_header_and_first_chunk_info(data, pos)
    if info is None:
        raise Truncated("IHDR 块尚未到齐，文件在头部即被截断")
    length, ctype, pos = info
    if ctype != b"IHDR":
        raise IllegalChunk(f"首个块必须是 IHDR，实际为 {ctype.decode('ascii', 'replace')!r}")
    if pos + length + 4 > len(data):
        raise Truncated("IHDR 块不完整，无法读取图像参数")
    ihdr_data = data[pos:pos + length]
    _verify_crc(data, ctype, ihdr_data, data[pos + length:pos + length + 4])
    width, height = _parse_ihdr(ihdr_data)
    pos += length + 4

    reconstructor = RowReconstructor(width, height)
    decomp = zlib.decompressobj()
    seen_idat = False
    seen_iend = False
    idat_verified = 0

    while pos < len(data):
        info = _read_header_and_first_chunk_info(data, pos)
        if info is None:
            break  # 块头不完整：尾部截断，停止
        length, ctype, body_pos = info
        if ctype not in ALLOWED_CHUNKS:
            raise IllegalChunk(
                f"出现不允许的块 {ctype.decode('ascii', 'replace')!r}，"
                "本应用仅接受 IHDR/IDAT/IEND"
            )
        _check_chunk_order(ctype, seen_ihdr=True, seen_idat=seen_idat,
                           seen_iend=seen_iend)

        body_end = body_pos + length
        crc_end = body_end + 4
        if crc_end > len(data):
            # 块体或 CRC 未到齐：尾部截断。未通过完整 CRC 的字节一律不使用。
            break

        body = data[body_pos:body_end]
        _verify_crc(data, ctype, body, data[body_end:crc_end])
        pos = crc_end

        if ctype == b"IDAT":
            seen_idat = True
            idat_verified += 1
            try:
                inflated = decomp.decompress(body)
            except zlib.error as exc:
                raise DecodeError(f"IDAT 解压失败：{exc}") from exc
            reconstructor.feed(inflated)
        else:  # IEND（此时 CRC 已通过、顺序已校验）
            seen_iend = True
            break

    if seen_iend:
        # 完整结束的文件：zlib 流与行数必须自洽，否则属于损坏文件而非残件
        _check_stream_closed(decomp, reconstructor)
        if len(reconstructor.rows) != height:
            raise Truncated(
                f"像素行数不完整：仅 {len(reconstructor.rows)}/{height} 行"
            )
        complete = True
    else:
        complete = False

    rows = reconstructor.rows
    return {
        "width": width,
        "height": height,
        "rows": rows,
        "kept_rows": len(rows),
        "missing_rows": height - len(rows),
        "next_row": len(rows) + 1,        # 行号从 1 起算
        "complete": complete,
        "idat_verified": idat_verified,
    }


def _verify_crc(data: bytes, ctype: bytes, body: bytes, crc_bytes: bytes) -> None:
    (declared,) = struct.unpack(">I", crc_bytes)
    actual = zlib.crc32(ctype + body) & 0xFFFFFFFF
    if declared != actual:
        raise CRCMismatch(
            f"{ctype.decode('ascii', 'replace')} 块校验失败：声明值 "
            f"0x{declared:08X}，实际 0x{actual:08X}"
        )


def _check_stream_closed(decomp: "zlib.decompressobj",
                         reconstructor: RowReconstructor) -> None:
    if not decomp.eof:
        raise Truncated("IDAT 中的 zlib 数据流未正常结束，文件被截断")
    if decomp.unused_data:
        raise DecodeError("IDAT 中的 zlib 流带有多余字节")
    if reconstructor.pending:
        raise Truncated("最后一条扫描行不完整，文件被截断")


# --------------------------------------------------------------------------- #
# 整图严格解析（补扫图核验）
# --------------------------------------------------------------------------- #
def parse_strict(data: bytes) -> dict:
    """整图核验：结构、全部 CRC、zlib 流、行数全部通过才返回。"""
    result = parse_residual(data)
    if not result["complete"]:
        raise Truncated("文件在 IEND 块之前结束，不是完整 PNG")
    # 残件解析在 IEND 分支已校验 zlib 收尾与行数，这里再做一次显式断言
    if result["kept_rows"] != result["height"]:
        raise Truncated(
            f"像素行数不完整：仅 {result['kept_rows']}/{result['height']} 行"
        )
    return result


# --------------------------------------------------------------------------- #
# 重新编码
# --------------------------------------------------------------------------- #
def _chunk(ctype: bytes, body: bytes) -> bytes:
    return (
        struct.pack(">I", len(body))
        + ctype
        + body
        + struct.pack(">I", zlib.crc32(ctype + body) & 0xFFFFFFFF)
    )


def build_png(width: int, rows: list[bytes]) -> bytes:
    """把重建后的像素行编码为非隔行 8 位灰度 PNG（每行 filter None）。"""
    if not rows:
        raise ValueError("至少需要一条像素行才能编码 PNG")
    if any(len(row) != width for row in rows):
        raise ValueError("存在宽度与声明宽度不一致的像素行")
    ihdr = struct.pack(">IIBBBBB", width, len(rows), 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rows)
    payload = zlib.compress(raw, level=6)
    out = bytearray(PNG_SIGNATURE)
    out += _chunk(b"IHDR", ihdr)
    # 单块 IDAT 即可，输入约束下体积可控
    out += _chunk(b"IDAT", payload)
    out += _chunk(b"IEND", b"")
    return bytes(out)
