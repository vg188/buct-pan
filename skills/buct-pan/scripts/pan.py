#!/usr/bin/env python3
"""School drive client. Secrets stay in a per-user cache, never in CLI arguments."""

from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import secrets
import subprocess
import sys
import runtime as skill_runtime
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib import error, parse, request

if __name__ == "__main__":
    # The managed facade imports this same module; keep a single PanError class.
    sys.modules.setdefault("pan", sys.modules[__name__])

ORIGIN = "https://pan.buct.edu.cn"
BASE = ORIGIN + "/v1"
DEFAULT_CDP = "http://127.0.0.1:9333"
MULTIPART_LIMIT = 50 * 1024 * 1024
CHUNK_SIZE = 10 * 1024 * 1024
CHUNK_RETRIES = 2
CHUNK_ADAPTIVE_REQUESTS = 512
VERIFY_RANGE_SIZE = 32 * 1024 * 1024
VERIFY_RETRIES = 2


class PanError(Exception):
    def __init__(self, message, *, status=None, code=None, details=None):
        super().__init__(message)
        self.status, self.code, self.details = status, code, details


class AuthRequired(PanError):
    pass


@dataclass(frozen=True)
class ChunkSplit:
    """A known byte range to schedule in the caller's existing worker pool."""
    offset: int
    size: int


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


class MultipartBody:
    """Re-open the source for each authorized HTTP attempt; never buffer the whole file."""

    def __init__(self, source, filename, size):
        if not filename or any(c in filename for c in "\r\n\x00"):
            raise PanError("上传目标需要有效的最终文件名。")
        self.source, self.size = source, size
        boundary = "CodexPan" + secrets.token_hex(16)
        escaped = filename.replace("\\", "\\\\").replace('"', '\\"')
        self.prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                       f'filename="{escaped}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode("utf-8")
        self.suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
        self.content_type = "multipart/form-data; boundary=" + boundary
        self.content_length = len(self.prefix) + size + len(self.suffix)
        self.digest, self.sent_bytes = hashlib.md5(), 0

    def __iter__(self):
        self.digest, self.sent_bytes = hashlib.md5(), 0
        yield self.prefix
        with self.source.open("rb") as stream:
            remaining = self.size
            while remaining:
                block = stream.read(min(1024 * 1024, remaining))
                if not block:
                    raise PanError("上传期间源文件变短；请求结果需要核对。")
                self.digest.update(block)
                self.sent_bytes += len(block)
                remaining -= len(block)
                yield block
        yield self.suffix


def publish_file(source, destination, *, overwrite):
    """Publish a same-directory temporary file while preserving concurrent destinations."""
    if overwrite:
        os.replace(source, destination)
    elif os.name == "nt":
        # Windows rename fails if the destination exists and also works on exFAT.
        os.rename(source, destination)
    else:
        os.link(source, destination)
        source.unlink()


