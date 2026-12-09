#!/usr/bin/env python3
"""端到端自检：对运行中的服务执行残件补扫全部规定场景。

用法： python3 -I tools/selfcheck.py [base_url]
"""

from __future__ import annotations

import json
import os
import struct
import sys
import urllib.error
import urllib.request
import uuid
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.normpath(os.path.join(HERE, "..", "samples"))
BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


class Client:
    """带 Cookie 罐的 HTTP 客户端，模拟同一个值班员浏览器会话。"""

    def __init__(self) -> None:
        self.cookie: str | None = None

    def request(self, method: str, url: str,
                body: bytes | None = None,
                content_type: str | None = None):
        headers = {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
                self._absorb_cookie(resp.headers.get_all("Set-Cookie") or [])
                return resp.status, data
        except urllib.error.HTTPError as exc:
            self._absorb_cookie(exc.headers.get_all("Set-Cookie") or [])
            return exc.code, exc.read()

    def _absorb_cookie(self, cookies: list[str]) -> None:
        for raw in cookies:
            pair = raw.split(";", 1)[0]
            if pair.startswith("sheet_session="):
                self.cookie = pair

    def get_json(self, path: str) -> dict:
        status, body = self.request("GET", BASE + path)
        assert status == 200, body
        return json.loads(body)

    def post_json(self, path: str) -> dict:
        status, body = self.request("POST", BASE + path)
        return {"status": status, **json.loads(body)}

    def post_multipart(self, path: str, fields: dict, files: dict) -> dict:
        boundary = "----sheetboundary" + uuid.uuid4().hex
        chunks: list[bytes] = []
        for name, value in fields.items():
            chunks.append(f"--{boundary}\r\n".encode())
            chunks.append(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            )
            chunks.append(str(value).encode() + b"\r\n")
        for name, (filename, data) in files.items():
            chunks.append(f"--{boundary}\r\n".encode())
            chunks.append(
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n'.encode()
            )
            chunks.append(b"Content-Type: image/png\r\n\r\n")
            chunks.append(data)
            chunks.append(b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode())
        body = b"".join(chunks)
        status, raw = self.request(
            "POST", BASE + path, body,
            content_type=f"multipart/form-data; boundary={boundary}",
        )
        return {"status": status, **json.loads(raw)}

    def get_bytes(self, path: str):
        return self.request("GET", BASE + path)


def sample(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as f:
        return f.read()


# --------------------------------------------------------------------------- #
def parse_png_info(png: bytes) -> tuple[int, int]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    length = struct.unpack(">I", png[8:12])[0]
    ctype = png[12:16]
    assert ctype == b"IHDR" and length == 13
    width, height = struct.unpack(">II", png[16:24])
    return width, height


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


def main() -> None:
    full = sample("drawing.png")
    residual_bytes = sample("drawing-truncated.png")
    rescan_bytes = sample("drawing-rescan.png")
    bad_crc_bytes = sample("drawing-bad-crc.png")
    bad_magic_bytes = sample("bad-magic.png")

    print("== 1. 健康检查与原归档接口 ==")
    c = Client()
    status, body = c.request("GET", BASE + "/api/health")
    check("健康检查 200", status == 200)
    status, archive = c.get_bytes("/api/archive")
    check("/api/archive 始终可下载 PNG",
          status == 200 and archive[:8] == b"\x89PNG\r\n\x1a\n")

    print("== 2. 残件上传：标出第一条补扫行 ==")
    resp = c.post_multipart("/api/residual", {},
                            {"residual": ("drawing-truncated.png", residual_bytes)})
    state = resp["state"]
    check("残件上传 200 且进入待补扫阶段",
          resp["status"] == 200 and resp["ok"] and state["stage"] == "awaiting_rescan",
          json.dumps(resp, ensure_ascii=False))
    kept = state["kept_rows"]
    check("第一条补扫行 = 保留行数 + 1（从 1 起算）",
          state["next_row"] == kept + 1 and state["missing_rows"] == 260 - kept)
    check("残件宽高来自 IHDR", state["width"] == 120 and state["height"] == 260)
    check("页面状态可经 /api/state 恢复",
          c.get_json("/api/state")["stage"] == "awaiting_rescan")

    print("== 3. 起始行错误被拒，且可换图重试 ==")
    resp = c.post_multipart(
        "/api/rescan",
        {"start_row": kept},  # 故意小 1
        {"rescan": ("drawing-rescan.png", rescan_bytes)},
    )
    check("起始行对不上时拒绝（422）",
          resp["status"] == 422 and resp["category"] == "rescan_failed")
    check("失败后仍处于待补扫、保留尝试次数",
          resp["state"]["stage"] == "awaiting_rescan"
          and resp["state"]["rescan_attempts"] == 1)

    print("== 4. 宽度不匹配被拒 ==")
    # 手工造一张宽度不同但高度等于缺行数的灰度 PNG
    missing = 260 - kept
    ihdr = struct.pack(">IIBBBBB", 60, missing, 8, 0, 0, 0, 0)

    def chk(t: bytes, d: bytes) -> bytes:
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF))

    payload = zlib.compress(b"\x00" * (61 * missing))
    narrow = (b"\x89PNG\r\n\x1a\n" + chk(b"IHDR", ihdr)
              + chk(b"IDAT", payload) + chk(b"IEND", b""))
    resp = c.post_multipart(
        "/api/rescan", {"start_row": kept + 1},
        {"rescan": ("narrow.png", narrow)},
    )
    check("宽度对不上时拒绝", resp["status"] == 422 and "宽度" in resp["message"])

    print("== 5. 行数不匹配被拒（可继续重试）==")
    bad_h_ihdr = struct.pack(">IIBBBBB", 120, missing + 1, 8, 0, 0, 0, 0)
    payload2 = zlib.compress(b"\x00" * (121 * (missing + 1)))
    tall = (b"\x89PNG\r\n\x1a\n" + chk(b"IHDR", bad_h_ihdr)
            + chk(b"IDAT", payload2) + chk(b"IEND", b""))
    resp = c.post_multipart(
        "/api/rescan", {"start_row": kept + 1},
        {"rescan": ("tall.png", tall)},
    )
    check("行数对不上时拒绝", resp["status"] == 422 and "行数" in resp["message"])
    check("多次失败后残件仍在、无需重传",
          c.get_json("/api/state")["stage"] == "awaiting_rescan")

    print("== 6. 补扫图整图核验失败（截断）被拒 ==")
    cut_rescan = rescan_bytes[:idat_ends(rescan_bytes)[0]]
    resp = c.post_multipart(
        "/api/rescan", {"start_row": kept + 1},
        {"rescan": ("cut.png", cut_rescan)},
    )
    check("截断补扫图整图核验失败", resp["status"] == 422
          and resp["category"] == "rescan_failed")

    print("== 7. 正确补扫通过并合并 ==")
    resp = c.post_multipart(
        "/api/rescan", {"start_row": kept + 1},
        {"rescan": ("drawing-rescan.png", rescan_bytes)},
    )
    check("补扫成功进入 complete",
          resp["status"] == 200 and resp["ok"]
          and resp["state"]["stage"] == "complete",
          json.dumps(resp, ensure_ascii=False))

    print("== 8. 下载原尺寸完整 PNG，像素与来源一致 ==")
    status, result_png = c.get_bytes("/api/result?download=1")
    check("结果下载 200 且为 PNG", status == 200
          and result_png[:8] == b"\x89PNG\r\n\x1a\n")
    w, h = parse_png_info(result_png)
    check("结果为原尺寸 120x260", (w, h) == (120, 260))
    # 与原完整图逐像素比对（重新编码 filter=None，解码后像素必须一致）
    sys.path.insert(0, os.path.dirname(HERE))
    from app.png_parser import parse_strict  # noqa: E402
    got_rows = parse_strict(result_png)["rows"]
    want_rows = parse_strict(full)["rows"]
    check("合并图像素与原完整图逐字节一致", got_rows == want_rows)
    # 两段分别与各自来源一致
    rescan_rows = parse_strict(rescan_bytes)["rows"]
    check("残件段与补扫段分别匹配来源",
          got_rows[:kept] == want_rows[:kept] and got_rows[kept:] == rescan_rows)
    check("未完成时 /api/result 不可访问（新会话）",
          Client().get_bytes("/api/result")[0] == 404)

    print("== 9. 完整块未通过 CRC：页面说明原因、无保留行 ==")
    c2 = Client()
    resp = c2.post_multipart(
        "/api/residual", {},
        {"residual": ("drawing-bad-crc.png", bad_crc_bytes)},
    )
    check("坏 CRC 残件返回 crc_failed",
          resp["status"] == 422 and resp["category"] == "crc_failed"
          and resp["state"]["stage"] == "terminal_error",
          json.dumps(resp, ensure_ascii=False))
    check("坏 CRC 会话不接受补扫",
          c2.post_multipart(
              "/api/rescan", {"start_row": 1},
              {"rescan": ("x.png", rescan_bytes)})["status"] == 409)

    print("== 10. 魔数错误：没有可保留的行 ==")
    c3 = Client()
    resp = c3.post_multipart(
        "/api/residual", {},
        {"residual": ("bad-magic.png", bad_magic_bytes)},
    )
    check("坏魔数返回 bad_magic 并说明原因",
          resp["status"] == 422 and resp["category"] == "bad_magic"
          and resp["state"]["stage"] == "terminal_error")

    print("== 11. 已无缺行（上传完整 PNG）说明原因 ==")
    c4 = Client()
    resp = c4.post_multipart(
        "/api/residual", {},
        {"residual": ("drawing.png", full)},
    )
    check("完整图被识别为无缺行",
          resp["status"] == 422 and resp["category"] == "no_missing_rows"
          and "无缺行" in resp["message"])

    print("== 12. 没有可保留行的残件说明原因 ==")
    ihdr_end = 8 + 8 + 13 + 4
    head_only = full[:ihdr_end + 20]   # IHDR 后仅 20 字节，第一个 IDAT 不完整
    c5 = Client()
    resp = c5.post_multipart(
        "/api/residual", {},
        {"residual": ("head-only.png", head_only)},
    )
    check("零保留行返回 no_kept_rows",
          resp["status"] == 422 and resp["category"] == "no_kept_rows"
          and resp["state"]["stage"] == "terminal_error",
          json.dumps(resp, ensure_ascii=False))

    print("== 13. 归档接口全程不受补扫流程影响 ==")
    status, archive_after = c.get_bytes("/api/archive")
    check("归档图始终可下载且未被补扫流程改写",
          status == 200 and archive_after == archive)

    print("== 14. 重置后可开始下一张任务 ==")
    resp = c.post_json("/api/reset")
    check("reset 回到 empty", resp["ok"] and resp["stage"] == "empty")

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
