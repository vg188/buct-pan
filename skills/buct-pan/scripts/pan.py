#!/usr/bin/env python3
"""School drive client. Secrets stay in a per-user cache, never in CLI arguments."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from urllib import error, parse, request

ORIGIN = "https://pan.buct.edu.cn"
BASE = ORIGIN + "/v1"
DEFAULT_CDP = "http://127.0.0.1:9333"


class PanError(Exception):
    def __init__(self, message, *, status=None, code=None, details=None):
        super().__init__(message)
        self.status, self.code, self.details = status, code, details


class AuthRequired(PanError):
    pass


@dataclass
class Session:
    token: str = field(repr=False)
    root_id: str
    user_id: str = ""

    @classmethod
    def from_browser(cls, value):
        if not isinstance(value, dict):
            return None
        token, root = value.get("token"), value.get("rootId")
        if not isinstance(token, str) or not token or not isinstance(root, str) or not root:
            return None
        return cls(token, root, str(value.get("userId") or ""))


def redact(value, secrets=()):
    """Redact nested secrets and query credentials without dropping useful metadata."""
    if isinstance(value, dict):
        return {
            k: "[REDACTED]" if str(k).lower() in {
                "token", "access_token", "share_access_token", "password", "new_password",
                "authorization", "verify", "ticket",
            } else redact(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(x, secrets) for x in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        # Servers sometimes return URLs in error messages. Never echo their credentials.
        import re
        return re.sub(
            r"(?i)([?&](?:token|access_token|share_access_token|password|verify|ticket)=)[^\s&#\"'<>]+",
            r"\1[REDACTED]", value,
        )
    return value


def state_dir():
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "Codex/buct-pan"
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "codex/buct-pan"


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # Protect both the encrypted cache and Chromium's own local storage.
        import csv
        current = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        sid = next(csv.reader(current.stdout.strip().splitlines()))[1]
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r",
             f"*{sid}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        path.chmod(0o700)


def dpapi(data, *, decrypt=False):
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    dst = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        fn = crypt.CryptUnprotectData
        fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        args = (ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst))
    else:
        fn = crypt.CryptProtectData
        fn.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        args = (ctypes.byref(src), "Codex school drive session", None, None, None, 1, ctypes.byref(dst))
    fn.restype = wintypes.BOOL
    if not fn(*args):
        raise PanError("Windows 会话加密/解密失败；请重新认证。")
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        kernel.LocalFree(ctypes.cast(dst.data, ctypes.c_void_p))


class SessionCache:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else state_dir()
        self.path = self.directory / ("session.dpapi" if os.name == "nt" else "session.json")

    def load(self):
        try:
            raw = self.path.read_bytes()
            if os.name == "nt":
                raw = dpapi(raw, decrypt=True)
            value = json.loads(raw)
            if value.get("origin") != ORIGIN or value.get("schema") != 1:
                return None
            return Session.from_browser(value)
        except (OSError, ValueError, PanError):
            return None

    def save(self, session):
        private_directory(self.directory)
        raw = json.dumps({
            "schema": 1, "origin": ORIGIN, "token": session.token,
            "rootId": session.root_id, "userId": session.user_id,
            "captured_at": int(time.time()),
        }, ensure_ascii=False).encode("utf-8")
        if os.name == "nt":
            raw = dpapi(raw)
        descriptor, name = tempfile.mkstemp(prefix="session-", dir=self.directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
            if os.name != "nt":
                temporary.chmod(0o600)
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def clear(self):
        self.path.unlink(missing_ok=True)


def remote_path(value, *, allow_root=True):
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        raise PanError("网盘路径必须是以 / 开头的绝对路径。")
    if any(part in {".", ".."} for part in value.split("/")):
        raise PanError("网盘路径不能含 . 或 .. 路径段。")
    if not allow_root and not value.strip("/"):
        raise PanError("此操作需要文件或子目录路径，不能使用空间根目录。")
    return value


def identifier(value):
    if not value or str(value) in {".", ".."} or "/" in str(value) or "\x00" in str(value):
        raise PanError("资源 ID 为空或格式不正确。")
    return parse.quote(str(value), safe="")


class SameOriginRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = parse.urlsplit(newurl)
        if (target.scheme, target.netloc) != ("https", "pan.buct.edu.cn"):
            raise PanError("接口重定向到网盘域名之外；已停止，避免转发 token。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Pan:
    def __init__(self, session, root_id=None, *, refresh=None, opener=None, timeout=60):
        self.session = session
        self.root_id = session.root_id if root_id is None else root_id
        identifier(self.root_id)
        self.refresh = refresh
        self.request_secrets = {session.token}
        self.opener = opener or request.build_opener(SameOriginRedirect())
        self.timeout = timeout

    def _url(self, path, params=()):
        values = list(params.items()) if isinstance(params, dict) else list(params)
        self.request_secrets.add(self.session.token)
        self.request_secrets.update(str(v) for k, v in values if k in {"password", "new_password"} and v)
        values = [(k, "true" if v is True else "false" if v is False else v)
                  for k, v in values if v is not None and k not in {"token", "locale"}]
        values += [("token", self.session.token), ("locale", "zh_CN")]
        return BASE + path + "?" + parse.urlencode(values)

    def _api_error(self, status, body):
        try:
            value = json.loads(body)
        except (ValueError, UnicodeError):
            value = {}
        code = value.get("code") if isinstance(value, dict) else None
        message = value.get("message") if isinstance(value, dict) else None
        if status == 401 or str(code) == "4010000":
            raise AuthRequired("网盘 token 无效或已过期。", status=status, code=code)
        if status == 404:
            message = "资源或接口不存在（404）；核对 root_id、源路径和 HTTP 方法。"
        raise PanError(redact(str(message or f"网盘返回 HTTP {status}。"), self.request_secrets),
                       status=status, code=code)

    def _open(self, method, path, params=(), data=None):
        for attempt in range(2):
            try:
                headers = {"Accept": "application/json"}
                if data is not None:
                    headers["Content-Type"] = "application/octet-stream"
                req = request.Request(self._url(path, params), data=data, method=method, headers=headers)
                try:
                    return self.opener.open(req, timeout=self.timeout)
                except error.HTTPError as exc:
                    self._api_error(exc.code, exc.read(65536))
                except (error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError):
                    raise PanError("网盘连接失败或超时；检查校园网/VPN和证书。请求结果不确定时不要重复写入。") from None
            except AuthRequired:
                if attempt or self.refresh is None:
                    raise
                new = self.refresh()
                if (new.root_id != self.session.root_id or
                    (self.session.user_id and new.user_id != self.session.user_id)):
                    raise PanError("重新认证的账号已变化；已停止原操作，请核对目标空间后重新执行。")
                self.session = new

    def api(self, method, path, params=(), data=None):
        # A few deployments return business errors inside an HTTP 200 response.
        for attempt in range(2):
            with self._open(method, path, params, data) as response:
                body = response.read()
            try:
                value = json.loads(body or b"null")
            except (ValueError, UnicodeError):
                raise PanError("接口返回了非 JSON 内容；核对接口方法、路径和服务状态。") from None
            if isinstance(value, dict) and (int(value.get("status") or 0) >= 400 or str(value.get("code")) == "4010000"):
                try:
                    self._api_error(int(value.get("status") or 401), body)
                except AuthRequired:
                    if attempt or self.refresh is None:
                        raise
                    new = self.refresh()
                    if new.root_id != self.session.root_id or (self.session.user_id and new.user_id != self.session.user_id):
                        raise PanError("重新认证的账号已变化；已停止原操作。")
                    self.session = new
                    continue
            return value
        raise AuthRequired("重新认证后 token 仍被拒绝；请检查账号/服务状态。")

    def root_url(self, suffix=""):
        return "/roots/" + identifier(self.root_id) + suffix

    def space(self):
        return self.api("GET", self.root_url())

    def ls(self, path="/", offset=0, limit=100):
        return self.api("POST", "/fileops/list_folder_by_page", {
            "root_id": self.root_id, "path": remote_path(path), "offset": offset, "limit": limit,
        })

    def meta(self, path):
        return self.api("POST", "/fileops/get_meta", {
            "root_id": self.root_id, "path": remote_path(path), "list": False,
        })

    def paged(self, fetch, *, offset=0, limit=100, all_pages=False):
        if offset < 0 or limit < 1:
            raise PanError("offset 必须 >= 0，limit 必须 > 0。")
        if not all_pages:
            return fetch(offset, limit)
        entries, seen, current = [], set(), offset
        while True:
            page = fetch(current, limit)
            if not isinstance(page, dict) or not isinstance(page.get("entries"), list):
                raise PanError("列表响应不符合分页结构。")
            batch = page["entries"]
            signature = json.dumps(batch, sort_keys=True, ensure_ascii=False)
            if batch and signature in seen:
                raise PanError("接口重复返回同一页；已停止以避免遗漏或无限翻页。")
            seen.add(signature)
            entries.extend(batch)
            current += len(batch)
            total = page.get("total")
            if not batch or (isinstance(total, int) and current >= total) or (total is None and len(batch) < limit):
                return {"total": total if total is not None else current, "offset": offset, "entries": entries}

    def groups(self, offset=0, limit=100):
        return self.api("GET", "/users/" + identifier(self.session.user_id) + "/groups", {
            "offset": offset, "limit": limit, "is_activated": True, "is_blocked": False,
        })

    def use_group(self, selector):
        if not selector:
            raise PanError("群组名称或 ID 不能为空。")
        entries = self.paged(self.groups, all_pages=True)["entries"]
        matches = [group for group in entries if selector in {
            group.get("name"), group.get("id"), group.get("root_id"),
        }]
        if not matches:
            raise PanError("已加入群组中没有精确匹配；用 groups --all 查看名称和 ID。")
        if len(matches) != 1:
            raise PanError("存在同名群组；请用群组 ID 或 root_id 明确选择。", details={
                "candidates": [{key: group.get(key) for key in ("name", "id", "root_id")} for group in matches],
            })
        identifier(matches[0].get("root_id"))
        self.root_id = matches[0]["root_id"]
        return matches[0]

    def search(self, query, path="/", offset=0, limit=100):
        return self.api("GET", "/search/files", {
            "query": query, "root_id": self.root_id, "path": remote_path(path),
            "offset": offset, "limit": limit,
        })

    def find(self, query, path="/", *, max_folders=200, max_results=1000):
        if max_folders < 1 or max_results < 1:
            raise PanError("目录和结果上限必须 > 0。")
        pending, visited, found = deque([remote_path(path)]), set(), []
        while pending and len(visited) < max_folders:
            folder = pending.popleft()
            if folder in visited:
                continue
            visited.add(folder)
            page = self.paged(lambda off, lim: self.ls(folder, off, lim), all_pages=True)
            for meta in page["entries"]:
                if query.casefold() in str(meta.get("name", "")).casefold():
                    found.append(meta)
                    if len(found) >= max_results:
                        return {"entries": found, "searched_folders": len(visited), "truncated": True}
                if meta.get("is_dir") and meta.get("path"):
                    pending.append(meta["path"])
        return {"entries": found, "searched_folders": len(visited), "truncated": bool(pending)}

    def download(self, path, output, *, offset=None, nbytes=None, version=None, overwrite=False):
        suffix = "/files/p" + parse.quote(remote_path(path, allow_root=False), safe="/")
        return self.save_stream(self.root_url(suffix), output, {
            "offset": offset, "bytes": nbytes, "version": version,
        }, overwrite=overwrite)

    def save_stream(self, route, output, params=(), *, overwrite=False):
        destination = Path(output).expanduser().absolute()
        if destination.exists() and not overwrite:
            raise PanError("本地目标文件已存在；明确需要覆盖时使用 --overwrite。")
        destination.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=destination.name + ".", suffix=".part", dir=destination.parent)
        temporary = Path(name)
        digest, received = hashlib.md5(), 0
        try:
            with os.fdopen(descriptor, "wb") as stream, self._open("GET", route, params) as response:
                expected = response.headers.get("Content-Length")
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    stream.write(block)
                    digest.update(block)
                    received += len(block)
                if expected is not None and received != int(expected):
                    raise PanError("下载长度与 Content-Length 不一致；保留原有文件，需重新下载。")
            if overwrite:
                os.replace(temporary, destination)
            else:
                # Atomic publication without overwriting a file created during the download.
                os.link(temporary, destination)
                temporary.unlink()
        except PanError:
            raise
        except Exception:
            raise PanError("下载中断或无法保存；原有文件已保留，检查连接和目标路径。") from None
        finally:
            temporary.unlink(missing_ok=True)
        return {"output": str(destination), "bytes": received, "md5": digest.hexdigest()}

    def upload(self, local, path, *, overwrite=False, parents=False, chunk_size=10 * 1024 * 1024,
               upload_id=None, offset=0):
        source, path = Path(local).expanduser().absolute(), remote_path(path, allow_root=False)
        if not source.is_file():
            raise PanError("上传源必须是一个本地普通文件。")
        before = source.stat()
        if chunk_size < 1 or offset < 0 or offset > before.st_size or (offset and not upload_id):
            raise PanError("块大小/续传偏移非法；非零 offset 必须同时给出已确认的 upload_id。")
        if not overwrite:
            try:
                self.meta(path)
            except PanError as exc:
                if exc.status != 404:
                    raise
            else:
                raise PanError("网盘目标已存在；明确需要覆盖并生成新版本时使用 --overwrite。")
        digest = hashlib.md5()
        phase = "chunk"
        try:
            with source.open("rb") as stream:
                remaining = offset
                while remaining:
                    block = stream.read(min(chunk_size, remaining))
                    if not block:
                        raise PanError("续传源文件大小发生变化；已停止。")
                    digest.update(block)
                    remaining -= len(block)
                first = upload_id is None
                while first or offset < before.st_size:
                    first = False
                    block = stream.read(min(chunk_size, before.st_size - offset))
                    if not block and offset < before.st_size:
                        raise PanError("上传源文件在读取时发生变化；已停止。")
                    state = self.api("POST", "/chunked_upload", {
                        "upload_id": upload_id, "offset": offset,
                    }, block)
                    if not isinstance(state, dict):
                        raise PanError("服务器没有返回上传会话对象；已停止，未提交文件。")
                    next_id, next_offset = state.get("id"), state.get("offset")
                    if not next_id or (upload_id and upload_id != next_id) or next_offset != offset + len(block):
                        raise PanError("服务器上传会话/offset 与已发送数据不一致；不要重放未知状态的块。")
                    upload_id, offset = next_id, next_offset
                    digest.update(block)
            after = source.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise PanError("上传期间源文件发生变化；未提交文件。")
            phase = "commit"
            committed = self.api("POST", "/fileops/commit_chunked_upload", {
                "root_id": self.root_id, "path": path, "upload_id": upload_id,
                "modified_at_millis": before.st_mtime_ns // 1_000_000,
                "parents": parents, "overwrite": True if overwrite else None,
            })
        except PanError as exc:
            exc.details = {
                "phase": phase, "upload_id": upload_id, "confirmed_offset": offset,
                "path": path, "source_bytes": before.st_size,
                "result_uncertain": exc.status is None or exc.status >= 500,
            }
            raise
        if committed.get("md5") and committed["md5"].lower() != digest.hexdigest():
            raise PanError("提交已返回，但文件 MD5 与本地内容不一致；检查已提交文件，勿自动覆盖重传。",
                           details={"phase": "committed", "path": path, "meta_id": committed.get("id")})
        if isinstance(committed.get("size"), dict) and committed["size"].get("bytes") != before.st_size:
            raise PanError("提交已返回，但文件大小与本地源不一致；检查已提交文件。",
                           details={"phase": "committed", "path": path, "meta_id": committed.get("id")})
        return committed

    def mkdir(self, path):
        return self.api("POST", "/fileops/create_folder", {
            "root_id": self.root_id, "path": remote_path(path, allow_root=False),
        })

    def move_or_copy(self, operation, source, destination):
        return self.api("POST", "/fileops/" + operation, {
            "root_id": self.root_id, "path": remote_path(source, allow_root=False),
            "to_path": remote_path(destination, allow_root=False),
        })

    def delete(self, path):
        return self.api("DELETE", self.root_url("/files/p" + parse.quote(remote_path(path, allow_root=False), safe="/")))

    def trash(self, offset=0, limit=100):
        return self.api("GET", self.root_url("/trashes"), {"offset": offset, "limit": limit})

    def file_id_url(self, path, suffix=""):
        return self.root_url("/files/" + identifier(self.meta(path)["id"]) + suffix)

    def share(self, path, *, ttl_seconds=3600, password=None):
        if ttl_seconds <= 0:
            raise PanError("分享有效期必须 > 0 秒。")
        value = self.api("POST", self.file_id_url(path, "/shares"), {
            "expires_at_millis": int(time.time() * 1000) + int(ttl_seconds * 1000), "password": password,
        })
        url = parse.urlsplit(value.get("url", ""))
        if url.hostname == "10.10.95.8" and url.path == "/share":
            value["url"] = parse.urlunsplit(("https", "pan.buct.edu.cn", url.path, url.query, url.fragment))
            value["url_rewritten_to_school_domain"] = True
        return redact(value, (self.session.token,))


def cdp_info(endpoint):
    # Loopback debugging must bypass any campus HTTP proxy.
    opener = request.build_opener(request.ProxyHandler({}))
    with opener.open(endpoint + "/json/version", timeout=2) as response:
        return json.load(response)


def browser_endpoint(endpoint, cache):
    loc = parse.urlsplit(endpoint)
    if (loc.scheme != "http" or loc.hostname not in {"127.0.0.1", "localhost", "::1"} or not loc.port
        or loc.username or loc.password or loc.path not in {"", "/"} or loc.query or loc.fragment):
        raise PanError("CDP 地址必须是带端口的本机 HTTP 地址。")
    endpoint = endpoint.rstrip("/")
    try:
        cdp_info(endpoint)
        return endpoint
    except (OSError, ValueError):
        pass
    private_directory(cache.directory)
    executable = os.environ.get("BUCT_PAN_BROWSER_PATH")
    if not executable:
        candidates = [
            Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Microsoft/Edge/Application/msedge.exe",
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ]
        executable = next((str(x) for x in candidates if x.is_file()), None)
        executable = executable or shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not executable or not Path(executable).is_file():
        raise PanError("未找到 Edge/Chrome；设置 BUCT_PAN_BROWSER_PATH 为浏览器可执行文件路径。")
    subprocess.Popen([
        executable, f"--remote-debugging-port={loc.port}", "--remote-debugging-address=127.0.0.1",
        "--user-data-dir=" + str(cache.directory / "browser-profile"),
        "--no-first-run", "--no-default-browser-check", ORIGIN + "/",
    ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            cdp_info(endpoint)
            return endpoint
        except (OSError, ValueError):
            time.sleep(0.25)
    raise PanError("浏览器已启动但调试端口未就绪；检查已有浏览器窗口或换一个本机端口。")


def authenticate(cache, *, endpoint=DEFAULT_CDP, wait_seconds=600, force=False):
    try:
        from playwright.sync_api import sync_playwright, Error as BrowserError
    except ImportError:
        raise PanError("浏览器认证需要 Python Playwright：python -m pip install playwright") from None
    if force:
        cache.clear()
    endpoint = browser_endpoint(endpoint, cache)
    print("浏览器已打开。请在学校页面自行完成统一身份认证；无需提供账号、密码或 token。", file=sys.stderr, flush=True)
    deadline = time.monotonic() + wait_seconds
    try:
        with sync_playwright() as runtime:
            browser = runtime.chromium.connect_over_cdp(endpoint, timeout=15000)
            context = browser.contexts[0]

            def is_pan(page):
                url = parse.urlsplit(page.url)
                return (url.scheme, url.netloc) == ("https", "pan.buct.edu.cn")

            def is_cas(page):
                url = parse.urlsplit(page.url)
                service = parse.parse_qs(url.query).get("service", [""])[0]
                return url.hostname == "sidportal.buct.edu.cn" and "pan.buct.edu.cn" in service

            page = next((x for x in context.pages if is_pan(x) or is_cas(x)), None)
            if page is None:
                page = context.new_page()
                page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=30000)
            elif force:
                if is_pan(page):
                    page.evaluate("() => ['user','logging','curRootId'].forEach(k => localStorage.removeItem(k))")
                page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=30000)
            page.bring_to_front()
            failed = set()
            while time.monotonic() < deadline:
                if not context.pages:
                    raise AuthRequired("认证浏览器窗口已关闭；请重新执行登录。")
                for candidate in list(context.pages):
                    if not is_pan(candidate):
                        continue  # Do not read credentials or SSO tickets on the identity provider.
                    try:
                        value = candidate.evaluate("""() => {
                            try {
                                const raw = localStorage.getItem('user');
                                const u = JSON.parse(raw || 'null');
                                return u && {token:u.token, rootId:u.rootId, userId:u.userId};
                            } catch {return null;}
                        }""")
                    except BrowserError:
                        continue  # Navigation may replace the execution context while CAS returns.
                    session = Session.from_browser(value)
                    if session is None or session.token in failed:
                        continue
                    try:
                        Pan(session).space()
                    except AuthRequired:
                        failed.add(session.token)
                        if len(failed) > 1:
                            raise AuthRequired("重新认证后的 token 仍无效；请检查学校认证/账号状态。")
                        candidate.evaluate("() => ['user','logging','curRootId'].forEach(k => localStorage.removeItem(k))")
                        candidate.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=30000)
                        continue
                    cache.save(session)
                    return session
                # Sync Playwright needs a protocol call to dispatch navigation/tab events.
                # time.sleep() alone leaves page.url/context.pages stale after CAS returns.
                try:
                    context.pages[0].wait_for_timeout(2000)
                except BrowserError:
                    continue
    except BrowserError:
        raise AuthRequired("无法读取学校网盘浏览器会话；保留窗口后重新运行认证命令。") from None
    raise AuthRequired("尚未完成学校认证；浏览器窗口已保留，完成登录后重新执行原命令。")


def ensure_session(cache, *, no_browser=False, endpoint=DEFAULT_CDP, wait_seconds=600):
    session = cache.load()
    if session:
        try:
            Pan(session).space()
            return session
        except AuthRequired:
            cache.clear()
    if no_browser:
        raise AuthRequired("没有有效的网盘会话；执行 auth 并在打开的浏览器中认证。")
    return authenticate(cache, endpoint=endpoint, wait_seconds=wait_seconds)


def build_parser():
    parser = argparse.ArgumentParser(description="北化云盘 API；自动验证会话，缺失/过期时打开浏览器认证。")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--root-id", help="目标空间 ID；默认取当前账号个人根目录")
    target.add_argument("--group", help="已加入群组的完整名称、群组 ID 或 root ID")
    parser.add_argument("--no-browser", action="store_true", help="无有效会话时直接报错，供无人值守调用")
    parser.add_argument("--cdp", default=DEFAULT_CDP, help="已有/专用 Chromium 本机调试地址")
    parser.add_argument("--auth-timeout", type=int, default=600, help="等待用户认证的秒数")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        return commands.add_parser(name, help=help_text)

    def paging(item):
        item.add_argument("--offset", type=int, default=0)
        item.add_argument("--limit", type=int, default=100)
        item.add_argument("--all", action="store_true", dest="all_pages")
        return item

    auth = command("auth", "获取/检查/清除本地认证会话")
    mode = auth.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true", help="清除过期登录标记并重新认证")
    mode.add_argument("--status", action="store_true", help="只检查缓存和 token 有效性")
    mode.add_argument("--clear-cache", action="store_true", help="只清除本地缓存，不注销服务器会话")
    command("space", "空间用量及权限摘要")
    command("user", "当前账号资料")
    command("clients", "公开客户端下载列表，不需要认证")
    for name, label in [("groups", "已加入群组"), ("group-roots", "可见群组目录（不代表已有权限）"),
                        ("trash", "回收站"), ("notices", "公告"), ("tags", "空间标签统计")]:
        paging(command(name, label))
    ls = paging(command("ls", "列目录"))
    ls.add_argument("path", nargs="?", default="/")
    meta = command("meta", "文件/目录元数据")
    meta.add_argument("path")
    search = paging(command("search", "索引搜索；空结果不保证文件不存在"))
    search.add_argument("query")
    search.add_argument("--path", default="/")
    find = command("find", "在指定目录范围遍历文件名，作为索引搜索的替代")
    find.add_argument("query")
    find.add_argument("--path", default="/")
    find.add_argument("--max-folders", type=int, default=200)
    find.add_argument("--max-results", type=int, default=1000)
    for name, label in [("download", "流式下载"), ("preview", "保存预览/缩略图")]:
        item = command(name, label)
        item.add_argument("path")
        item.add_argument("--output", required=True)
        item.add_argument("--overwrite", action="store_true", help="明确覆盖本地目标文件")
        if name == "download":
            item.add_argument("--offset", type=int)
            item.add_argument("--bytes", type=int, dest="nbytes")
            item.add_argument("--version", type=int)
        else:
            item.add_argument("--kind", choices=["preview", "thumbnail", "pdf_preview"], default="preview")
    zip_command = command("zip", "打包下载指定文件 ID")
    zip_command.add_argument("--meta-id", action="append", required=True)
    zip_command.add_argument("--output", required=True)
    zip_command.add_argument("--overwrite", action="store_true")
    upload = command("upload", "分块上传并提交，默认不覆盖同名文件")
    upload.add_argument("local")
    upload.add_argument("path")
    upload.add_argument("--overwrite", action="store_true")
    upload.add_argument("--parents", action="store_true")
    upload.add_argument("--chunk-mib", type=float, default=10)
    upload.add_argument("--upload-id", help="仅续传已确认状态的上传会话")
    upload.add_argument("--offset", type=int, default=0, help="服务器已确认的总字节数")
    for name, label in [("mkdir", "新建目录"), ("rm", "删除到回收站")]:
        item = command(name, label)
        item.add_argument("path")
    for name, label in [("mv", "移动/重命名，目标需含文件名"), ("cp", "同空间复制，目标需含文件名")]:
        item = command(name, label)
        item.add_argument("source")
        item.add_argument("destination")
    restore = command("restore", "按回收站条目 ID 恢复")
    restore.add_argument("trash_id")
    purge = command("purge", "彻底删除一个回收站条目")
    purge.add_argument("trash_id")
    purge.add_argument("--confirm-permanent", action="store_true", required=True)
    for name, label in [("versions", "历史版本"), ("comments", "读取评论"), ("shares", "分享列表")]:
        item = paging(command(name, label))
        item.add_argument("path")
    count = command("share-count", "分享数量")
    count.add_argument("path")
    share = command("share", "创建分享；默认有效期一小时")
    share.add_argument("path")
    share.add_argument("--ttl-seconds", type=int, default=3600)
    share.add_argument("--password-stdin", action="store_true", help="从标准输入读取分享密码，避免进入命令行")
    unshare = command("unshare", "撤销一个或全部分享")
    unshare.add_argument("path")
    selection = unshare.add_mutually_exclusive_group(required=True)
    selection.add_argument("--share-id")
    selection.add_argument("--all", action="store_true", dest="all_shares")
    delta = command("delta", "读取增量变更；不自动修改本地或远端文件")
    delta.add_argument("--cursor", default="0")
    return parser


def dispatch(args, client):
    name = args.command

    def page(fetch):
        return client.paged(fetch, offset=args.offset, limit=args.limit, all_pages=args.all_pages)

    if name == "space":
        return client.space()
    if name == "user":
        return client.api("GET", "/users/" + identifier(client.session.user_id))
    if name == "ls":
        return page(lambda off, lim: client.ls(args.path, off, lim))
    if name == "meta":
        return client.meta(args.path)
    if name == "groups":
        return page(client.groups)
    if name == "group-roots":
        return page(lambda off, lim: client.api("GET", "/groups/list_group_roots", {"offset": off, "limit": lim}))
    if name == "search":
        return page(lambda off, lim: client.search(args.query, args.path, off, lim))
    if name == "find":
        return client.find(args.query, args.path, max_folders=args.max_folders, max_results=args.max_results)
    if name == "download":
        if (args.offset is not None and args.offset < 0) or (args.nbytes is not None and args.nbytes < 0):
            raise PanError("下载 offset/bytes 必须 >= 0；bytes 是长度，不能传 start-end。")
        return client.download(args.path, args.output, offset=args.offset, nbytes=args.nbytes,
                               version=args.version, overwrite=args.overwrite)
    if name == "preview":
        return client.save_stream(client.file_id_url(args.path, "/" + args.kind), args.output, overwrite=args.overwrite)
    if name == "zip":
        for meta_id in args.meta_id:
            identifier(meta_id)
        return client.save_stream(client.root_url("/files/zip_download"), args.output,
                                  [("meta_id", x) for x in args.meta_id], overwrite=args.overwrite)
    if name == "upload":
        return client.upload(args.local, args.path, overwrite=args.overwrite, parents=args.parents,
                             chunk_size=int(args.chunk_mib * 1024 * 1024), upload_id=args.upload_id, offset=args.offset)
    if name == "mkdir":
        return client.mkdir(args.path)
    if name in {"mv", "cp"}:
        return client.move_or_copy("move" if name == "mv" else "copy", args.source, args.destination)
    if name == "rm":
        return client.delete(args.path)
    if name == "trash":
        return page(client.trash)
    if name == "restore":
        return client.api("POST", client.root_url("/trashes/" + identifier(args.trash_id) + "/restore"))
    if name == "purge":
        return client.api("DELETE", client.root_url("/trashes/" + identifier(args.trash_id)))
    if name in {"versions", "comments", "shares"}:
        suffix = {"versions": "/revisions", "comments": "/comments", "shares": "/shares"}[name]
        route = client.file_id_url(args.path, suffix)
        return page(lambda off, lim: client.api("GET", route, {"offset": off, "limit": lim}))
    if name == "share-count":
        return client.api("GET", client.file_id_url(args.path, "/shares/count"))
    if name == "share":
        password = sys.stdin.readline().rstrip("\r\n") if args.password_stdin else None
        if args.password_stdin and not password:
            raise PanError("分享密码标准输入为空；未创建分享。")
        return client.share(args.path, ttl_seconds=args.ttl_seconds, password=password)
    if name == "unshare":
        route = client.file_id_url(args.path, "/shares")
        if args.share_id:
            route += "/" + identifier(args.share_id)
        return client.api("DELETE", route)
    if name == "delta":
        return client.api("POST", "/delta", {"root_id": client.root_id, "cursor_id": args.cursor})
    if name == "notices":
        return page(lambda off, lim: client.api("GET", "/notices", {"offset": off, "limit": lim}))
    if name == "tags":
        return page(lambda off, lim: client.api("GET", "/statistics/" + identifier(client.root_id) + "/top_tags",
                                              {"offset": off, "limit": lim}))
    raise PanError("未识别的命令。")


def emit(value, secrets=()):
    print(json.dumps(redact(value, secrets), ensure_ascii=False, indent=2))


def main(argv=None):
    secrets = []
    try:
        args = build_parser().parse_args(argv)
        if args.auth_timeout < 1:
            raise PanError("认证等待时间必须 > 0。")
        if args.command == "clients":
            with request.build_opener(SameOriginRedirect()).open(BASE + "/clients/list_distinct_clients", timeout=30) as response:
                emit(json.load(response))
            return 0
        cache = SessionCache()
        cached = cache.load()
        if cached:
            secrets.append(cached.token)
        if args.command == "auth":
            if args.clear_cache:
                cache.clear()
                emit({"cache_cleared": True, "server_session_revoked": False})
                return 0
            if args.status:
                if not cached:
                    emit({"cached": False, "authenticated": False})
                    return 2
                try:
                    Pan(cached).space()
                except AuthRequired:
                    emit({"cached": True, "authenticated": False, "reason": "token_invalid"})
                    return 2
                emit({"cached": True, "authenticated": True, "root_id": cached.root_id, "user_id": cached.user_id})
                return 0
            if args.force:
                if args.no_browser:
                    raise PanError("--force 重新认证需要浏览器；移除 --no-browser。")
                session = authenticate(cache, endpoint=args.cdp, wait_seconds=args.auth_timeout, force=True)
            else:
                session = ensure_session(cache, no_browser=args.no_browser, endpoint=args.cdp, wait_seconds=args.auth_timeout)
            emit({"authenticated": True, "root_id": session.root_id, "user_id": session.user_id, "token_cached": True})
            return 0
        session = ensure_session(cache, no_browser=args.no_browser, endpoint=args.cdp, wait_seconds=args.auth_timeout)
        secrets.append(session.token)
        refreshed = False

        def refresh():
            nonlocal refreshed
            if refreshed:
                raise AuthRequired("本命令重新认证后仍被拒绝；已停止自动重试。")
            refreshed = True
            cache.clear()
            if args.no_browser:
                raise AuthRequired("会话在操作中失效；需要在浏览器中重新认证。")
            result = authenticate(cache, endpoint=args.cdp, wait_seconds=args.auth_timeout, force=True)
            secrets.append(result.token)
            return result

        client = Pan(session, args.root_id, refresh=refresh)
        if args.group is not None:
            client.use_group(args.group)
        emit(dispatch(args, client), secrets)
        return 0
    except PanError as exc:
        emit({"error": type(exc).__name__, "message": str(exc), "status": exc.status,
              "code": exc.code, "details": exc.details}, secrets)
        return 2
    except KeyboardInterrupt:
        emit({"error": "canceled", "message": "操作已中断；认证窗口保留。"})
        return 130
    except Exception:
        # Avoid Python tracebacks containing a credential-bearing request URL.
        emit({"error": "local_or_network_error", "message": "本地文件/网络/响应处理失败；检查路径、校园网/VPN和服务状态。"})
        return 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
