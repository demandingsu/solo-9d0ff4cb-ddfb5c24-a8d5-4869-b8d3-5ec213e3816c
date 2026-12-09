"""长幅图纸断电残件补扫服务（仅依赖 Python 标准库）。

流程：
  1. 值班员上传尾部截断的残件 PNG，服务端只用通过 CRC 的连续 IDAT 还原图首
     像素行，页面标出第一条需要补扫的行（行号从 1 起算）。
  2. 值班员填写补扫起始行并上传补扫 PNG，无需重传残件。
  3. 补扫图通过整图核验，且起始行、宽度、行数与残件缺行对得上，才允许下载
     原尺寸完整 PNG；两段像素与各自来源逐字节一致。
  4. 残件存在完整但未通过校验的块、没有可保留的行，或已无缺行时，页面说明原因；
     补扫失败可换图重试。

接口：
  GET  /                          页面
  POST /api/residual              上传残件（multipart/form-data，字段 residual）
  GET  /api/state                 查询当前会话状态
  POST /api/rescan                上传补扫图（multipart，字段 rescan + start_row）
  GET  /api/result?download=1     下载合并后的原尺寸完整 PNG
  POST /api/reset                 清空当前会话，开始处理下一张残件
  GET  /api/archive?download=1    原归档接口：始终返回上一张归档图
  GET  /api/samples/<name>        本地样图
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .png_parser import (
    PNGError,
    build_png,
    parse_residual,
    parse_strict,
)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(APP_DIR, "web")
PROJECT_ROOT = os.path.dirname(APP_DIR)
SAMPLES_DIR = os.path.join(PROJECT_ROOT, "samples")
DATA_DIR = os.environ.get("APP_DATA_DIR", os.path.join(PROJECT_ROOT, "data"))
ARCHIVE_PATH = os.path.join(DATA_DIR, "current.png")
SEED_ARCHIVE = os.path.join(SAMPLES_DIR, "seed.png")

MAX_UPLOAD_BYTES = 64 * 1024 * 1024
SESSION_TTL = 60 * 60
COOKIE_NAME = "sheet_session"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".png": "image/png",
}

# category -> 面向值班员的中文说明
ERROR_MESSAGES = {
    "bad_magic": "PNG 魔数错误：文件头不是合法的 PNG 签名，无法保留任何像素行。",
    "illegal_chunk": "数据块非法：存在 IHDR/IDAT/IEND 之外的块，或块顺序、长度不合法。",
    "crc_failed": "残件中存在完整但未通过 CRC 校验的块，按规定不能保留任何像素行，请重新获取残件。",
    "truncated": "文件截断且无法还原出可用的像素行，请重新获取残件。",
    "unsupported": "图像格式不受支持：本服务只接受非隔行 8 位灰度 PNG。",
    "decode_error": "IDAT 图像数据解码失败，无法还原像素行。",
    "parse_error": "PNG 解析失败，无法还原像素行。",
    "too_large": "上传文件超过允许的最大体积。",
    "bad_request": "请求内容不符合要求。",
    "no_residual": "当前会话还没有可用的残件，请先上传残件 PNG。",
    "rescan_failed": "补扫图核验未通过，请换图后重试。",
}


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #
class Session:
    """一次残件补扫任务的服务端状态（残件只存内存，不要求客户端重传）。"""

    def __init__(self, sid: str):
        self.sid = sid
        self.created = time.time()
        self.last_active = time.time()
        self.lock = threading.RLock()

        # 残件解析结果
        self.width: int | None = None
        self.height: int | None = None
        self.kept_rows: list[bytes] = []
        self.kept_count = 0
        self.idat_verified = 0

        # 任务阶段：empty / awaiting_rescan / terminal_error / complete
        self.stage = "empty"
        self.message = ""
        self.error_category: str | None = None

        # 合并结果
        self.result_png: bytes | None = None
        self.merged_rows: list[bytes] = []
        self.rescan_rows: list[bytes] = []
        self.rescan_start: int | None = None
        self.rescan_attempts = 0
        self.last_rescan_error: str | None = None

    def touch(self) -> None:
        self.last_active = time.time()

    def public_state(self) -> dict:
        with self.lock:
            state = {
                "stage": self.stage,
                "message": self.message,
                "error_category": self.error_category,
                "rescan_attempts": self.rescan_attempts,
                "last_rescan_error": self.last_rescan_error,
            }
            if self.stage in ("awaiting_rescan", "complete"):
                state.update({
                    "width": self.width,
                    "height": self.height,
                    "kept_rows": self.kept_count,
                    "missing_rows": self.height - self.kept_count,
                    "next_row": self.kept_count + 1,
                    "idat_verified": self.idat_verified,
                })
            if self.stage == "complete":
                state.update({
                    "rescan_start": self.rescan_start,
                    "rescan_rows": len(self.rescan_rows),
                    "result_ready": self.result_png is not None,
                })
            return state

    def reset(self) -> None:
        with self.lock:
            self.__init__(self.sid)  # type: ignore[misc]


class SessionRegistry:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self) -> Session:
        sid = uuid.uuid4().hex
        session = Session(sid)
        with self._lock:
            self._sessions[sid] = session
        return session

    def get(self, sid: str | None) -> Session | None:
        if not sid:
            return None
        with self._lock:
            return self._sessions.get(sid)

    def reap(self) -> None:
        now = time.time()
        with self._lock:
            dead = [sid for sid, s in self._sessions.items()
                    if now - s.last_active > SESSION_TTL]
            for sid in dead:
                del self._sessions[sid]


REGISTRY = SessionRegistry()


class MultipartForm:
    """最小 multipart/form-data 解析结果，只实现本服务用到的访问方式。"""

    def __init__(self) -> None:
        self._fields: dict[str, str] = {}
        self._files: dict[str, "FileItem"] = {}

    def __contains__(self, name: str) -> bool:
        return name in self._fields or name in self._files

    def __getitem__(self, name: str) -> "FileItem":
        return self._files[name]

    def getvalue(self, name: str) -> str | None:
        return self._fields.get(name)


class FileItem:
    def __init__(self, filename: str, value: bytes):
        self.filename = filename
        self.value = value


def parse_multipart_body(body: bytes, content_type: str) -> MultipartForm | None:
    """仅依赖标准库解析 multipart/form-data；畸形请求返回 None。"""
    marker = "bound="
    idx = content_type.find("boundary=")
    if idx < 0:
        return None
    boundary = content_type[idx + len("boundary="):].strip().strip('"')
    if not boundary:
        return None
    delim = b"--" + boundary.encode("latin-1")
    form = MultipartForm()
    # 按边界切分；第一段是前导（通常为空），最后一段是 "--" 收尾
    parts = body.split(delim)
    for part in parts[1:-1]:
        if part[:2] == b"--":
            break  # 收尾边界
        if part[:2] == b"\r\n":
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        header_blob, _, payload = part.partition(b"\r\n\r\n")
        if not _:
            continue
        headers = {}
        for line in header_blob.split(b"\r\n"):
            if b":" in line:
                key, _, value = line.partition(b":")
                headers[key.decode("latin-1").lower().strip()] = value.decode(
                    "latin-1").strip()
        disposition = headers.get("content-disposition", "")
        name = None
        filename = None
        for token in disposition.split(";"):
            token = token.strip()
            if token.startswith("name="):
                name = token[5:].strip('"')
            elif token.startswith("filename="):
                filename = token[9:].strip('"')
        if not name:
            continue
        if filename is not None:
            form._files[name] = FileItem(filename, payload)
        else:
            form._fields[name] = payload.decode("utf-8", errors="replace")
    return form


def ensure_archive_seed() -> None:
    """数据卷首次启动时，用内置样图作为“上一张归档图”。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(ARCHIVE_PATH) and os.path.exists(SEED_ARCHIVE):
        with open(SEED_ARCHIVE, "rb") as src, open(ARCHIVE_PATH + ".tmp", "wb") as dst:
            dst.write(src.read())
        os.replace(ARCHIVE_PATH + ".tmp", ARCHIVE_PATH)