class Pan:
    def __init__(self, session, root_id=None, *, refresh=None, opener=None, timeout=60, transfer_timeout=300):
        self.session = session
        self.root_id = session.root_id if root_id is None else root_id
        identifier(self.root_id)
        self.refresh = refresh
        self.request_secrets = {session.token}
        if opener is None:
            from transport import create_opener
            opener = create_opener(SameOriginRedirect())
        self.opener = opener
        if any(not math.isfinite(v) or v <= 0 for v in (timeout, transfer_timeout)):
            raise PanError("接口和传输超时必须是有限的正秒数。")
        self.timeout, self.transfer_timeout = timeout, transfer_timeout
        self._refresh_lock = threading.RLock()
        self._refresh_state = {"count": 0}
        self.verification_workers = None

    def _renew_session(self, previous):
        # Several ranges can receive the same refusal; renew that session once.
        with self._refresh_lock:
            if self.session.token != previous.token:
                return
            if self._refresh_state["count"] or self.refresh is None:
                raise AuthRequired("重新认证后 token 仍被拒绝；请检查账号/服务状态。")
            self._refresh_state["count"] += 1
            new = self.refresh()
            if new.root_id != previous.root_id or (previous.user_id and new.user_id != previous.user_id):
                raise PanError("重新认证的账号已变化；已停止原操作，请核对目标空间后重新执行。")
            self.session = new

    def transfers(self, *, store=None, progress=None):
        from transfers import TransferManager
        return TransferManager(self, store=store, progress=progress)

    def _url(self, path, params=()):
        values = list(params.items()) if isinstance(params, dict) else list(params)
        self.request_secrets.add(self.session.token)
        self.request_secrets.update(str(v) for k, v in values if k in {
            "password", "new_password", "share_access_token", "access_token",
        } and v)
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
        if status == 404 and not message:
            message = "资源或接口不存在（404）；核对 root_id、源路径和 HTTP 方法。"
        if status == 413 and not message:
            message = "网盘或网关拒绝了本次请求体（413）；大文件应使用分块上传，不要改为整包 multipart。"
        raise PanError(redact(str(message or f"网盘返回 HTTP {status}。"), self.request_secrets),
                       status=status, code=code,
                       details={"response_excerpt": redact(body[:1024].decode("utf-8", "replace"), self.request_secrets)}
                       if not isinstance(value, dict) or not value else None)

    def _request_timeout(self, method, path, data):
        transfer = path in {"/chunked_upload", "/fileops/commit_chunked_upload"} or (
            method == "POST" and "/files/" in path and isinstance(data, MultipartBody))
        return self.transfer_timeout if transfer else self.timeout

    def _open(self, method, path, params=(), data=None, *, timeout=None):
        if timeout is None:
            timeout = self._request_timeout(method, path, data)
        for attempt in range(2):
            request_session = self.session
            try:
                headers = {"Accept": "application/json, text/plain, */*"}
                payload = data
                if isinstance(data, MultipartBody):
                    headers.update({"Content-Type": data.content_type, "Content-Length": str(data.content_length)})
                elif isinstance(data, (dict, list)):
                    headers["Content-Type"] = "application/json;charset=UTF-8"
                    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
                elif data is not None:
                    # Chunked uploads consume the raw body, including empty new sessions.
                    headers["Content-Type"] = "application/octet-stream"
                req = request.Request(self._url(path, params), data=payload, method=method, headers=headers)
                started = time.monotonic()
                try:
                    return self.opener.open(req, timeout=timeout)
                except error.HTTPError as exc:
                    try:
                        try:
                            body = exc.read(65536)
                        except (OSError, http.client.HTTPException):
                            body = b""
                    finally:
                        exc.close()
                    try:
                        self._api_error(exc.code, body)
                    except PanError as failure:
                        failure.details = {**(failure.details or {}), "method": method, "route": path,
                                           "response_content_type": exc.headers.get("Content-Type"),
                                           "timeout_seconds": timeout,
                                           "elapsed_seconds": round(time.monotonic() - started, 3)}
                        raise
                except (error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError, http.client.HTTPException) as exc:
                    reason = getattr(exc, "reason", exc)
                    raise PanError("网盘连接中断或超时；检查校园网/VPN和证书。写入结果需要核对。",
                                   details={"method": method, "route": path, "failure_stage": "request",
                                            "network_error": type(reason).__name__,
                                            "network_message": redact(str(reason), self.request_secrets),
                                            "timeout_seconds": timeout,
                                            "elapsed_seconds": round(time.monotonic() - started, 3)}) from None
            except AuthRequired:
                if attempt or self.refresh is None:
                    raise
                self._renew_session(request_session)

    def api(self, method, path, params=(), data=None):
        # A few deployments return business errors inside an HTTP 200 response.
        for attempt in range(2):
            started = time.monotonic()
            request_session = self.session
            try:
                with self._open(method, path, params, data) as response:
                    body = response.read()
            except (OSError, http.client.HTTPException) as exc:
                raise PanError("接口响应读取中断；写入结果需要核对。",
                               details={"method": method, "route": path, "failure_stage": "response",
                                        "network_error": type(exc).__name__,
                                        "network_message": redact(str(exc), self.request_secrets),
                                        "timeout_seconds": self._request_timeout(method, path, data),
                                        "elapsed_seconds": round(time.monotonic() - started, 3)}) from None
            try:
                value = json.loads(body or b"null")
            except (ValueError, UnicodeError):
                raise PanError("接口返回了非 JSON 内容；核对接口方法、路径和服务状态。",
                               details={"method": method, "route": path, "failure_stage": "decode",
                                        "response_content_type": response.headers.get("Content-Type"),
                                        "response_excerpt": redact(body[:1024].decode("utf-8", "replace"), self.request_secrets)}) from None
            status, business_status = 0, 0
            if isinstance(value, dict):
                try:
                    status = int(value.get("status") or 0)
                except (TypeError, ValueError):
                    pass
                code = str(value.get("code") or "")
                if code.isdecimal() and 4000000 <= int(code) < 6000000:
                    business_status = int(code) // 10000
            if status >= 400 or business_status:
                try:
                    self._api_error(status if status >= 400 else business_status, body)
                except AuthRequired:
                    if attempt or self.refresh is None:
                        raise
                    self._renew_session(request_session)
                    continue
            return value
        raise AuthRequired("重新认证后 token 仍被拒绝；请检查账号/服务状态。")

    def root_url(self, suffix=""):
        return "/roots/" + identifier(self.root_id) + suffix

    def space(self, *, real_time=False):
        return self.api("GET", self.root_url("/real_time" if real_time else ""))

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
        self.selected_group = matches[0]
        return matches[0]

    def search(self, query, path="/", offset=0, limit=100, *, full_text=False):
        return self.api("GET", "/search/full_text_files" if full_text else "/search/files", {
            "query": query, "root_id": self.root_id, "path": remote_path(path),
            "offset": offset, "limit": limit,
        })

    def list_files(self, path="/", offset=0, limit=100, *, file_type=None, suffixes=(), tag=None,
                   created_by=None, published=None, time_unit=None, time_value=None):
        params = [("root_id", self.root_id), ("path", remote_path(path)), ("offset", offset), ("limit", limit),
                  ("file_type", file_type), ("tag", tag), ("created_by", created_by),
                  ("publish_state", published), ("time_unit", time_unit.lower() if time_unit else None), ("time_value", time_value)]
        params += [("suffixes", suffix) for suffix in suffixes]
        return self.api("POST", "/fileops/list_files", params)

    def meta_id(self, meta_id):
        return self.api("GET", self.root_url("/files/" + identifier(meta_id) + "/meta"))

    def permissions(self, path="/"):
        path = remote_path(path).rstrip("/") or "/"
        tree = self.api("POST", "/fileops/list_permissions", {"root_id": self.root_id})
        pending = deque([tree])
        while pending:
            entry = pending.popleft()
            if not isinstance(entry, dict):
                continue
            current = "/" + str(entry.get("path") or "").strip("/")
            if current == path:
                return entry
            pending.extend(entry.get("contents") or [])
        meta = self.meta(path)
        if not meta.get("is_dir"):
            raise PanError("权限树只包含目录；使用 meta 查询文件当前账号的操作权限。")
        raise PanError("权限树中没有目标目录；核对路径和当前空间。")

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
            with os.fdopen(descriptor, "wb") as stream:
                for attempt in range(VERIFY_RETRIES + 1):
                    stream.seek(0)
                    stream.truncate(0)
                    digest, received = hashlib.md5(), 0
                    try:
                        with self._open("GET", route, params, timeout=self.transfer_timeout) as response:
                            expected = response.headers.get("Content-Length")
                            while True:
                                block = response.read(1024 * 1024)
                                if not block:
                                    break
                                stream.write(block)
                                digest.update(block)
                                received += len(block)
                            if expected is not None and (not expected.isdecimal() or received != int(expected)):
                                raise PanError("下载长度与 Content-Length 不一致；保留原有文件。",
                                               details={"failure_stage": "response"})
                    except (OSError, http.client.HTTPException) as exc:
                        failure = PanError("下载响应中断；保留原有目标文件。",
                                           details={"failure_stage": "response", "network_error": type(exc).__name__})
                    except PanError as exc:
                        failure = exc
                    else:
                        break
                    retryable = failure.status in {500, 502, 503, 504} or (
                        failure.status is None and (failure.details or {}).get("failure_stage") in {"request", "response"})
                    failure.details = {**(failure.details or {}), "download_attempt": attempt + 1,
                                       "timeout_seconds": self.transfer_timeout}
                    if attempt == VERIFY_RETRIES or not retryable:
                        raise failure
                    time.sleep(min(2 ** attempt, 5))
            publish_file(temporary, destination, overwrite=overwrite)
        except PanError:
            raise
        except Exception:
            raise PanError("下载中断或无法保存；原有文件已保留，检查连接和目标路径。") from None
        finally:
            temporary.unlink(missing_ok=True)
        return {"output": str(destination), "bytes": received, "md5": digest.hexdigest()}

    def _check_transfer_cancel(self):
        pass

    def _verification_progress(self, offset, total, workers=None):
        pass

    def _verification_range(self, route, version, job, check_stop):
        offset, count = job
        temporary = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024)
        try:
            for attempt in range(VERIFY_RETRIES + 1):
                check_stop()
                self._check_transfer_cancel()
                temporary.seek(0)
                temporary.truncate(0)
                received = 0
                try:
                    with self._open("GET", route, {"offset": offset, "bytes": count, "version": version},
                                    timeout=self.transfer_timeout) as response:
                        expected = response.headers.get("Content-Length")
                        if expected is not None and expected != str(count):
                            raise PanError("校验下载的 Content-Length 与所请求范围不一致。",
                                           details={"failure_stage": "verification_range"})
                        while True:
                            check_stop()
                            self._check_transfer_cancel()
                            block = response.read(min(1024 * 1024, count - received + 1))
                            if not block:
                                break
                            received += len(block)
                            if received > count:
                                break
                            temporary.write(block)
                        if received != count:
                            raise PanError("校验下载的实际长度与所请求范围不一致。",
                                           details={"failure_stage": "verification_range"})
                    temporary.seek(0)
                    return temporary
                except (OSError, http.client.HTTPException) as exc:
                    failure = PanError("已提交文件的校验下载中断；勿重新提交或覆盖。",
                                       details={"failure_stage": "response", "network_error": type(exc).__name__,
                                                "network_message": redact(str(exc), self.request_secrets)})
                except PanError as exc:
                    failure = exc
                details = failure.details or {}
                failure.details = {**details, "verification_offset": offset, "verification_bytes": received,
                                   "verification_range_bytes": count, "verification_attempt": attempt + 1,
                                   "timeout_seconds": self.transfer_timeout}
                transient = failure.status in {500, 502, 503, 504} or (
                    failure.status is None and details.get("failure_stage") in {"request", "response", "verification_range"})
                if attempt == VERIFY_RETRIES or not transient:
                    raise failure
                time.sleep(min(2 ** attempt, 5))
        except BaseException:
            temporary.close()
            raise

    def _verify_parallel_download(self, route, size, md5, version, workers):
        from parallel_io import byte_ranges, parallel_jobs
        digest, sha256, offset = hashlib.md5(), hashlib.sha256(), 0

        def consume(job, temporary):
            nonlocal offset
            start, count = job
            if start != offset:
                raise PanError("校验范围不是连续的，无法证明上传内容完整。")
            with temporary:
                for block in iter(lambda: temporary.read(1024 * 1024), b""):
                    self._check_transfer_cancel()
                    digest.update(block)
                    sha256.update(block)
            offset += count
            self._verification_progress(offset, size, workers)

        try:
            with closing(parallel_jobs(byte_ranges(0, size, VERIFY_RANGE_SIZE), workers,
                         lambda job, stop: self._verification_range(route, version, job, stop),
                         tick=self._check_transfer_cancel)) as jobs:
                for job, temporary in jobs:
                    consume(job, temporary)
        except PanError as exc:
            details = exc.details or {}
            transient = exc.status in {500, 502, 503, 504} or (
                exc.status is None and details.get("failure_stage") in {"request", "response", "verification_range"})
            if not transient:
                raise
            workers = 1
            for job in byte_ranges(offset, size, VERIFY_RANGE_SIZE):
                consume(job, self._verification_range(route, version, job, lambda: None))
        if md5 is not None and digest.hexdigest() != md5.lower():
            raise PanError("已提交文件下载后的 MD5 与本地内容不一致；检查目标文件，勿自动覆盖重传。",
                           details={"verification_offset": offset, "verified_md5": digest.hexdigest()})
        return {"upload_verified_by": "download", "verified_md5": digest.hexdigest(),
                "verified_sha256": sha256.hexdigest(), "verification_bytes": offset, "verification_workers": workers}

    def _verify_download(self, path, size, md5, version, *, meta_id=None, workers=None):
        """Hash the committed version when the server's md5 field is a storage locator."""
        from parallel_io import select_workers
        try:
            selected_workers = select_workers(workers if workers is not None else self.verification_workers, size)
        except ValueError as exc:
            raise PanError(str(exc)) from None
        suffix = "/files/" + identifier(meta_id) if meta_id else "/files/p/" + parse.quote(path, safe="")
        route = self.root_url(suffix)
        if selected_workers > 1:
            return self._verify_parallel_download(route, size, md5, version, selected_workers)
        digest, sha256, offset = hashlib.md5(), hashlib.sha256(), 0
        while offset < size:
            count = min(VERIFY_RANGE_SIZE, size - offset)
            for attempt in range(VERIFY_RETRIES + 1):
                next_digest, next_sha256, received = digest.copy(), sha256.copy(), 0
                try:
                    with self._open("GET", route, {"offset": offset, "bytes": count, "version": version},
                                    timeout=self.transfer_timeout) as response:
                        expected = response.headers.get("Content-Length")
                        if expected is not None and expected != str(count):
                            raise PanError("校验下载的 Content-Length 与所请求范围不一致。",
                                           details={"failure_stage": "verification_range"})
                        while True:
                            self._check_transfer_cancel()
                            block = response.read(min(1024 * 1024, count - received + 1))
                            if not block:
                                break
                            received += len(block)
                            if received > count:
                                break
                            next_digest.update(block)
                            next_sha256.update(block)
                        if received != count:
                            raise PanError("校验下载的实际长度与所请求范围不一致。",
                                           details={"failure_stage": "verification_range"})
                except (OSError, http.client.HTTPException) as exc:
                    failure = PanError("已提交文件的校验下载中断；勿重新提交或覆盖。",
                                       details={"failure_stage": "response", "network_error": type(exc).__name__,
                                                "network_message": redact(str(exc), self.request_secrets)})
                except PanError as exc:
                    failure = exc
                else:
                    digest, sha256 = next_digest, next_sha256
                    offset += received
                    self._verification_progress(offset, size, 1)
                    break
                details = failure.details or {}
                failure.details = {**details, "verification_offset": offset, "verification_bytes": received,
                                   "verification_range_bytes": count, "verification_attempt": attempt + 1,
                                   "timeout_seconds": self.transfer_timeout}
                transient = failure.status in {500, 502, 503, 504} or (
                    failure.status is None and details.get("failure_stage") in {"request", "response", "verification_range"})
                if attempt == VERIFY_RETRIES or not transient:
                    raise failure
                time.sleep(min(2 ** attempt, 5))
        if md5 is not None and digest.hexdigest() != md5.lower():
            raise PanError("已提交文件下载后的 MD5 与本地内容不一致；检查目标文件，勿自动覆盖重传。",
                           details={"verification_offset": offset, "verified_md5": digest.hexdigest()})
        return {"upload_verified_by": "download", "verified_md5": digest.hexdigest(),
                "verified_sha256": sha256.hexdigest(), "verification_bytes": offset, "verification_workers": 1}

    def _verify_upload(self, committed, path, size, md5):
        if (not isinstance(committed, dict) or not committed.get("id")
            or not isinstance(committed.get("size"), dict)
            or not isinstance(committed["size"].get("bytes"), int)
            or not isinstance(committed.get("md5"), str) or not committed["md5"]):
            raise PanError("服务器没有返回可核验的文件 ID、大小和 MD5；先核对目标文件。",
                           details={"phase": "committed", "path": path, "result_uncertain": True})
        if committed["size"]["bytes"] != size:
            raise PanError("提交已返回，但文件大小与本地源不一致；检查已提交文件。",
                           details={"phase": "committed", "path": path, "meta_id": committed.get("id")})
        if not re.fullmatch(r"[0-9a-fA-F]{32}", committed["md5"]):
            version = committed.get("version")
            if (isinstance(version, bool) or not isinstance(version, (int, str))
                or not str(version).isdecimal() or int(version) <= 0):
                raise PanError("服务器没有提供有效 MD5 或可固定的文件版本；无法完成校验。",
                               details={"phase": "committed", "path": path, "meta_id": committed.get("id"),
                                        "result_uncertain": True})
            try:
                verification = self._verify_download(path, size, md5, version, meta_id=committed["id"])
            except PanError as exc:
                exc.details = {**(exc.details or {}), "phase": "committed", "path": path,
                               "meta_id": committed.get("id"), "upload_verified_by": "download",
                               "result_uncertain": True}
                raise
            return {**committed, **verification}
        if committed["md5"].lower() != md5:
            raise PanError("提交已返回，但文件 MD5 与本地内容不一致；检查已提交文件，勿自动覆盖重传。",
                           details={"phase": "committed", "path": path, "meta_id": committed.get("id")})
        return committed

    def _reconcile_upload(self, path, size, md5, previous):
        try:
            current = self.meta(path)
        except PanError:
            return None
        actual_size = current.get("size") if isinstance(current, dict) else None
        actual_md5 = current.get("md5") if isinstance(current, dict) else None
        if (isinstance(actual_size, dict) and actual_size.get("bytes") == size
            and isinstance(actual_md5, str) and actual_md5
            and (actual_md5.lower() == md5 or not re.fullmatch(r"[0-9a-fA-F]{32}", actual_md5))
            and (previous is None or (current.get("version") is not None and previous.get("version") is not None
                                      and current["version"] != previous["version"]))):
            return {**current, "upload_reconciled": True}
        return None

    def _upload_multipart(self, source, path, before, previous, *, overwrite, parents):
        parent, filename = path.rsplit("/", 1)
        body = MultipartBody(source, filename, before.st_size)
        try:
            committed = self.api("POST", self.root_url("/files/p/" + parse.quote(parent or "/", safe="")), {
                "modified_at_millis": before.st_mtime_ns // 1_000_000,
                "parents": parents, "overwrite": True if overwrite else None,
            }, body)
        except PanError as exc:
            exc.details = {**(exc.details or {}), "phase": "multipart", "path": path,
                           "source_bytes": before.st_size, "sent_source_bytes": body.sent_bytes,
                           "result_uncertain": exc.status is None or exc.status >= 500}
            after = source.stat()
            unchanged = (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            committed = (self._reconcile_upload(path, before.st_size, body.digest.hexdigest(), previous)
                         if exc.details["result_uncertain"] and unchanged and body.sent_bytes == before.st_size else None)
            if committed is None:
                raise
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise PanError("上传期间源文件发生变化；服务器可能已经提交，先检查目标文件。",
                           details={"phase": "multipart", "path": path, "result_uncertain": True})
        return self._verify_upload(committed, path, before.st_size, body.digest.hexdigest())

    def _upload_chunk(self, upload_id, offset, block, retries, *, defer_split=False):
        """A known session writes at an absolute offset; replay only this exact byte range."""
        stats = {"requests": 0, "retries": 0, "subdivisions": 0, "confirmed_offset": offset}

        def send(start, payload, retry_limit, *, subdivided=False):
            for attempt in range(retry_limit + 1):
                if stats["requests"] >= CHUNK_ADAPTIVE_REQUESTS:
                    raise PanError("本块的恢复请求次数达到上限；已停止，保留最后确认的偏移。",
                                   details={"failure_stage": "adaptive_limit", "chunk_offset": start,
                                            "chunk_bytes": len(payload)})
                stats["requests"] += 1
                try:
                    state = self.api("POST", "/chunked_upload", {
                        "upload_id": upload_id, "offset": start,
                    }, payload)
                except PanError as exc:
                    details = exc.details or {}
                    transient = exc.status in {500, 502, 503, 504} or (
                        exc.status is None and details.get("failure_stage") in {"request", "response", "decode"})
                    safe_retry = bool(upload_id) and transient
                    closed = exc.status is None and details.get("network_error") in {
                        "RemoteDisconnected", "ConnectionResetError", "BrokenPipeError", "SSLEOFError", "IncompleteRead",
                    }
                    exc.details = {**details, "chunk_offset": start, "chunk_bytes": len(payload),
                                   "chunk_attempt": attempt + 1, "chunk_retry_limit": retry_limit,
                                   "same_range_retry_safe": safe_retry,
                                   "chunk_retry_exhausted": safe_retry and attempt == retry_limit}
                    # Managed workers return failed ranges to their shared pool. A reset
                    # still gets one exact replay for an occasional lost acknowledgement.
                    # Temporary timeouts and server errors retain their bounded retries.
                    split_closed_subrange = closed and len(payload) > 1 and (
                        subdivided or (defer_split and (
                            details.get("network_error") == "RemoteDisconnected" or attempt > 0)))
                    if safe_retry and attempt < retry_limit and not split_closed_subrange:
                        stats["retries"] += 1
                        time.sleep(min(2 ** attempt, 5))
                        continue
                    # Both the web uploader and raw HTTP reproducibly reject some binary ranges.
                    # Split only a known session's identical bytes after closure or size refusal.
                    splittable = (safe_retry and closed) or (defer_split and exc.status == 413)
                    if upload_id and retries and splittable and len(payload) > 1:
                        stats["subdivisions"] += 1
                        if defer_split:
                            return ChunkSplit(start, len(payload))
                        size = max(1, (len(payload) + 15) // 16)
                        for position in range(0, len(payload), size):
                            state = send(start + position, payload[position:position + size], retries, subdivided=True)
                        return state
                    raise
                if not isinstance(state, dict):
                    raise PanError("服务器没有返回上传会话对象；已停止，未提交文件。")
                next_id, next_offset = state.get("id"), state.get("offset")
                if (not isinstance(next_id, str) or not next_id or (upload_id and upload_id != next_id)
                    or not isinstance(next_offset, int) or isinstance(next_offset, bool)
                    or next_offset != start + len(payload)):
                    raise PanError("服务器上传会话/offset 与已发送数据不一致；已停止，未跳过或提交数据。")
                stats["confirmed_offset"] = next_offset
                return state

        try:
            state = send(offset, block, retries)
        except PanError as exc:
            exc.details = {**(exc.details or {}), "confirmed_offset": stats["confirmed_offset"],
                           "failed_chunk_retries_used": stats["retries"],
                           "chunk_adaptive_requests": stats["requests"],
                           "chunk_adaptive_request_limit": CHUNK_ADAPTIVE_REQUESTS,
                           "chunk_subdivisions": stats["subdivisions"]}
            raise
        if isinstance(state, ChunkSplit):
            return state, stats["retries"]
        return {**state, "_chunk_subdivisions": stats["subdivisions"]}, stats["retries"]

    def upload(self, local, path, *, overwrite=False, parents=False, chunk_size=CHUNK_SIZE,
               upload_id=None, offset=0, mode="auto", chunk_retries=CHUNK_RETRIES):
        source, path = Path(local).expanduser().absolute(), remote_path(path, allow_root=False)
        if not source.is_file():
            raise PanError("上传源必须是一个本地普通文件。")
        before = source.stat()
        if not isinstance(chunk_size, int) or chunk_size < 1 or offset < 0 or offset > before.st_size or (offset and not upload_id):
            raise PanError("块大小/续传偏移非法；非零 offset 必须同时给出已确认的 upload_id。")
        if not isinstance(chunk_retries, int) or not 0 <= chunk_retries <= 10:
            raise PanError("分块重试次数必须是 0 到 10 的整数。")
        if mode not in {"auto", "multipart", "chunked"} or (mode == "multipart" and (upload_id or offset)):
            raise PanError("上传模式非法；multipart 不能用于分块会话续传。")
        if not path.rsplit("/", 1)[1]:
            raise PanError("上传目标必须包含最终文件名。")
        if upload_id:
            identifier(upload_id)
        if mode == "auto":
            mode = "chunked" if upload_id or before.st_size > MULTIPART_LIMIT else "multipart"
        try:
            previous = self.meta(path)
        except PanError as exc:
            if exc.status != 404:
                raise
            previous = None
        if previous is not None:
            if previous.get("is_dir"):
                raise PanError("上传目标是目录；请提供包含最终文件名的目标路径。")
            if not overwrite:
                raise PanError("网盘目标已存在；明确需要覆盖并生成新版本时使用 --overwrite。")
        if mode == "multipart":
            return self._upload_multipart(source, path, before, previous, overwrite=overwrite, parents=parents)
        digest = hashlib.md5()
        retries_used = 0
        subdivisions_used = 0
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
                    state, retried = self._upload_chunk(upload_id, offset, block, chunk_retries)
                    retries_used += retried
                    subdivisions_used += state["_chunk_subdivisions"]
                    upload_id, offset = state["id"], state["offset"]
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
                **(exc.details or {}),
                "phase": phase, "upload_id": upload_id,
                "confirmed_offset": (exc.details or {}).get("confirmed_offset", offset),
                "path": path, "source_bytes": before.st_size,
                "chunk_retries_used": retries_used + (exc.details or {}).get("failed_chunk_retries_used", 0),
                "chunk_subdivisions": subdivisions_used + (exc.details or {}).get("chunk_subdivisions", 0),
                "result_uncertain": exc.status is None or exc.status >= 500,
            }
            committed = (self._reconcile_upload(path, before.st_size, digest.hexdigest(), previous)
                         if phase == "commit" and exc.details["result_uncertain"] else None)
            if committed is None:
                raise
        verified = self._verify_upload(committed, path, before.st_size, digest.hexdigest())
        if retries_used:
            verified = {**verified, "chunk_retries_used": retries_used}
        if subdivisions_used:
            verified = {**verified, "chunk_subdivisions": subdivisions_used}
        return verified

    def mkdir(self, path):
        return self.api("POST", "/fileops/create_folder", {
            "root_id": self.root_id, "path": remote_path(path, allow_root=False),
        })

    def move_or_copy(self, operation, source, destination):
        if operation not in {"move", "copy"}:
            raise PanError("仅支持 move 或 copy。")
        self.meta(remote_path(source, allow_root=False))
        self.ensure_destination_free(destination)
        return self.api("POST", "/fileops/" + operation, {
            "root_id": self.root_id, "path": remote_path(source, allow_root=False),
            "to_path": remote_path(destination, allow_root=False),
        })

    def ensure_destination_free(self, path):
        remote_path(path, allow_root=False)
        try:
            self.meta(path)
        except PanError as exc:
            if exc.status != 404:
                raise
        else:
            raise PanError("目标已存在；请明确最终文件名并选择空闲目标。")

    def copy_across(self, source, destination, target_root):
        identifier(target_root)
        if target_root == self.root_id:
            return self.move_or_copy("copy", source, destination)
        self.meta(remote_path(source, allow_root=False))
        target = Pan(self.session, target_root, refresh=self.refresh, opener=self.opener,
                     timeout=self.timeout, transfer_timeout=self.transfer_timeout)
        target.ensure_destination_free(destination)
        self.session = target.session
        self.request_secrets.update(target.request_secrets)
        result = self.api("POST", "/fileops/copy_across_group", {
            "root_id": self.root_id, "path": source, "to_root_id": target_root,
            "to_path": remote_path(destination, allow_root=False),
        })
        return result

    def rollback(self, path, version):
        if not isinstance(version, int) or version <= 0:
            raise PanError("使用 versions 返回的正整数 version；不能按列表序号恢复。")
        return self.api("POST", "/fileops/rollback", {
            "root_id": self.root_id, "path": remote_path(path, allow_root=False), "to_version": version,
        })

    def set_tags(self, path, tags):
        if any(not isinstance(tag, str) or not tag.strip() for tag in tags):
            raise PanError("标签需要非空字符串；清空时明确使用 --clear。")
        return self.api("POST", "/fileops/set_tags", [("root_id", self.root_id),
                        ("path", remote_path(path, allow_root=False))] + [("tags", tag) for tag in tags])

    def set_published(self, path, published):
        return self.api("POST", "/fileops/set_publish_state", {
            "root_id": self.root_id, "path": remote_path(path, allow_root=False), "publish_state": published,
        })

    def comment_add(self, path, contents):
        if not contents or not contents.strip():
            raise PanError("评论不能为空。")
        return self.api("POST", self.file_id_url(path, "/comments"), data={"contents": contents})

    def delete(self, path):
        return self.api("DELETE", self.root_url("/files/p" + parse.quote(remote_path(path, allow_root=False), safe="/")))

    def trash(self, offset=0, limit=100):
        return self.api("GET", self.root_url("/trashes"), {"offset": offset, "limit": limit})

    def file_id_url(self, path, suffix=""):
        return self.root_url("/files/" + identifier(self.meta(path)["id"]) + suffix)

    def share(self, path, *, ttl_seconds=3600, password=None):
        if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            raise PanError("分享有效期必须是正整数秒。")
        issued_at = int(time.time() * 1000)
        route = self.file_id_url(path, "/shares")
        value = self.api("POST", route, {
            "timeout": str(ttl_seconds) + "s", "password": password,
        })
        expiry_info = value.get("expires_at") if isinstance(value, dict) else None
        creation_info = value.get("created_at") if isinstance(value, dict) else None
        expires = expiry_info.get("millis") if isinstance(expiry_info, dict) else None
        created = creation_info.get("millis", issued_at) if isinstance(creation_info, dict) else issued_at
        if not isinstance(expires, int) or abs(expires - created - ttl_seconds * 1000) > 5000:
            revoked = False
            if isinstance(value, dict) and value.get("id"):
                try:
                    self.api("DELETE", route + "/" + identifier(value["id"]))
                    revoked = True
                except PanError:
                    pass
            raise PanError("服务端没有返回所需有效期；已停止交付分享链接。",
                           details={"share_id": value.get("id") if isinstance(value, dict) else None,
                                    "revoked": revoked, "requested_ttl_seconds": ttl_seconds})
        value["url"] = ORIGIN + "/#/share?" + parse.urlencode({"id": value["id"]})
        value["url_rewritten_to_school_domain"] = True
        return redact(value, (self.session.token,))


def share_identifier(value):
    if "://" not in value:
        identifier(value)
        return value
    url = parse.urlsplit(value)
    if url.hostname not in {"pan.buct.edu.cn", "10.10.95.8"}:
        raise PanError("分享地址必须属于学校网盘。")
    query = parse.parse_qs(url.query)
    if url.fragment:
        query.update(parse.parse_qs(parse.urlsplit(url.fragment).query))
    ids = query.get("id", [])
    if len(ids) != 1:
        raise PanError("分享地址需要且只能包含一个 id。")
    identifier(ids[0])
    return ids[0]


class SharedPan(Pan):
    """Anonymous share requests use only a share token, never the account's cached token."""

    def __init__(self, share, *, opener=None, timeout=60, transfer_timeout=300):
        super().__init__(Session("", "shared"), opener=opener, timeout=timeout, transfer_timeout=transfer_timeout)
        self.share_id = share_identifier(share)
        self.route = "/s/" + identifier(self.share_id)

    def _url(self, path, params=()):
        if path != self.route and not path.startswith(self.route + "/"):
            raise PanError("匿名请求必须位于当前分享内。")
        values = list(params.items()) if isinstance(params, dict) else list(params)
        self.request_secrets.update(str(v) for k, v in values if k in {"token", "share_access_token", "password"} and v)
        values = [(k, v) for k, v in values if v is not None and k != "locale"]
        return BASE + path + "?" + parse.urlencode(values + [("locale", "zh_CN")])

    def _api_error(self, status, body):
        try:
            super()._api_error(status, body)
        except AuthRequired as exc:
            raise PanError("分享访问凭据无效；核对链接、有效期和提取码。", status=status, code=exc.code) from None

    def share_meta(self):
        return self.api("GET", self.route + "/meta")

    def share_access(self, password=None):
        if password:
            self.api("POST", self.route + "/verify_password", {"password": password})
        value = self.api("GET", self.route + "/access_token")
        if not isinstance(value, dict) or not isinstance(value.get("token"), str) or not value["token"]:
            raise PanError("服务器没有返回分享访问凭据。")
        self.request_secrets.add(value["token"])
        return value["token"]

    def share_ls(self, path="/", password=None):
        return self.api("GET", self.route + "/list_folder", {
            "relative_path": remote_path(path), "password": password,
        })

    def share_download(self, output, *, password=None, meta_id=None, version=None, offset=None, nbytes=None,
                       overwrite=False):
        if meta_id:
            identifier(meta_id)
            if any(v is not None for v in (version, offset, nbytes)):
                raise PanError("分享目录单项下载不支持版本或切片参数。")
        token = self.share_access(password)
        if meta_id:
            route = self.route + "/zip_download"
            params = {"share_access_token": token, "meta_id": meta_id, "password": password}
        else:
            route = self.route
            params = {"token": token, "password": password, "version": version, "offset": offset, "bytes": nbytes}
        return self.save_stream(route, output, params, overwrite=overwrite)

    def share_zip(self, meta_ids, output, *, password=None, overwrite=False):
        if len(meta_ids) < 2:
            raise PanError("分享打包需要选择至少两项；单项用 share-download --meta-id 保存原文件。")
        for meta_id in meta_ids:
            identifier(meta_id)
        token = self.share_access(password)
        params = [("share_access_token", token), ("password", password)] + [("meta_id", mid) for mid in meta_ids]
        return self.save_stream(self.route + "/zip_download", output, params, overwrite=overwrite)

    def share_preview(self, output, *, password=None, meta_id=None, overwrite=False):
        token = self.share_access(password)
        if meta_id is None:
            meta_id = self.share_meta().get("meta_id")
        identifier(meta_id)
        return self.save_stream(self.route + "/previews", output, {
            "token": token, "meta_id": meta_id, "password": password,
        }, overwrite=overwrite)

    def share_transfer(self, client, path, *, password=None, relative_path=None):
        client.ensure_destination_free(path)
        token = self.share_access(password)
        params = {"share_access_token": token, "root_id": client.root_id,
                  "path": remote_path(path, allow_root=False), "password": password}
        operation = "/transfer"
        if relative_path is not None:
            params["relative_path"] = remote_path(relative_path)
            operation = "/transfer_folder_item"
        return client.api("POST", self.route + operation, params)


def read_password(args):
    if not getattr(args, "password_stdin", False):
        return None
    password = sys.stdin.readline().rstrip("\r\n")
    if not password:
        raise PanError("提取码标准输入为空。")
    return password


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
        raise PanError("浏览器认证需要 Python Playwright：" + skill_runtime.auth_install_command()) from None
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


def ensure_session(cache, *, no_browser=False, endpoint=DEFAULT_CDP, wait_seconds=600, timeout=60):
    session = cache.load()
    if session:
        try:
            Pan(session, timeout=timeout).space()
            return session
        except AuthRequired:
            cache.clear()
    if no_browser:
        raise AuthRequired("没有有效的网盘会话；执行 auth 并在打开的浏览器中认证。")
    return authenticate(cache, endpoint=endpoint, wait_seconds=wait_seconds)


def build_parser():
    parser = argparse.ArgumentParser(description="北化云盘客户端；管理个人与已加入群组的文件，自动验证会话及恢复传输。",
                                     epilog="常规任务使用 upload/download；中断后重跑原命令或 resume TASK_ID。")
    parser.add_argument("--version", action="version", version="buct-pan v" + skill_runtime.release_info()["version"],
                        help="显示安装版本，不读取账号或连接网络")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--root-id", help="目标空间 ID；默认取当前账号个人根目录")
    target.add_argument("--group", help="已加入群组的完整名称、群组 ID 或 root ID")
    parser.add_argument("--no-browser", action="store_true", help="无有效会话时直接报错，供无人值守调用")
    parser.add_argument("--cdp", default=DEFAULT_CDP, help="已有/专用 Chromium 本机调试地址")
    parser.add_argument("--auth-timeout", type=int, default=600, help="等待用户认证的秒数")
    parser.add_argument("--timeout", type=float, default=60, help="普通 API 请求超时秒数，默认 60")
    parser.add_argument("--transfer-timeout", type=float, default=300, help="每块上传、提交及下载超时秒数，默认 300")
    parser.add_argument("--quiet", action="store_true", help="不显示传输进度；标准输出仍是最终 JSON")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        return commands.add_parser(name, help=help_text)

    def paging(item):
        item.add_argument("--offset", type=int, default=0)
        item.add_argument("--limit", type=int, default=100)
        item.add_argument("--all", action="store_true", dest="all_pages")
        return item

    doctor = command("doctor", "检查运行环境、浏览器和缓存；不打开登录窗口")
    doctor.add_argument("--online", action="store_true", help="同时检查校园网连接和已缓存的认证状态")

    auth = command("auth", "获取/检查/清除本地认证会话")
    mode = auth.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true", help="清除过期登录标记并重新认证")
    mode.add_argument("--status", action="store_true", help="只检查缓存和 token 有效性")
    mode.add_argument("--clear-cache", action="store_true", help="只清除本地缓存，不注销服务器会话")
    space = command("space", "空间用量及权限摘要")
    space.add_argument("--real-time", action="store_true", help="读取实时空间统计")
    command("user", "当前账号资料")
    command("clients", "公开客户端下载列表，不需要认证")
    catalog = command("api-catalog", "完整接口清单与实测状态，不需要认证")
    catalog.add_argument("--all", action="store_true", dest="all_entries")
    catalog.add_argument("--category", help="按 SDK 分类过滤，如 fileop、share、group")
    catalog.add_argument("--status", choices=["available", "conditional", "unavailable", "restricted", "stub"])
    for name, label in [("groups", "已加入群组"), ("group-roots", "可见群组目录（不代表已有权限）"),
                        ("trash", "回收站"), ("notices", "公告"), ("tags", "空间标签统计"),
                        ("links", "当前账号登录会话列表，输出隐藏 token")]:
        paging(command(name, label))
    for name, label in [("group-info", "已加入群组的详情"), ("group-members", "已加入群组成员")]:
        item = command(name, label)
        if name == "group-members":
            paging(item)
        item.add_argument("selector", nargs="?", help="完整群组名或 ID；也可用全局 --group")
    ls = paging(command("ls", "列目录"))
    ls.add_argument("path", nargs="?", default="/")
    meta = command("meta", "文件/目录元数据")
    meta.add_argument("path")
    meta_id = command("meta-id", "按文件 ID 查询元数据")
    meta_id.add_argument("meta_id")
    perms = command("permissions", "读取目录权限树；文件操作权限使用 meta")
    perms.add_argument("path", nargs="?", default="/")
    files = paging(command("files", "按后缀、标签、类型和发布状态筛选文件"))
    files.add_argument("path", nargs="?", default="/")
    files.add_argument("--suffix", action="append", default=[])
    files.add_argument("--tag")
    files.add_argument("--file-type", choices=["DOC", "PICTURE", "VIDEO", "AUDIO", "OTHER"])
    files.add_argument("--created-by")
    publication = files.add_mutually_exclusive_group()
    publication.add_argument("--published", action="store_true")
    publication.add_argument("--unpublished", action="store_true")
    files.add_argument("--time-unit", type=str.lower, choices=["year", "month", "day"])
    files.add_argument("--time-value")
    search = paging(command("search", "索引搜索；空结果不保证文件不存在"))
    search.add_argument("query")
    search.add_argument("--path", default="/")
    search.add_argument("--full-text", action="store_true")
    keywords = paging(command("keywords", "提取指定文件的索引关键词"))
    keywords.add_argument("path")
    find = command("find", "在指定目录范围遍历文件名，作为索引搜索的替代")
    find.add_argument("query")
    find.add_argument("--path", default="/")
    find.add_argument("--max-folders", type=int, default=200)
    find.add_argument("--max-results", type=int, default=1000)
    for name, label in [("download", "下载文件或整个目录；固定版本、保存进度及恢复"),
                        ("download-id", "按文件 ID 下载；固定版本及自动恢复"), ("preview", "保存预览/缩略图")]:
        item = command(name, label)
        item.add_argument("meta_id" if name == "download-id" else "path")
        item.add_argument("--output", required=True)
        item.add_argument("--overwrite", action="store_true", help="明确覆盖本地目标文件")
        if name in {"download", "download-id"}:
            item.add_argument("--offset", type=int)
            item.add_argument("--bytes", type=int, dest="nbytes")
            item.add_argument("--version", type=int)
            item.add_argument("--workers", type=int, help="并发范围数 1–128；默认按大小选择 1、4 或 8 路")
        else:
            item.add_argument("--kind", choices=["preview", "thumbnail", "pdf_preview", "previews"], default="preview")
    video_meta = command("video-meta", "读取视频编码信息，需传入视频文件")
    video_meta.add_argument("path")
    video_meta.add_argument("--version", type=int)
    zip_command = command("zip", "打包下载指定文件 ID")
    zip_command.add_argument("--meta-id", action="append", required=True)
    zip_command.add_argument("--output", required=True)
    zip_command.add_argument("--overwrite", action="store_true")
    upload = command("upload", "上传文件或整个目录；自动选择策略、保存进度及恢复，默认不覆盖")
    upload.add_argument("local")
    upload.add_argument("path")
    upload.add_argument("--overwrite", action="store_true")
    upload.add_argument("--parents", action=argparse.BooleanOptionalAction, default=True,
                        help="自动创建需要的父目录（默认开启）；--no-parents 要求父目录已存在")
    upload.add_argument("--chunk-mib", type=float, help="分块大小；默认 10 MiB，高并发时自动选择 2 MiB")
    upload.add_argument("--chunk-retries", type=int, default=CHUNK_RETRIES,
                        help="已知会话中的同块重试次数，默认 2；持续断连时细分失败范围，0 禁用自动恢复")
    upload.add_argument("--upload-mode", choices=["auto", "multipart", "chunked"], default="auto")
    upload.add_argument("--workers", type=int, help="并发分块数 1–128；默认按大小选择 1、4、16、64 或 128 路，1 为顺序传输")
    upload.add_argument("--upload-id", help="仅续传已确认状态的上传会话")
    upload.add_argument("--offset", type=int, default=0, help="服务器已确认的总字节数")
    transfers = command("transfers", "查看当前账号的传输任务")
    transfers.add_argument("--all", action="store_true", dest="all_tasks")
    for name, label in [("transfer", "查看一个传输任务"), ("resume", "恢复传输；自动选择原空间、会话和偏移"),
                        ("cancel", "取消传输并保留已确认进度")]:
        item = command(name, label)
        item.add_argument("task_id")
        if name == "resume":
            item.add_argument("--workers", type=int, help="恢复时调整并发数 1–128；默认使用原任务设置")
    verify = command("verify", "完整下载核验远端文件，可与本地源文件对照")
    verify.add_argument("path")
    verify.add_argument("--source", help="可选：与本地源文件的大小、MD5 和 SHA-256 对照")
    verify.add_argument("--workers", type=int, help="并发校验范围数 1–128；默认按大小选择 1、4 或 8 路")
    for name, label in [("mkdir", "新建目录"), ("rm", "删除到回收站"),
                        ("publish", "设置文件为已发布"), ("unpublish", "设置文件为未发布")]:
        item = command(name, label)
        item.add_argument("path")
    for name, label in [("mv", "移动/重命名，目标需含文件名"), ("cp", "同空间复制，目标需含文件名")]:
        item = command(name, label)
        item.add_argument("source")
        item.add_argument("destination")
        if name == "cp":
            target = item.add_mutually_exclusive_group()
            target.add_argument("--to-group", help="目标已加入群组名称/ID")
            target.add_argument("--to-root-id", help="目标空间 root ID")
    rollback = command("rollback", "恢复一个已列出的历史版本")
    rollback.add_argument("path")
    rollback.add_argument("--version", type=int, required=True)
    set_tags = command("set-tags", "替换文件标签或明确清空")
    set_tags.add_argument("path")
    tag_selection = set_tags.add_mutually_exclusive_group(required=True)
    tag_selection.add_argument("--tag", action="append")
    tag_selection.add_argument("--clear", action="store_true")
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
    for name, label in [("comment-add", "添加评论，内容从标准输入读取"),
                        ("comment-get", "读取一个评论"), ("comment-rm", "删除一个或该文件全部评论")]:
        item = command(name, label)
        item.add_argument("path")
        if name == "comment-get":
            item.add_argument("--comment-id", required=True)
        elif name == "comment-rm":
            selected = item.add_mutually_exclusive_group(required=True)
            selected.add_argument("--comment-id")
            selected.add_argument("--all", action="store_true", dest="all_comments")
    share_get = command("share-get", "读取一个已创建分享（密码隐藏）")
    share_get.add_argument("path")
    share_get.add_argument("--share-id", required=True)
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
    notice = command("notice", "读取一个公告")
    notice.add_argument("notice_id")
    stats = command("stats", "当前空间的文件、容量和上传统计")
    stats.add_argument("--kind", choices=["summary", "top", "files", "bytes"], default="summary")
    paging(stats)
    stats.add_argument("--file-type", choices=["DOC", "PICTURE", "VIDEO", "AUDIO", "OTHER"], default="DOC")
    stats.add_argument("--category", type=str.lower, choices=["year", "month", "day"], default="year")
    for name, label in [("share-meta", "匿名分享元数据"), ("share-ls", "匿名分享目录"),
                        ("share-download", "匿名分享或目录内单项下载"), ("share-zip", "匿名分享内至少两项打包下载"),
                        ("share-preview", "保存匿名分享预览"), ("share-transfer", "转存指定分享到目标空间")]:
        item = command(name, label)
        item.add_argument("share", help="分享 ID 或学校网盘分享链接")
        if name != "share-meta":
            item.add_argument("--password-stdin", action="store_true")
        if name == "share-ls":
            item.add_argument("--path", default="/")
        elif name == "share-transfer":
            item.add_argument("path")
            item.add_argument("--relative-path", help="转存分享目录内单项时指定分享内路径")
        elif name in {"share-download", "share-preview", "share-zip"}:
            item.add_argument("--output", required=True)
            item.add_argument("--overwrite", action="store_true")
            item.add_argument("--meta-id", action="append" if name == "share-zip" else "store", required=name == "share-zip")
            if name == "share-download":
                item.add_argument("--version", type=int)
                item.add_argument("--offset", type=int)
                item.add_argument("--bytes", type=int, dest="nbytes")
    return parser


def dispatch(args, client):
    name = args.command

    def page(fetch):
        return client.paged(fetch, offset=args.offset, limit=args.limit, all_pages=args.all_pages)

    def transfers():
        from transfers import ProgressReporter
        progress = None if getattr(args, "quiet", False) else ProgressReporter()
        return client.transfers(progress=progress)

    if name in {"upload", "download", "download-id", "verify", "resume"}:
        from parallel_io import select_workers
        try:
            select_workers(args.workers, 0)
        except ValueError as exc:
            raise PanError(str(exc)) from None

    if name in {"transfers", "transfer", "resume", "cancel"}:
        manager = transfers()
        if name == "transfers":
            return manager.store.list(manager.account, all_tasks=args.all_tasks)
        if name == "resume":
            return manager.resume(args.task_id, workers=args.workers)
        if name == "cancel":
            return manager.store.cancel(args.task_id, manager.account)
        task = manager.store.load(args.task_id)
        if task is None or task.get("account") != manager.account:
            raise PanError("当前账号没有这个传输任务。")
        return manager.store.summary(task)
    if name == "verify":
        from transfers import fingerprint, valid_md5
        metadata = client.meta(args.path)
        if metadata.get("is_dir") or type(metadata.get("size", {}).get("bytes")) is not int or metadata.get("version") is None:
            raise PanError("完整核验需要带大小和版本的远端文件。")
        source = fingerprint(Path(args.source).expanduser().absolute()) if args.source else None
        size = metadata["size"]["bytes"]
        if source and source["bytes"] != size:
            raise PanError("远端大小与本地源文件不一致。")
        expected = source["md5"] if source else metadata["md5"] if valid_md5(metadata.get("md5")) else None
        result = client._verify_download(args.path, size, expected, metadata["version"], meta_id=metadata.get("id"), workers=args.workers)
        if source and result["verified_sha256"] != source["sha256"]:
            raise PanError("远端 SHA-256 与本地源文件不一致。")
        return {"path": args.path, "version": metadata["version"], "bytes": size,
                "md5": result["verified_md5"], "sha256": result["verified_sha256"], "verified_by": "download",
                "verification_workers": result.get("verification_workers", 1),
                "integrity": "source_md5_sha256" if source else "server_md5" if expected else "size_and_version"}

    if name == "space":
        return client.space(real_time=args.real_time)
    if name == "user":
        return client.api("GET", "/users/" + identifier(client.session.user_id))
    if name == "ls":
        return page(lambda off, lim: client.ls(args.path, off, lim))
    if name == "meta":
        return client.meta(args.path)
    if name == "meta-id":
        return client.meta_id(args.meta_id)
    if name == "permissions":
        return client.permissions(args.path)
    if name == "files":
        if (args.time_unit is None) != (args.time_value is None):
            raise PanError("时间筛选需要同时指定 --time-unit 和 --time-value。")
        return page(lambda off, lim: client.list_files(args.path, off, lim, file_type=args.file_type,
                    suffixes=args.suffix, tag=args.tag, created_by=args.created_by,
                    published=True if args.published else False if args.unpublished else None,
                    time_unit=args.time_unit, time_value=args.time_value))
    if name == "groups":
        return page(client.groups)
    if name == "group-roots":
        return page(lambda off, lim: client.api("GET", "/groups/list_group_roots", {"offset": off, "limit": lim}))
    if name in {"group-info", "group-members"}:
        group = client.use_group(args.selector) if args.selector is not None else getattr(client, "selected_group", None)
        if group is None:
            raise PanError("请提供已加入群组的完整名称/ID，或使用全局 --group。")
        route = "/groups/" + identifier(group["id"])
        if name == "group-info":
            return client.api("GET", route)
        return page(lambda off, lim: client.api("GET", route + "/users", {"offset": off, "limit": lim}))
    if name == "links":
        return page(lambda off, lim: client.api("GET", "/users/" + identifier(client.session.user_id) + "/links",
                                                {"offset": off, "limit": lim}))
    if name == "search":
        return page(lambda off, lim: client.search(args.query, args.path, off, lim, full_text=args.full_text))
    if name == "keywords":
        meta_id = client.meta(args.path)["id"]
        return page(lambda off, lim: client.api("GET", "/search/extract_keywords", {
            "root_id": client.root_id, "meta_id": meta_id, "offset": off, "limit": lim,
        }))
    if name == "find":
        return client.find(args.query, args.path, max_folders=args.max_folders, max_results=args.max_results)
    if name in {"download", "download-id"}:
        if (args.offset is not None and args.offset < 0) or (args.nbytes is not None and args.nbytes < 0):
            raise PanError("下载 offset/bytes 必须 >= 0；bytes 是长度，不能传 start-end。")
        if name == "download-id":
            metadata = client.meta_id(args.meta_id)
            if not metadata.get("path"):
                raise PanError("按 ID 查询的文件没有返回路径；无法固定版本并保存续传状态。")
            return transfers().download(metadata["path"], args.output, offset=args.offset or 0, nbytes=args.nbytes,
                                        version=args.version, overwrite=args.overwrite, workers=args.workers)
        return transfers().download(args.path, args.output, offset=args.offset or 0, nbytes=args.nbytes,
                                    version=args.version, overwrite=args.overwrite, workers=args.workers)
    if name == "preview":
        return client.save_stream(client.file_id_url(args.path, "/" + args.kind), args.output, overwrite=args.overwrite)
    if name == "video-meta":
        return client.api("GET", client.file_id_url(args.path, "/video_meta"), {"version": args.version})
    if name == "zip":
        for meta_id in args.meta_id:
            identifier(meta_id)
        return client.save_stream(client.root_url("/files/zip_download"), args.output,
                                  [("meta_id", x) for x in args.meta_id], overwrite=args.overwrite)
    if name == "upload":
        if args.chunk_mib is not None and (not math.isfinite(args.chunk_mib) or args.chunk_mib <= 0):
            raise PanError("分块大小必须是有限的正 MiB 数。")
        if args.upload_id or args.offset:
            if args.workers is not None and args.workers != 1:
                raise PanError("手动 upload-id/offset 只使用顺序传输；用普通 upload 自动保存和恢复并发进度。")
            client.verification_workers = args.workers
            return client.upload(args.local, args.path, overwrite=args.overwrite, parents=args.parents,
                                 chunk_size=CHUNK_SIZE if args.chunk_mib is None else int(args.chunk_mib * 1024 * 1024),
                                 upload_id=args.upload_id, offset=args.offset,
                                 mode=args.upload_mode, chunk_retries=args.chunk_retries)
        return transfers().upload(args.local, args.path, overwrite=args.overwrite, parents=args.parents,
                                  chunk_size=None if args.chunk_mib is None else int(args.chunk_mib * 1024 * 1024), mode=args.upload_mode,
                                  chunk_retries=args.chunk_retries, workers=args.workers)
    if name == "mkdir":
        return client.mkdir(args.path)
    if name in {"mv", "cp"}:
        if name == "cp" and (args.to_group is not None or args.to_root_id is not None):
            target_root = args.to_root_id
            if args.to_group is not None:
                target = Pan(client.session, opener=client.opener, refresh=client.refresh,
                             timeout=client.timeout, transfer_timeout=client.transfer_timeout)
                target_root = target.use_group(args.to_group)["root_id"]
                client.session = target.session
                client.request_secrets.update(target.request_secrets)
            return client.copy_across(args.source, args.destination, target_root)
        return client.move_or_copy("move" if name == "mv" else "copy", args.source, args.destination)
    if name == "rollback":
        return client.rollback(args.path, args.version)
    if name == "set-tags":
        return client.set_tags(args.path, [] if args.clear else args.tag)
    if name in {"publish", "unpublish"}:
        return client.set_published(args.path, name == "publish")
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
    if name == "comment-add":
        return client.comment_add(args.path, sys.stdin.read())
    if name in {"comment-get", "comment-rm"}:
        route = client.file_id_url(args.path, "/comments")
        if args.comment_id:
            route += "/" + identifier(args.comment_id)
        return client.api("GET" if name == "comment-get" else "DELETE", route)
    if name == "share-get":
        return client.api("GET", client.file_id_url(args.path, "/shares/" + identifier(args.share_id)))
    if name == "share":
        return client.share(args.path, ttl_seconds=args.ttl_seconds, password=read_password(args))
    if name == "unshare":
        route = client.file_id_url(args.path, "/shares")
        if args.share_id:
            route += "/" + identifier(args.share_id)
        return client.api("DELETE", route)
    if name == "delta":
        return client.api("POST", "/delta", {"root_id": client.root_id, "cursor_id": args.cursor})
    if name == "notices":
        return page(lambda off, lim: client.api("GET", "/notices", {"offset": off, "limit": lim}))
    if name == "notice":
        return client.api("GET", "/notices/" + identifier(args.notice_id))
    if name == "stats":
        suffix = {"summary": "root_summary", "top": "top", "files": "file_summary", "bytes": "byte_summary"}[args.kind]
        route = "/statistics/" + identifier(client.root_id) + "/" + suffix
        if args.kind == "files":
            return page(lambda off, lim: client.api("GET", route, {
                "file_type": args.file_type, "category": args.category, "offset": off, "limit": lim,
            }))
        if args.all_pages or args.offset:
            raise PanError("此统计接口没有已验证的分页；--all/--offset 仅用于 stats --kind files。")
        return client.api("GET", route, {"limit": args.limit} if args.kind == "top" else {})
    if name == "tags":
        return page(lambda off, lim: client.api("GET", "/statistics/" + identifier(client.root_id) + "/top_tags",
                                              {"offset": off, "limit": lim}))
    if name == "share-transfer":
        shared = SharedPan(args.share, timeout=client.timeout, transfer_timeout=client.transfer_timeout)
        return shared.share_transfer(client, args.path, password=read_password(args), relative_path=args.relative_path)
    raise PanError("未识别的命令。")


def dispatch_shared(args, client):
    name = args.command
    if name == "share-meta":
        return client.share_meta()
    password = read_password(args)
    if name == "share-ls":
        return client.share_ls(args.path, password)
    if name == "share-download":
        if (args.offset is not None and args.offset < 0) or (args.nbytes is not None and args.nbytes < 0):
            raise PanError("下载 offset/bytes 必须 >= 0。")
        return client.share_download(args.output, password=password, meta_id=args.meta_id, version=args.version,
                                     offset=args.offset, nbytes=args.nbytes, overwrite=args.overwrite)
    if name == "share-zip":
        return client.share_zip(args.meta_id, args.output, password=password, overwrite=args.overwrite)
    if name == "share-preview":
        return client.share_preview(args.output, password=password, meta_id=args.meta_id, overwrite=args.overwrite)
    raise PanError("未识别的匿名分享命令。")


def api_catalog(args):
    path = Path(__file__).resolve().parents[1] / "references/endpoints.json"
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
        required = ("checked_at", "frontend", "source", "scope", "probed_definitions", "entries")
        if (not isinstance(catalog, dict) or any(key not in catalog for key in required)
                or not isinstance(catalog["entries"], list)
                or any(not isinstance(entry, dict) or not isinstance(entry.get("sdk"), str)
                       or entry.get("status") not in {"available", "conditional", "unavailable", "restricted", "stub"}
                       for entry in catalog["entries"])):
            raise ValueError
    except (OSError, ValueError):
        raise PanError("接口清单缺失或损坏；请安装完整 skill 包。", code="invalid_api_catalog") from None
    entries = catalog["entries"]
    if args.category:
        categories = sorted({e["sdk"].split(".")[0] for e in entries})
        if args.category not in categories:
            raise PanError("未知 SDK 分类；可用分类：" + ", ".join(categories))
        entries = [e for e in entries if e["sdk"].split(".")[0] == args.category]
    if args.status:
        entries = [e for e in entries if e["status"] == args.status]
    counts = {}
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    result = {key: catalog[key] for key in ("checked_at", "frontend", "source")}
    result.update({"scope": catalog["scope"], "probed_definitions": catalog["probed_definitions"],
                   "total": len(entries), "counts": counts})
    if args.all_entries or args.category or args.status:
        result["entries"] = entries
    return result


def emit(value, secrets=()):
    print(json.dumps(redact(value, secrets), ensure_ascii=False, indent=2))


def diagnose(args):
    import importlib.util
    cached = SessionCache().load()
    browser_connected = False
    try:
        cdp_info(args.cdp)
        browser_connected = True
    except (OSError, ValueError):
        pass
    playwright = importlib.util.find_spec("playwright") is not None
    release = skill_runtime.release_info()
    result = {"skill_version": release["version"], "version_source": release["source"],
              "python_version": sys.version.split()[0], "python_supported": skill_runtime.python_supported(),
              "python_requirement": skill_runtime.PYTHON_REQUIREMENT,
              "cache_protection": "windows_dpapi" if os.name == "nt" else "user_private_file",
              "playwright_available": playwright, "browser_connected": browser_connected,
              "cached_session": cached is not None, "authenticated": None,
              "task_storage": str(state_dir() / "transfers"), "online_checked": args.online}
    if not playwright:
        result["install_dependency"] = skill_runtime.auth_install_command()
    if args.online:
        try:
            if cached:
                Pan(cached, timeout=args.timeout).space()
                result.update(network_reachable=True, authenticated=True)
            else:
                with request.build_opener(SameOriginRedirect()).open(BASE + "/clients/list_distinct_clients", timeout=args.timeout):
                    pass
                result.update(network_reachable=True, authenticated=False)
        except (PanError, OSError, error.URLError) as exc:
            status = getattr(exc, "status", getattr(exc, "code", None))
            result.update(network_reachable=isinstance(status, int),
                          authenticated=False if isinstance(exc, AuthRequired) or not cached else None,
                          network_status=status if isinstance(status, (int, str)) else None)
    return result


def main(argv=None):
    secrets = []
    try:
        args = build_parser().parse_args(argv)
        if args.auth_timeout < 1:
            raise PanError("认证等待时间必须 > 0。")
        if any(not math.isfinite(v) or v <= 0 for v in (args.timeout, args.transfer_timeout)):
            raise PanError("接口和传输超时必须是有限的正秒数。")
        if args.command != "doctor" and not skill_runtime.python_supported():
            raise PanError("需要 Python 3.11 或更高版本；请使用符合要求的 Python 重新运行。",
                           code="unsupported_python", details={"requires_python": skill_runtime.PYTHON_REQUIREMENT})
        if args.command == "api-catalog":
            emit(api_catalog(args))
            return 0
        if args.command == "doctor":
            emit(diagnose(args))
            return 0
        if args.command in {"share-meta", "share-ls", "share-download", "share-zip", "share-preview"}:
            shared = SharedPan(args.share, timeout=args.timeout, transfer_timeout=args.transfer_timeout)
            emit(dispatch_shared(args, shared), shared.request_secrets)
            return 0
        if args.command == "clients":
            with request.build_opener(SameOriginRedirect()).open(BASE + "/clients/list_distinct_clients", timeout=args.timeout) as response:
                emit(json.load(response))
            return 0
        cache = SessionCache()
        cached = cache.load()
        if cached:
            secrets.append(cached.token)
        if args.command in {"transfers", "transfer", "cancel"}:
            if cached is None:
                raise AuthRequired("没有当前账号的缓存；先完成 auth，再查看或取消该账号的本地传输任务。")
            emit(dispatch(args, Pan(cached, args.root_id, timeout=args.timeout,
                                   transfer_timeout=args.transfer_timeout)), secrets)
            return 0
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
                    Pan(cached, timeout=args.timeout).space()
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
                session = ensure_session(cache, no_browser=args.no_browser, endpoint=args.cdp, wait_seconds=args.auth_timeout,
                                         timeout=args.timeout)
            emit({"authenticated": True, "root_id": session.root_id, "user_id": session.user_id, "token_cached": True})
            return 0
        session = ensure_session(cache, no_browser=args.no_browser, endpoint=args.cdp, wait_seconds=args.auth_timeout,
                                 timeout=args.timeout)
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

        client = Pan(session, args.root_id, refresh=refresh, timeout=args.timeout, transfer_timeout=args.transfer_timeout)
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
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