# --------------------------------------------------------------------------- #
# HTTP 处理
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "SheetRescan/1.0"

    def log_message(self, fmt: str, *args) -> None:
        print("[%s] %s" % (self.log_date_time_string(), fmt % args))

    # -- 小工具 ----------------------------------------------------------- #
    def _json(self, payload: dict, status: int = HTTPStatus.OK,
              extra_headers: dict | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _error_json(self, status: int, message: str,
                    category: str = "bad_request", extra: dict | None = None) -> None:
        payload = {"ok": False, "category": category, "message": message}
        if extra:
            payload.update(extra)
        self._json(payload, status)

    def _static(self, rel_path: str) -> None:
        target = os.path.normpath(os.path.join(WEB_DIR, rel_path))
        if not target.startswith(WEB_DIR + os.sep) or not os.path.isfile(target):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        ext = os.path.splitext(target)[1]
        with open(target, "rb") as f:
            body = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _get_session(self, create: bool = False) -> tuple[Session, bool]:
        """按 Cookie 取会话；create=True 时不存在则新建并随响应种 Cookie。"""
        cookie = self.headers.get("Cookie", "")
        sid = None
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME:
                sid = value
                break
        session = REGISTRY.get(sid)
        if session is None and create:
            session = REGISTRY.create()
            self._session_cookie = session.sid  # type: ignore[attr-defined]
        if session is not None:
            session.touch()
        return session, session is not None and sid == getattr(self, "_session_cookie", None)

    def _read_body(self) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._error_json(HTTPStatus.LENGTH_REQUIRED, "缺少合法的 Content-Length")
            return None
        if length <= 0:
            self._error_json(HTTPStatus.BAD_REQUEST, "请求体为空")
            return None
        if length > MAX_UPLOAD_BYTES:
            self._error_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                             ERROR_MESSAGES["too_large"], "too_large")
            return None
        return self.rfile.read(length)

    def _parse_multipart(self, body: bytes) -> MultipartForm | None:
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            self._error_json(HTTPStatus.BAD_REQUEST,
                             "请使用 multipart/form-data 表单上传文件", "bad_request")
            return None
        form = parse_multipart_body(body, content_type)
        if form is None:
            self._error_json(HTTPStatus.BAD_REQUEST, "表单解析失败：缺少合法 boundary",
                             "bad_request")
            return None
        return form

    def _json_with_cookie(self, payload: dict, status: int = HTTPStatus.OK) -> None:
        headers = None
        new_sid = getattr(self, "_session_cookie", None)
        if new_sid:
            headers = {"Set-Cookie":
                       f"{COOKIE_NAME}={new_sid}; Path=/; HttpOnly; SameSite=Lax"}
        self._json(payload, status, extra_headers=headers)

    # -- 路由 ------------------------------------------------------------- #
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path in ("/app.js", "/styles.css"):
            return self._static(path.lstrip("/"))
        if path == "/api/health":
            return self._json({"ok": True})
        if path == "/api/state":
            session, _ = self._get_session()
            if session is None:
                return self._json({"ok": True, "stage": "empty"})
            return self._json({"ok": True, **session.public_state()})
        if path == "/api/result":
            return self._serve_result(as_download=query.get("download", ["0"])[0] == "1")
        if path == "/api/archive":
            return self._serve_archive(as_download=query.get("download", ["0"])[0] == "1")
        if path.startswith("/api/samples/"):
            return self._serve_sample(path[len("/api/samples/"):])
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/reset":
            session, _ = self._get_session(create=True)
            session.reset()
            return self._json_with_cookie({"ok": True, **session.public_state()})
        if path == "/api/residual":
            return self._handle_residual()
        if path == "/api/rescan":
            return self._handle_rescan()
        self.send_error(HTTPStatus.NOT_FOUND)

    # -- 残件上传 --------------------------------------------------------- #
    def _handle_residual(self) -> None:
        session, _ = self._get_session(create=True)
        body = self._read_body()
        if body is None:
            return
        form = self._parse_multipart(body)
        if form is None:
            return
        item = form["residual"] if "residual" in form else None
        if item is None or not getattr(item, "filename", None) or not item.value:
            return self._error_json(HTTPStatus.BAD_REQUEST,
                                    "表单缺少 residual 文件字段", "bad_request")
        data = item.value
        if len(data) > MAX_UPLOAD_BYTES:
            return self._error_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                                    ERROR_MESSAGES["too_large"], "too_large")

        with session.lock:
            session.reset()
            session.touch()
            try:
                result = parse_residual(data)
            except PNGError as exc:
                session.stage = "terminal_error"
                session.error_category = exc.category
                session.message = ERROR_MESSAGES.get(exc.category, str(exc))
                session.message = f"{session.message}（{exc}）"
                return self._json_with_cookie(
                    {"ok": False, "category": exc.category,
                     "message": session.message,
                     "state": session.public_state()},
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                )

            if result["complete"]:
                session.stage = "terminal_error"
                session.error_category = "no_missing_rows"
                session.message = ("残件本身已是完整 PNG：IHDR 声明的 "
                                   f"{result['height']} 行全部可还原，已无缺行，无需补扫。")
                return self._json_with_cookie(
                    {"ok": False, "category": "no_missing_rows",
                     "message": session.message,
                     "state": session.public_state()},
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                )

            if result["kept_rows"] == 0:
                session.stage = "terminal_error"
                session.error_category = "no_kept_rows"
                session.message = ("残件没有可保留的像素行：通过 CRC 校验的连续 IDAT "
                                   "块尚不足以还原完整的一行，请重新获取残件。")
                return self._json_with_cookie(
                    {"ok": False, "category": "no_kept_rows",
                     "message": session.message,
                     "state": session.public_state()},
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                )

            session.width = result["width"]
            session.height = result["height"]
            session.kept_rows = result["rows"]
            session.kept_count = result["kept_rows"]
            session.idat_verified = result["idat_verified"]
            session.stage = "awaiting_rescan"
            session.message = (
                f"残件解析完成：从图首保留 {session.kept_count}/{session.height} 行，"
                f"第一条需要补扫的是第 {session.kept_count + 1} 行。"
            )
            return self._json_with_cookie(
                {"ok": True, "state": session.public_state(), "message": session.message}
            )

    # -- 补扫上传 --------------------------------------------------------- #
    def _handle_rescan(self) -> None:
        session, _ = self._get_session()
        if session is None:
            return self._error_json(HTTPStatus.NOT_FOUND,
                                    ERROR_MESSAGES["no_residual"], "no_residual")
        body = self._read_body()
        if body is None:
            return
        form = self._parse_multipart(body)
        if form is None:
            return

        with session.lock:
            session.touch()
            if session.stage != "awaiting_rescan":
                return self._error_json(
                    HTTPStatus.CONFLICT,
                    "当前会话不接受补扫：请先上传可还原出像素行的残件。",
                    session.error_category or "bad_request",
                    extra={"state": session.public_state()},
                )

            start_value = form.getvalue("start_row")
            try:
                start_row = int(start_value)
            except (TypeError, ValueError):
                return self._rescan_failure(
                    session, "起始行必须是 1 起算的正整数，请重新填写。")
            expected_start = session.kept_count + 1
            if start_row != expected_start:
                return self._rescan_failure(
                    session,
                    f"起始行对不上：残件保留了前 {session.kept_count} 行，"
                    f"补扫必须从第 {expected_start} 行开始，本次填的是第 {start_row} 行。",
                )

            item = form["rescan"] if "rescan" in form else None
            if item is None or not getattr(item, "filename", None) or not item.value:
                return self._rescan_failure(session, "表单缺少 rescan 补扫 PNG 文件。")
            data = item.value
            if len(data) > MAX_UPLOAD_BYTES:
                return self._rescan_failure(session, ERROR_MESSAGES["too_large"])

            try:
                rescanned = parse_strict(data)
            except PNGError as exc:
                return self._rescan_failure(
                    session,
                    f"补扫图未通过整图核验（{exc.category}）：{exc}",
                )

            if rescanned["width"] != session.width:
                return self._rescan_failure(
                    session,
                    f"宽度对不上：残件宽 {session.width} 像素，"
                    f"补扫图宽 {rescanned['width']} 像素。",
                )
            needed = session.height - session.kept_count
            if rescanned["height"] != needed:
                return self._rescan_failure(
                    session,
                    f"行数对不上：还缺 {needed} 行，补扫图却含 {rescanned['height']} 行。",
                )
            if len(rescanned["rows"]) != needed:
                return self._rescan_failure(
                    session,
                    f"行数对不上：补扫图仅还原出 {len(rescanned['rows'])} 行，"
                    f"需要 {needed} 行。",
                )

            # 全部核验通过：两段像素与各自来源一致，拼回原尺寸整图
            merged_rows = list(session.kept_rows) + list(rescanned["rows"])
            result_png = build_png(session.width, merged_rows)

            session.rescan_rows = rescanned["rows"]
            session.rescan_start = start_row
            session.merged_rows = merged_rows
            session.result_png = result_png
            session.stage = "complete"
            session.last_rescan_error = None
            session.message = (
                f"补扫核验通过：补扫 {len(rescanned['rows'])} 行（第 {start_row} 行起）"
                f"与残件保留的 {session.kept_count} 行拼接，"
                f"完整图尺寸 {session.width}×{session.height}，可下载。"
            )
            return self._json(
                {"ok": True, "message": session.message,
                 "state": session.public_state()}
            )

    def _rescan_failure(self, session: Session, message: str,
                        status: int = HTTPStatus.UNPROCESSABLE_ENTITY) -> None:
        # 持 session.lock 调用；会话保持 awaiting_rescan，允许换图重试
        session.rescan_attempts += 1
        session.last_rescan_error = message
        self._json(
            {"ok": False, "category": "rescan_failed", "message": message,
             "state": session.public_state()},
            status,
        )

    # -- 结果与归档下载 --------------------------------------------------- #
    def _serve_result(self, as_download: bool) -> None:
        session, _ = self._get_session()
        if session is None or session.stage != "complete" or session.result_png is None:
            return self._error_json(HTTPStatus.NOT_FOUND,
                                    "还没有可下载的完整 PNG：请先完成残件与补扫核验。",
                                    "not_ready")
        body = session.result_png
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        disposition = "attachment" if as_download else "inline"
        self.send_header("Content-Disposition",
                         f'{disposition}; filename="completed.png"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_archive(self, as_download: bool) -> None:
        if not os.path.exists(ARCHIVE_PATH):
            return self._error_json(HTTPStatus.SERVICE_UNAVAILABLE, "暂无归档图")
        with open(ARCHIVE_PATH, "rb") as f:
            body = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        disposition = "attachment" if as_download else "inline"
        self.send_header("Content-Disposition",
                         f'{disposition}; filename="current.png"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_sample(self, name: str) -> None:
        target = os.path.normpath(os.path.join(SAMPLES_DIR, name))
        if not target.startswith(SAMPLES_DIR + os.sep) or not os.path.isfile(target):
            return self.send_error(HTTPStatus.NOT_FOUND)
        with open(target, "rb") as f:
            body = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    ensure_archive_seed()
    port = int(os.environ.get("PORT", "8000"))

    def reaper_loop() -> None:
        while True:
            time.sleep(60)
            try:
                REGISTRY.reap()
            except Exception as exc:  # 回收线程不能死
                print("reaper error:", exc)

    threading.Thread(target=reaper_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(f"长幅图纸补扫服务监听 0.0.0.0:{port}，数据目录 {DATA_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
