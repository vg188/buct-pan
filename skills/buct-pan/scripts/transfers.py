"""Managed transfers: durable tasks, automatic strategies, and version-pinned downloads.

This module stores no authentication token. The CLI and Python facade use the same
task engine; pan.Pan remains the small, independently testable HTTP client.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
from queue import Empty, SimpleQueue
import sys
import tempfile
import threading
import time
from urllib import parse

import pan
from parallel_io import PARALLEL_UPLOAD_CHUNK_BYTES, READ_WORKERS, byte_ranges, parallel_jobs, select_workers

RANGE_BYTES = 32 * 1024 * 1024
READ_RETRIES = 2
TASK_SCHEMA = 1


def replace_journal(temporary, target):
    """Keep the old checkpoint while a Windows reader briefly holds the file."""
    for attempt in range(5):
        try:
            os.replace(temporary, target)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 4:
                raise
            time.sleep(0.02 * 2 ** attempt)


def account_key(client):
    value = "\0".join((pan.ORIGIN, client.session.root_id, client.session.user_id))
    return hashlib.sha256(value.encode()).hexdigest()


def canonical_remote(path):
    pan.remote_path(path)
    return "/" + "/".join(part for part in path.split("/") if part)


def fingerprint(path):
    md5, sha256 = hashlib.md5(), hashlib.sha256()
    try:
        before = path.stat()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                md5.update(block)
                sha256.update(block)
        after = path.stat()
    except OSError as exc:
        raise pan.PanError("无法读取本地文件或计算校验值；检查路径和文件访问权限。",
                           details={"failure_stage": "local_io", "errno": exc.errno}) from None
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise pan.PanError("计算校验值时源文件发生变化；请在文件写入完成后重试。")
    return {"bytes": before.st_size, "mtime_ns": before.st_mtime_ns,
            "md5": md5.hexdigest(), "sha256": sha256.hexdigest()}


def same_content(first, second):
    return (isinstance(first, dict) and isinstance(second, dict)
            and all(first.get(key) == second.get(key) for key in ("bytes", "md5", "sha256")))


def file_meta(value):
    if not isinstance(value, dict):
        return None
    return {key: value[key] for key in ("id", "version", "size", "md5", "is_dir", "path") if key in value}


def valid_md5(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{32}", value) is not None


def transient_read(exc):
    return exc.status in {500, 502, 503, 504} or (
        exc.status is None and (exc.details or {}).get("failure_stage") in {"request", "response", "decode", "read_range"})


def walk_error(exc):
    raise pan.PanError("无法完整读取上传目录；已停止，避免漏传文件。",
                       details={"failure_stage": "local_io", "errno": exc.errno}) from None


def upload_options(mode, chunk_size, chunk_retries):
    if (mode not in {"auto", "multipart", "chunked"}
            or (chunk_size is not None and (type(chunk_size) is not int or chunk_size <= 0))):
        raise pan.PanError("上传模式或分块大小不正确。")
    if type(chunk_retries) is not int or not 0 <= chunk_retries <= 10:
        raise pan.PanError("分块重试次数必须是 0 到 10 的整数。")


def worker_options(workers, size=0, *, direction="read"):
    try:
        return select_workers(workers, size, direction=direction)
    except ValueError as exc:
        raise pan.PanError(str(exc)) from None


def merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


class TaskLock:
    """An OS lock is released on process death; a stale lock file cannot block resume."""

    def __init__(self, path):
        self.path, self.stream = path, None

    def __enter__(self):
        self.stream = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.stream.seek(0, os.SEEK_END)
                if not self.stream.tell():
                    self.stream.write(b"0")
                    self.stream.flush()
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.stream.close()
            raise pan.PanError("同一目标已有传输在执行；等待该任务完成或取消后再试。",
                               code="transfer_busy") from None
        return self

    def __exit__(self, *args):
        if os.name == "nt":
            import msvcrt
            self.stream.seek(0)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        self.stream.close()


class TaskStore:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory is not None else pan.state_dir() / "transfers"
        pan.private_directory(self.directory)

    def _path(self, task_id, suffix=".json"):
        if not isinstance(task_id, str) or not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise pan.PanError("传输任务 ID 格式不正确。")
        return self.directory / (task_id + suffix)

    def load(self, task_id):
        path = self._path(task_id)
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("schema") != TASK_SCHEMA or value.get("id") != task_id:
                raise ValueError
            if (value.get("direction") not in {"upload", "download", "upload-directory", "download-directory"}
                or value.get("status") not in {"pending", "running", "interrupted", "failed", "uncertain", "completed", "cancelled"}
                or value.get("phase") not in {"prepare", "chunk", "multipart", "commit", "verify", "download", "publish", "queue", "complete"}
                or not all(isinstance(value.get(key), str) for key in ("account", "root_id", "source", "destination"))
                or type(value.get("confirmed_offset")) is not int or value["confirmed_offset"] < 0):
                raise ValueError
            if "workers" in value:
                select_workers(value["workers"], 0)
            if "eof_confirmed" in value and type(value["eof_confirmed"]) is not bool:
                raise ValueError
            if "uploaded_ranges" in value:
                ranges, size = value["uploaded_ranges"], value.get("total_bytes")
                if not isinstance(ranges, list) or type(size) is not int or size < 0:
                    raise ValueError
                previous_end = -1
                for interval in ranges:
                    if (not isinstance(interval, list) or len(interval) != 2
                        or any(type(bound) is not int for bound in interval)
                        or not 0 <= interval[0] < interval[1] <= size or interval[0] <= previous_end):
                        raise ValueError
                    previous_end = interval[1]
                prefix = ranges[0][1] if ranges and ranges[0][0] == 0 else 0
                if prefix != value["confirmed_offset"]:
                    raise ValueError
            return value
        except (OSError, ValueError, UnicodeError):
            raise pan.PanError("本地传输记录损坏；已保留记录，避免误重传或误覆盖。",
                               code="transfer_state_invalid", details={"task_id": task_id}) from None

    def save(self, task):
        task["schema"], task["updated_at"] = TASK_SCHEMA, time.time()
        target = self._path(task["id"])
        descriptor, name = tempfile.mkstemp(prefix="task-", dir=self.directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(task, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name != "nt":
                temporary.chmod(0o600)
            replace_journal(temporary, target)
        except OSError as exc:
            raise pan.PanError("本地传输记录无法写入；已停止后续网络写入。",
                               code="transfer_state_write_failed", details={"task_id": task["id"], "saved_progress": False,
                               "errno": exc.errno, "winerror": getattr(exc, "winerror", None)}) from None
        finally:
            temporary.unlink(missing_ok=True)

    def lock(self, key):
        return TaskLock(self.directory / (hashlib.sha256(key.encode()).hexdigest() + ".lock"))

    def cancelled(self, task_id):
        return self._path(task_id, ".cancel").exists()

    def clear_cancel(self, task_id):
        self._path(task_id, ".cancel").unlink(missing_ok=True)

    def cancel(self, task_id, account):
        task = self.load(task_id)
        if task is None or task.get("account") != account:
            raise pan.PanError("当前账号没有这个传输任务。")
        requested = task.get("status") != "completed"
        if requested:
            descriptor = os.open(self._path(task_id, ".cancel"), os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(descriptor)
            for child in task.get("children", []):
                self.cancel(child, account)
        return {"task_id": task_id, "cancel_requested": requested,
                "message": "保留已确认进度；运行中的请求返回后停止。" if requested else "任务已完成。"}

    def list(self, account, *, all_tasks=False):
        tasks = [self.load(path.stem) for path in self.directory.glob("[0-9a-f]*.json")]
        tasks = [task for task in tasks if task and task.get("account") == account]
        tasks.sort(key=lambda task: task.get("updated_at", 0), reverse=True)
        selected = tasks if all_tasks else tasks[:100]
        return {"total": len(tasks), "entries": [self.summary(task) for task in selected],
                "truncated": len(selected) < len(tasks)}

    def summary(self, task):
        result = {key: task.get(key) for key in ("id", "root_id", "direction", "source", "destination", "status", "phase",
                  "confirmed_offset", "total_bytes", "workers", "uploaded_ranges", "updated_at", "children", "error") if key in task}
        result["cancel_requested"] = self.cancelled(task["id"])
        return result

    def unfinished(self, account, root_id, direction, destination):
        tasks = [self.load(path.stem) for path in self.directory.glob("[0-9a-f]*.json")]
        tasks = [task for task in tasks if task and task.get("account") == account
                 and task.get("root_id") == root_id and task.get("direction") == direction
                 and task.get("destination") == destination and task.get("status") != "completed"]
        return sorted(tasks, key=lambda task: task.get("updated_at", 0), reverse=True)


class ProgressReporter:
    """Progress is stderr JSON; stdout remains one final machine-readable result."""

    def __init__(self, stream=None):
        self.stream = stream or sys.stderr
        self.last, self.phase = 0, None

    def __call__(self, event):
        now = time.monotonic()
        phase = (event.get("task_id"), event.get("phase"))
        if phase != self.phase or now - self.last >= 1 or event.get("status") == "completed":
            print(json.dumps(event, ensure_ascii=False), file=self.stream, flush=True)
            self.last, self.phase = now, phase


class ManagedMultipartBody(pan.MultipartBody):
    def __init__(self, original, manager, task):
        self.original, self.manager, self.task = original, manager, task
        for key in ("source", "size", "prefix", "suffix", "content_type", "content_length"):
            setattr(self, key, getattr(original, key))

    def __iter__(self):
        for block in self.original:
            self.manager.check_cancel(self.task)
            yield block
            self.manager.notify(self.task, sent_bytes=self.original.sent_bytes)


class ManagedPan(pan.Pan):
    def __init__(self, prototype, manager, task):
        super().__init__(prototype.session, task["root_id"], refresh=prototype.refresh, opener=prototype.opener,
                         timeout=prototype.timeout, transfer_timeout=prototype.transfer_timeout)
        self.prototype, self.manager, self.task = prototype, manager, task
        self.request_secrets = prototype.request_secrets
        self._refresh_lock, self._refresh_state = prototype._refresh_lock, prototype._refresh_state
        self.verification_workers = prototype.verification_workers
        self.request_count = None

    def _verification_progress(self, offset, total, workers=None):
        self.manager.notify(self.task, verified_bytes=offset, workers=workers)

    def _check_transfer_cancel(self):
        self.manager.check_cancel(self.task)

    def _open(self, *args, **kwargs):
        self.manager.check_cancel(self.task)
        with self._refresh_lock:
            self.session = self.prototype.session
        try:
            return super()._open(*args, **kwargs)
        finally:
            self.prototype.session = self.session

    def api(self, method, route, params=(), data=None):
        self.manager.check_cancel(self.task)
        query = dict(params)
        if route == "/chunked_upload":
            if self.request_count is not None:
                if self.request_count >= pan.CHUNK_ADAPTIVE_REQUESTS:
                    raise pan.PanError("本块恢复达到请求上限；已保存最后确认进度。",
                                       details={"failure_stage": "adaptive_limit"})
                self.request_count += 1
            self.manager.checkpoint(self.task, phase="chunk")
        elif route == "/fileops/commit_chunked_upload":
            self.manager.checkpoint(self.task, phase="commit")
        elif isinstance(data, pan.MultipartBody):
            self.manager.checkpoint(self.task, phase="multipart")
            data = ManagedMultipartBody(data, self.manager, self.task)
        result = super().api(method, route, params, data)
        if route == "/chunked_upload":
            if (isinstance(result, dict) and isinstance(result.get("id"), str) and result["id"]
                and (not query.get("upload_id") or result["id"] == query["upload_id"])
                and type(result.get("offset")) is int and result["offset"] == query.get("offset", 0) + len(data)):
                update = {"phase": "chunk", "upload_id": result["id"], "confirmed_offset": result["offset"]}
                if len(data) and result["offset"] == self.task.get("total_bytes"):
                    update["eof_confirmed"] = True
                if "uploaded_ranges" in self.task:
                    ranges = self.task["uploaded_ranges"]
                    if len(data):
                        ranges = merge_ranges(ranges + [[query.get("offset", 0), result["offset"]]])
                    update.update(uploaded_ranges=ranges,
                                  confirmed_offset=ranges[0][1] if ranges and ranges[0][0] == 0 else 0)
                expiry = result.get("expires_at")
                if isinstance(expiry, dict) and type(expiry.get("millis")) is int:
                    update["expires_at"] = expiry["millis"] / 1000
                self.manager.checkpoint(self.task, **update)
        elif route == "/fileops/commit_chunked_upload" or isinstance(data, pan.MultipartBody):
            self.manager.checkpoint(self.task, phase="verify", committed=file_meta(result))
        return result

    def _upload_chunk(self, upload_id, offset, block, retries):
        self.request_count = 0
        counts = {"retries": 0, "subdivisions": 0}

        def send(start, payload):
            try:
                state, used = super(ManagedPan, self)._upload_chunk(upload_id, start, payload, retries)
            except pan.PanError as exc:
                counts["retries"] += (exc.details or {}).get("failed_chunk_retries_used", 0)
                counts["subdivisions"] += (exc.details or {}).get("chunk_subdivisions", 0)
                if exc.status != 413 or not upload_id or not retries or len(payload) <= 1:
                    raise
                counts["subdivisions"] += 1
                size = max(1, (len(payload) + 15) // 16)
                for position in range(0, len(payload), size):
                    state = send(start + position, payload[position:position + size])
                return state
            counts["retries"] += used
            counts["subdivisions"] += state.get("_chunk_subdivisions", 0)
            return state
        try:
            state = send(offset, block)
            return {**state, "_chunk_subdivisions": counts["subdivisions"]}, counts["retries"]
        finally:
            self.request_count = None


class ChunkRequestBudget:
    """One request limit shared by an original range and every descendant."""

    def __init__(self, offset, size):
        self.offset, self.size, self.requests = offset, size, 0
        self.lock = threading.Lock()

    def consume(self):
        with self.lock:
            if self.requests >= pan.CHUNK_ADAPTIVE_REQUESTS:
                raise pan.PanError("本块恢复达到请求上限；已保存最后确认进度。",
                                   details={"failure_stage": "adaptive_limit",
                                            "chunk_offset": self.offset, "chunk_bytes": self.size,
                                            "chunk_adaptive_requests": self.requests,
                                            "chunk_adaptive_request_limit": pan.CHUNK_ADAPTIVE_REQUESTS})
            self.requests += 1


class ChunkWorkerPan(ManagedPan):
    """Workers acknowledge ranges to one coordinator; they never mutate a journal."""

    def __init__(self, prototype, manager, task, acknowledgements, check_stop, budget):
        super().__init__(prototype, manager, task)
        self.acknowledgements, self.check_stop = acknowledgements, check_stop
        self.budget = budget

    def _upload_chunk(self, upload_id, offset, block, retries):
        try:
            return super(ManagedPan, self)._upload_chunk(upload_id, offset, block, retries, defer_split=True)
        except pan.PanError as exc:
            exc.details = {**(exc.details or {}), "chunk_adaptive_requests": self.budget.requests,
                           "chunk_adaptive_request_limit": pan.CHUNK_ADAPTIVE_REQUESTS,
                           "original_chunk_offset": self.budget.offset, "original_chunk_bytes": self.budget.size}
            raise

    def api(self, method, route, params=(), data=None):
        self.check_stop()
        self.manager.check_cancel(self.task)
        if route != "/chunked_upload" or method != "POST":
            raise pan.PanError("并发上传工作线程只能发送已知会话的数据块。")
        self.budget.consume()
        query = dict(params)
        result = self.prototype.api(method, route, params, data)
        if (isinstance(result, dict) and result.get("id") == query.get("upload_id")
            and type(result.get("offset")) is int):
            start, end = query["offset"], query["offset"] + len(data)
            if result["offset"] != end:
                raise pan.PanError("并发分块的 offset 契约不一致，改用顺序传输。",
                                   code="parallel_offset_unsupported", details={"failure_stage": "protocol"})
            expiry = result.get("expires_at")
            self.acknowledgements.put((start, end, expiry))
        return result


class TransferManager:
    def __init__(self, client, *, store=None, progress=None):
        self.client = client
        self.store = store or TaskStore()
        self.progress = progress
        self.account = account_key(client)
        self.parent_task = None
        self._timing, self._verified = {}, {}

    def checkpoint(self, task, **changes):
        task.update(changes)
        self.store.save(task)
        self.notify(task)

    def notify(self, task, *, sent_bytes=None, verified_bytes=None, workers=None):
        if self.progress:
            total, offset = task.get("total_bytes", 0), task.get("confirmed_offset", 0)
            if task["phase"] == "chunk" and "uploaded_ranges" in task:
                offset = sum(end - start for start, end in task["uploaded_ranges"])
            if verified_bytes is not None:
                self._verified[task["id"]] = verified_bytes
            if task["phase"] == "verify":
                offset = self._verified.get(task["id"], 0)
            event = {"event": "transfer_progress", "task_id": task["id"], "direction": task["direction"],
                     "phase": task["phase"], "status": task["status"], "bytes": offset, "total": total,
                     "percent": round(100 * offset / total, 1) if total else 0}
            if sent_bytes is not None:
                event.update(sent_bytes=sent_bytes, percent=round(100 * sent_bytes / total, 1) if total else 0)
            key, now = (task["id"], task["phase"]), time.monotonic()
            started, initial = self._timing.setdefault(key, (now, offset))
            elapsed = now - started
            speed = max(0, offset - initial) / elapsed if elapsed > 0 else 0
            event.update(workers=workers if workers is not None else task.get("workers") or 1,
                         speed_mib_s=round(speed / (1024 * 1024), 2))
            if speed:
                event["eta_seconds"] = round(max(0, total - offset) / speed)
            self.progress(event)

    def check_cancel(self, task):
        if self.store.cancelled(task["id"]) or (self.parent_task and self.store.cancelled(self.parent_task)):
            raise pan.PanError("传输已取消，已确认进度保留，可直接恢复任务。", code="transfer_cancelled")

    def _task(self, direction, source, destination, root_id=None, generation=""):
        root_id = root_id or self.client.root_id
        key = "\0".join((self.account, root_id, direction, source, destination, generation))
        task_id = hashlib.sha256(key.encode()).hexdigest()[:32]
        existing = self.store.load(task_id)
        if existing:
            return existing
        return {"schema": TASK_SCHEMA, "id": task_id, "account": self.account, "root_id": root_id,
                "direction": direction, "source": source, "destination": destination, "phase": "prepare",
                "status": "pending", "confirmed_offset": 0, "created_at": time.time(), "generation": generation}

    def _meta(self, client, path):
        for attempt in range(READ_RETRIES + 1):
            try:
                return client.meta(path)
            except pan.PanError as exc:
                if exc.status == 404:
                    return None
                if attempt == READ_RETRIES or not transient_read(exc):
                    raise
                time.sleep(min(2 ** attempt, 5))

    def _failure(self, task, exc):
        details = dict(exc.details or {})
        if exc.code == "transfer_cancelled":
            status = "cancelled"
        elif task["phase"] in {"commit", "multipart"} and (exc.status is None or exc.status >= 500):
            status = "uncertain"
        elif exc.status is None and details.get("failure_stage") in {"request", "response", "read_range"}:
            status = "interrupted"
        else:
            status = "failed"
        phase = task["phase"]
        if exc.status in {400, 403, 404, 409, 413} and details.get("result_uncertain") is not True:
            if phase == "multipart":
                phase = "prepare"
            elif phase == "commit" and task.get("upload_id"):
                phase = "chunk"
        error = pan.redact({"message": str(exc), "status": exc.status, "code": exc.code, "details": details},
                           self.client.request_secrets)
        self.checkpoint(task, status=status, phase=phase, error=error)
        exc.details = {**details, "task_id": task["id"], "task_status": status, "saved_progress": True,
                       "resume_command": "resume " + task["id"]}
        return exc

    def _complete(self, task, result):
        result = {**result, "bytes": task.get("total_bytes", 0), "task_id": task["id"], "transfer_status": "completed"}
        result = pan.redact(result, self.client.request_secrets)
        saved_result = {key: value for key, value in result.items() if key in {
            "id", "version", "size", "md5", "sha256", "path", "output", "bytes", "task_id", "transfer_status",
            "integrity", "upload_verified_by", "verified_md5", "verified_sha256", "verification_bytes",
            "upload_workers", "download_workers", "verification_workers", "chunk_retries_used", "chunk_subdivisions",
            "upload_reconciled", "is_dir"}}
        task.pop("error", None)
        self.checkpoint(task, status="completed", phase="complete", result=saved_result,
                        confirmed_offset=task.get("total_bytes", 0))
        return result

    def _parent(self, client, destination, parents):
        path = str(PurePosixPath(destination).parent)
        while True:
            meta = self._meta(client, path)
            if meta:
                if not meta.get("is_dir") or meta.get("insertable") is False:
                    raise pan.PanError("上传目标父目录不可写。", details={"path": path})
                return
            if not parents or path == "/":
                raise pan.PanError("上传目标父目录不存在。", details={"path": path})
            path = str(PurePosixPath(path).parent)

    def _same_version(self, first, second):
        return bool(isinstance(first, dict) and isinstance(second, dict)
                    and first.get("id") and first.get("version") is not None
                    and first["id"] == second.get("id") and first["version"] == second.get("version"))

    def _resume_committed(self, client, task):
        current = self._meta(client, task["destination"])
        known = task.get("committed")
        if known:
            if not self._same_version(known, current):
                raise pan.PanError("已提交目标的版本发生变化；停止自动恢复，保护后续文件。")
            candidate = current
        else:
            candidate = client._reconcile_upload(task["destination"], task["fingerprint"]["bytes"],
                                                 task["fingerprint"]["md5"], task.get("previous"))
            if candidate is None:
                raise pan.PanError("上次提交结果尚不能确认；已保留记录，不重复提交或覆盖。",
                                   details={"result_uncertain": True})
        self.checkpoint(task, phase="verify", committed=file_meta(candidate))
        return client._verify_upload(candidate, task["destination"], task["fingerprint"]["bytes"], task["fingerprint"]["md5"])

    def _bootstrap(self, client, task):
        # Only a NEW session receives an empty body. Never query an existing ID this way.
        for attempt in range(3):
            try:
                state, _ = client._upload_chunk(None, 0, b"", 0)
                self.checkpoint(task, upload_id=state["id"], confirmed_offset=0, uploaded_ranges=[], eof_confirmed=False, phase="chunk")
                return
            except pan.PanError as exc:
                if attempt == 2 or not transient_read(exc):
                    raise
                time.sleep(min(2 ** attempt, 5))

    def _parallel_chunks(self, client, task, source, *, workers, chunk_size, chunk_retries, parents, overwrite):
        size = task["total_bytes"]
        prefix = task.get("confirmed_offset", 0)
        ranges = task.get("uploaded_ranges", [[0, prefix]] if prefix else [])
        self.checkpoint(task, uploaded_ranges=ranges, confirmed_offset=prefix,
                        eof_confirmed=bool(task.get("eof_confirmed")) if prefix == size else False)
        acknowledgements = SimpleQueue()
        next_checkpoint = 0.0

        def drain():
            nonlocal next_checkpoint
            received, expiry = [], None
            while True:
                try:
                    start, end, expires = acknowledgements.get_nowait()
                except Empty:
                    break
                if not 0 <= start < end <= size:
                    raise pan.PanError("分块确认范围超出源文件，未提交文件。")
                received.append([start, end])
                if isinstance(expires, dict) and type(expires.get("millis")) is int:
                    expiry = expires["millis"] / 1000
            if received:
                merged = merge_ranges(task["uploaded_ranges"] + received)
                update = {"uploaded_ranges": merged,
                          "confirmed_offset": merged[0][1] if merged[0][0] == 0 else 0}
                if expiry is not None:
                    update["expires_at"] = expiry
                self.checkpoint(task, **update)
            next_checkpoint = time.monotonic() + 0.1

        def tick():
            self.check_cancel(task)
            if time.monotonic() >= next_checkpoint:
                drain()

        def gaps():
            position = 0
            for start, end in ranges:
                for left, count in byte_ranges(position, start, chunk_size):
                    yield left, count, ChunkRequestBudget(left, count)
                position = end
            for left, count in byte_ranges(position, size, chunk_size):
                yield left, count, ChunkRequestBudget(left, count)

        def send(job, check_stop):
            start, count, budget = job
            check_stop()
            with source.open("rb") as stream:
                stream.seek(start)
                block = stream.read(count)
            if len(block) != count:
                raise pan.PanError("上传源文件在读取时发生变化；未提交文件。", code="transfer_source_changed")
            worker = ChunkWorkerPan(self.client, self, task, acknowledgements, check_stop, budget)
            return worker._upload_chunk(task["upload_id"], start, block, chunk_retries)

        def expand(job, result):
            state, _ = result
            if isinstance(state, pan.ChunkSplit):
                start, count, budget = job
                if state.offset != start or state.size != count or count <= 1:
                    raise pan.PanError("细分范围与原始任务不一致；未提交文件。")
                for left, length in byte_ranges(start, start + count, max(1, (count + 15) // 16)):
                    yield left, length, budget

        retries_used = subdivisions = 0
        try:
            with closing(parallel_jobs(gaps(), workers, send, ordered=False, tick=tick, expand=expand)) as jobs:
                for _, (state, retried) in jobs:
                    retries_used += retried
                    subdivisions += 1 if isinstance(state, pan.ChunkSplit) else state.get("_chunk_subdivisions", 0)
        finally:
            # The iterator has stopped/drained every worker before this journal update.
            drain()
        if task["confirmed_offset"] != size:
            raise pan.PanError("上传仍有未确认的数据范围；未提交文件。")
        after = source.stat()
        expected = task["fingerprint"]
        if (after.st_size, after.st_mtime_ns) != (expected["bytes"], expected["mtime_ns"]):
            raise pan.PanError("上传期间源文件发生变化；未提交文件。", code="transfer_source_changed")
        if size and not task.get("eof_confirmed"):
            with source.open("rb") as stream:
                stream.seek(size - 1)
                last = stream.read(1)
            # The last completed request may have written an earlier range. Establish EOF
            # using the identical final byte after all concurrent writes have finished.
            state, retried = client._upload_chunk(task["upload_id"], size - 1, last, chunk_retries)
            retries_used += retried
            subdivisions += state.get("_chunk_subdivisions", 0)
        try:
            committed = client.api("POST", "/fileops/commit_chunked_upload", {
                "root_id": client.root_id, "path": task["destination"], "upload_id": task["upload_id"],
                "modified_at_millis": expected["mtime_ns"] // 1_000_000,
                "parents": parents, "overwrite": True if overwrite else None,
            })
        except pan.PanError as exc:
            uncertain = exc.status is None or exc.status >= 500
            exc.details = {**(exc.details or {}), "phase": "commit", "result_uncertain": uncertain,
                           "upload_id": task["upload_id"], "confirmed_offset": size}
            committed = client._reconcile_upload(task["destination"], size, expected["md5"], task.get("previous")) if uncertain else None
            if committed is None:
                raise
            self.checkpoint(task, phase="verify", committed=file_meta(committed))
        result = client._verify_upload(committed, task["destination"], size, expected["md5"])
        return {**result, "upload_workers": workers, "chunk_retries_used": retries_used,
                "chunk_subdivisions": subdivisions}

    def _chunked_upload(self, client, task, source, *, workers, chunk_size, chunk_retries, parents, overwrite):
        prefix = task.get("confirmed_offset", 0)
        later_ranges = any(end > prefix for _, end in task.get("uploaded_ranges", []))
        if workers > 1 or later_ranges or (task.get("upload_id") and prefix == task["total_bytes"] and not task.get("eof_confirmed")):
            try:
                return self._parallel_chunks(client, task, source, workers=workers, chunk_size=chunk_size,
                                             chunk_retries=chunk_retries, parents=parents, overwrite=overwrite)
            except pan.PanError as exc:
                if exc.code != "parallel_offset_unsupported":
                    raise
                workers, prefix = 1, task["confirmed_offset"]
                self.checkpoint(task, workers=1, uploaded_ranges=[[0, prefix]] if prefix else [])
        result = client.upload(source, task["destination"], overwrite=overwrite, parents=parents, mode="chunked",
                               chunk_size=chunk_size, chunk_retries=chunk_retries,
                               upload_id=task["upload_id"], offset=prefix)
        return {**result, "upload_workers": 1}

    def upload(self, source, destination, *, overwrite=False, parents=True, mode="auto", chunk_size=None,
               chunk_retries=pan.CHUNK_RETRIES, workers=None):
        source = Path(source).expanduser().absolute()
        to_directory = destination.endswith("/")
        destination = canonical_remote(destination)
        upload_options(mode, chunk_size, chunk_retries)
        worker_options(workers)
        if source.is_dir():
            if to_directory or destination == "/":
                destination = canonical_remote(destination + "/" + source.name)
            return self.upload_directory(source, destination, overwrite=overwrite, parents=parents,
                                         mode=mode, chunk_size=chunk_size, chunk_retries=chunk_retries, workers=workers)
        if not source.is_file() or source.is_symlink():
            raise pan.PanError("上传源必须是普通文件或目录；不跟随符号链接。")
        meta = self._meta(self.client, destination)
        if to_directory or destination == "/" or (meta and meta.get("is_dir")):
            destination = canonical_remote(destination + "/" + source.name)
        initial_fingerprint = fingerprint(source)
        task = self._task("upload", str(source), destination, generation=initial_fingerprint["sha256"])
        lock_key = self.account + "\0" + task["root_id"] + "\0upload\0" + destination
        with self.store.lock(lock_key):
            self.store.clear_cancel(task["id"])
            try:
                current_fingerprint = initial_fingerprint
                previous_fingerprint = task.get("fingerprint")
                if previous_fingerprint and not same_content(previous_fingerprint, current_fingerprint) and task["status"] != "completed":
                    raise pan.PanError("源文件已变化；不能把新内容接到原上传会话。", code="transfer_source_changed")
                client = ManagedPan(self.client, self, task)
                selected_workers = worker_options(workers if workers is not None else task.get("workers"),
                                                  current_fingerprint["bytes"], direction="upload")
                client.verification_workers = min(selected_workers, READ_WORKERS)
                if chunk_size is None:
                    chunk_size = task.get("chunk_size") or (PARALLEL_UPLOAD_CHUNK_BYTES if selected_workers >= 16 else pan.CHUNK_SIZE)
                current = self._meta(client, destination)
                if task["status"] == "completed":
                    if same_content(previous_fingerprint, current_fingerprint) and self._same_version(task.get("result"), current):
                        return {**task["result"], "already_completed": True}
                    task = {key: value for key, value in task.items() if key not in
                            {"upload_id", "uploaded_ranges", "committed", "previous", "result", "fingerprint", "expires_at"}}
                    task.update(status="pending", phase="prepare", confirmed_offset=0)
                    client.task = task
                if task["phase"] in {"commit", "multipart", "verify"}:
                    self.checkpoint(task, status="running")
                    return self._complete(task, self._resume_committed(client, task))
                if current is not None and not overwrite:
                    raise pan.PanError("网盘目标已存在；需要覆盖时明确使用 --overwrite。")
                if current and current.get("is_dir"):
                    raise pan.PanError("上传文件的目标不能是目录。")
                self._parent(client, destination, parents)
                if task.get("upload_id") and not self._same_version(task.get("previous"), current):
                    if task.get("previous") is not None or current is not None:
                        raise pan.PanError("续传期间目标版本发生变化；已停止，保护现有文件。")
                selected = mode if mode != "auto" else (task.get("mode") if task["phase"] == "chunk" else None)
                if selected is None:
                    selected = "chunked" if current_fingerprint["bytes"] > pan.MULTIPART_LIMIT else "multipart"
                if task.get("upload_id"):
                    selected = "chunked"
                self.checkpoint(task, status="running", fingerprint=current_fingerprint, total_bytes=current_fingerprint["bytes"],
                                overwrite=overwrite, parents=parents, mode=selected, chunk_size=chunk_size,
                                chunk_retries=chunk_retries, workers=selected_workers, previous=file_meta(current))
                if task.get("expires_at", float("inf")) <= time.time() and task["phase"] == "chunk":
                    task.pop("upload_id", None)
                    self.checkpoint(task, confirmed_offset=0, uploaded_ranges=[], phase="prepare")
                if selected == "chunked" and not task.get("upload_id"):
                    self._bootstrap(client, task)
                current_stat = source.stat()
                if (current_stat.st_size, current_stat.st_mtime_ns) != (current_fingerprint["bytes"], current_fingerprint["mtime_ns"]):
                    raise pan.PanError("启动传输期间源文件发生变化；已停止发送文件内容。", code="transfer_source_changed")
                try:
                    if selected == "chunked":
                        result = self._chunked_upload(client, task, source, workers=selected_workers, chunk_size=chunk_size,
                                                     chunk_retries=chunk_retries, parents=parents, overwrite=overwrite)
                    else:
                        result = client.upload(source, destination, overwrite=overwrite, parents=parents, mode=selected,
                                               chunk_size=chunk_size, chunk_retries=chunk_retries,
                                               upload_id=task.get("upload_id"), offset=task.get("confirmed_offset", 0))
                except pan.PanError as exc:
                    if selected != "multipart" or mode != "auto" or exc.status != 413:
                        raise
                    after_refusal = self._meta(client, destination)
                    if (current is not None or after_refusal is not None) and not self._same_version(current, after_refusal):
                        raise pan.PanError("multipart 被拒绝后目标发生变化；停止切换策略，保护目标文件。")
                    self.checkpoint(task, mode="chunked", phase="prepare", confirmed_offset=0, uploaded_ranges=[])
                    self._bootstrap(client, task)
                    result = self._chunked_upload(client, task, source, workers=selected_workers, chunk_size=chunk_size,
                                                 chunk_retries=chunk_retries, parents=parents, overwrite=overwrite)
                actual_md5 = result.get("verified_md5", result.get("md5"))
                if not isinstance(actual_md5, str) or actual_md5.lower() != current_fingerprint["md5"]:
                    raise pan.PanError("上传期间源内容发生变化；已保留已提交文件，停止自动重传。")
                result.setdefault("upload_workers", selected_workers if task.get("mode") == "chunked" else 1)
                return self._complete(task, result)
            except pan.PanError as exc:
                raise self._failure(task, exc)
            except OSError as exc:
                raise self._failure(task, pan.PanError("本地文件操作失败；已停止传输并保留记录。",
                                    details={"failure_stage": "local_io", "errno": exc.errno})) from None
            except KeyboardInterrupt:
                self.checkpoint(task, status="interrupted")
                raise

    def _read_range(self, client, task, route, params, count, consume):
        for attempt in range(READ_RETRIES + 1):
            self.check_cancel(task)
            try:
                with client._open("GET", route, params, timeout=client.transfer_timeout) as response:
                    length = response.headers.get("Content-Length")
                    if length is not None and (not length.isdecimal() or int(length) != count):
                        raise pan.PanError("下载响应长度与所请求范围不一致。", details={"failure_stage": "read_range"})
                    received = 0
                    while True:
                        self.check_cancel(task)
                        block = response.read(min(1024 * 1024, count - received + 1))
                        if not block:
                            break
                        received += len(block)
                        if received > count:
                            break
                        consume(block)
                    if received != count:
                        raise pan.PanError("下载数据不完整；已保存确认进度。", details={"failure_stage": "read_range"})
                return
            except (OSError, http.client.HTTPException) as exc:
                failure = pan.PanError("下载连接中断；已保存确认进度。",
                                       details={"failure_stage": "response", "network_error": type(exc).__name__})
            except pan.PanError as exc:
                failure = exc
            if attempt == READ_RETRIES or not transient_read(failure):
                raise failure
            consume(None)
            time.sleep(min(2 ** attempt, 5))

    def download(self, source, destination, *, overwrite=False, version=None, offset=0, nbytes=None, workers=None):
        source = canonical_remote(source)
        destination = Path(destination).expanduser().absolute()
        worker_options(workers)
        meta = self._meta(self.client, source)
        if meta is None:
            raise pan.PanError("下载源不存在。", status=404)
        if meta.get("is_dir"):
            if version is not None or offset or nbytes is not None:
                raise pan.PanError("目录下载不使用单文件 version/offset/bytes 参数。")
            return self.download_directory(source, destination, overwrite=overwrite, workers=workers)
        if destination.is_dir():
            destination /= PurePosixPath(source).name
        if type(offset) is not int or offset < 0 or (nbytes is not None and (type(nbytes) is not int or nbytes < 0)):
            raise pan.PanError("下载 offset/bytes 必须是非负整数。")
        if version is None:
            for pending in self.store.unfinished(self.account, self.client.root_id, "download", str(destination)):
                if (pending.get("path") == source and pending.get("range_offset") == offset
                    and pending.get("range_bytes") == nbytes and type(pending.get("version")) is int):
                    version = pending["version"]
                    break
        selected_version = version if version is not None else meta.get("version")
        if selected_version is None:
            raise pan.PanError("服务器没有提供可固定的文件版本；无法可靠续传。")
        if version is not None and version != meta.get("version"):
            file_id = meta.get("id")
            revisions = self.client.paged(lambda off, limit: self.client.api("GET", self.client.file_id_url(source, "/revisions"),
                             {"offset": off, "limit": limit}), all_pages=True)["entries"]
            revision = next((entry for entry in revisions if entry.get("version") == version), None)
            if revision is None:
                raise pan.PanError("指定文件版本不存在。")
            # Revision records describe content and omit the file identity/path.
            meta = {**revision, "id": file_id, "path": source, "is_dir": False}
        size = meta.get("size", {}).get("bytes")
        if type(size) is not int or size < 0 or offset > size:
            raise pan.PanError("服务器文件大小或下载范围不正确。")
        count = size - offset if nbytes is None else min(nbytes, size - offset)
        task_source = json.dumps([source, selected_version, offset, nbytes], ensure_ascii=False)
        task = self._task("download", task_source, str(destination))
        selected_workers = worker_options(workers if workers is not None else task.get("workers"), count)
        key = self.account + "\0download\0" + os.path.normcase(str(destination))
        with self.store.lock(key):
            self.store.clear_cancel(task["id"])
            try:
                if destination.exists() and task["phase"] in {"publish", "complete"} and task.get("result"):
                    actual = fingerprint(destination)
                    if actual["sha256"] == task["result"]["sha256"] and actual["bytes"] == count:
                        result = self._complete(task, task["result"])
                        return {**result, "already_completed": True}
                if destination.exists() and not overwrite:
                    raise pan.PanError("本地目标已存在；需要覆盖时明确使用 --overwrite。")
                if task["status"] == "completed":
                    task.update(status="pending", phase="prepare", confirmed_offset=0)
                    task.pop("prefix_sha256", None)
                destination.parent.mkdir(parents=True, exist_ok=True)
                part = destination.parent / ("." + destination.name + ".buct-pan-" + task["id"] + ".part")
                if part.is_symlink():
                    raise pan.PanError("下载临时文件不能是符号链接。")
                if task.get("meta") and not self._same_version(task["meta"], meta):
                    raise pan.PanError("下载任务的源文件版本发生变化；不能拼接其他版本。")
                confirmed = task.get("confirmed_offset", 0)
                if type(confirmed) is not int or confirmed < 0 or confirmed > count:
                    raise pan.PanError("本地下载进度记录不正确。")
                if confirmed and (not part.is_file() or part.stat().st_size < confirmed):
                    raise pan.PanError("已确认的下载临时数据丢失；已停止自动续传。")
                md5, sha256 = hashlib.md5(), hashlib.sha256()
                with part.open("r+b" if part.exists() else "w+b") as stream:
                    stream.truncate(confirmed)
                    remaining = confirmed
                    while remaining:
                        block = stream.read(min(1024 * 1024, remaining))
                        md5.update(block)
                        sha256.update(block)
                        remaining -= len(block)
                    if confirmed and sha256.hexdigest() != task.get("prefix_sha256"):
                        raise pan.PanError("下载临时数据的校验值已变化；不能继续拼接。")
                    self.checkpoint(task, status="running", phase="download", meta=file_meta(meta), total_bytes=count,
                                    path=source, version=selected_version, range_offset=offset, range_bytes=nbytes,
                                    overwrite=overwrite, part=str(part), workers=selected_workers)
                    client = ManagedPan(self.client, self, task)
                    suffix = "/files/" + pan.identifier(meta["id"]) if meta.get("id") else "/files/p/" + parse.quote(source, safe="")
                    route = client.root_url(suffix)
                    if selected_workers > 1:
                        def fetch(job, check_stop):
                            start, length = job
                            temporary = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024)
                            def consume_range(block):
                                check_stop()
                                if block is None:
                                    temporary.seek(0)
                                    temporary.truncate(0)
                                else:
                                    temporary.write(block)
                            try:
                                self._read_range(client, task, route,
                                                 {"offset": offset + start, "bytes": length, "version": selected_version},
                                                 length, consume_range)
                                temporary.seek(0)
                                return temporary
                            except BaseException:
                                temporary.close()
                                raise
                        try:
                            with closing(parallel_jobs(byte_ranges(confirmed, count, RANGE_BYTES), selected_workers, fetch,
                                                       tick=lambda: self.check_cancel(task))) as jobs:
                                for (start, length), temporary in jobs:
                                    self.check_cancel(task)
                                    if start != confirmed:
                                        raise pan.PanError("下载范围没有按连续顺序保存，已停止发布。")
                                    with temporary:
                                        for block in iter(lambda: temporary.read(1024 * 1024), b""):
                                            self.check_cancel(task)
                                            stream.write(block)
                                            md5.update(block)
                                            sha256.update(block)
                                    confirmed += length
                                    stream.flush()
                                    os.fsync(stream.fileno())
                                    self.checkpoint(task, confirmed_offset=confirmed, prefix_sha256=sha256.hexdigest())
                        except pan.PanError as exc:
                            stream.seek(confirmed)
                            stream.truncate(confirmed)
                            if not transient_read(exc):
                                raise
                            # Every worker has finished before switching to sequential reads.
                            selected_workers = 1
                            self.checkpoint(task, workers=1)
                    while confirmed < count:
                        length = min(RANGE_BYTES, count - confirmed)
                        next_md5, next_sha256 = md5.copy(), sha256.copy()
                        def consume(block):
                            nonlocal next_md5, next_sha256
                            if block is None:
                                stream.seek(confirmed)
                                stream.truncate(confirmed)
                                next_md5, next_sha256 = md5.copy(), sha256.copy()
                            else:
                                stream.write(block)
                                next_md5.update(block)
                                next_sha256.update(block)
                        try:
                            self._read_range(client, task, route,
                                             {"offset": offset + confirmed, "bytes": length, "version": selected_version}, length, consume)
                        except BaseException:
                            consume(None)
                            raise
                        md5, sha256 = next_md5, next_sha256
                        confirmed += length
                        stream.flush()
                        os.fsync(stream.fileno())
                        self.checkpoint(task, confirmed_offset=confirmed, prefix_sha256=sha256.hexdigest())
                full_file = offset == 0 and count == size
                if full_file and valid_md5(meta.get("md5")) and md5.hexdigest() != meta["md5"].lower():
                    raise pan.PanError("下载 MD5 与服务器摘要不一致；已保留临时数据和原有目标。")
                result = {"output": str(destination), "bytes": count, "md5": md5.hexdigest(), "sha256": sha256.hexdigest(),
                          "version": selected_version, "download_workers": selected_workers,
                          "integrity": "md5" if full_file and valid_md5(meta.get("md5")) else "size_and_version"}
                self.checkpoint(task, phase="publish", result=result)
                self.check_cancel(task)
                pan.publish_file(part, destination, overwrite=overwrite)
                return self._complete(task, result)
            except pan.PanError as exc:
                raise self._failure(task, exc)
            except OSError as exc:
                raise self._failure(task, pan.PanError("无法保存本地下载文件；已保留临时数据和原有目标。",
                                    details={"failure_stage": "local_io", "errno": exc.errno})) from None
            except KeyboardInterrupt:
                self.checkpoint(task, status="interrupted")
                raise

    def _mkdir(self, client, path):
        existing = self._meta(client, path)
        if existing:
            if not existing.get("is_dir"):
                raise pan.PanError("目录目标已经被同名文件占用。", details={"path": path})
            return
        parent = str(PurePosixPath(path).parent)
        if path != "/":
            self._mkdir(client, parent)
        try:
            client.mkdir(path)
        except pan.PanError:
            current = self._meta(client, path)
            if not current or not current.get("is_dir"):
                raise

    def _batch(self, task, items, execute):
        errors, results = [], []
        self.checkpoint(task, status="running", phase="queue", children=[])
        previous_parent, self.parent_task = self.parent_task, task["id"]
        try:
            for item in items:
                try:
                    self.check_cancel(task)
                    result = execute(item)
                    results.append(result)
                    if result.get("task_id"):
                        task["children"].append(result["task_id"])
                    self.checkpoint(task, confirmed_offset=task.get("confirmed_offset", 0) + result.get("bytes", 0))
                except pan.PanError as exc:
                    if (exc.details or {}).get("task_id"):
                        task["children"].append(exc.details["task_id"])
                    errors.append(pan.redact({"item": str(item), "message": str(exc), "status": exc.status,
                                             "code": exc.code, "details": exc.details}, self.client.request_secrets))
                    if isinstance(exc, pan.AuthRequired) or exc.code == "transfer_cancelled" or transient_read(exc):
                        break
        except KeyboardInterrupt:
            self.checkpoint(task, status="interrupted")
            raise
        finally:
            self.parent_task = previous_parent
        result = {"task_id": task["id"], "entries": results, "errors": errors,
                  "completed": len(results), "total": len(items), "success": not errors and len(results) == len(items)}
        status = "completed" if result["success"] else "cancelled" if self.store.cancelled(task["id"]) else "interrupted"
        result["transfer_status"] = status
        self.checkpoint(task, status=status, phase="complete" if result["success"] else "queue",
                        result=result)
        if not result["success"]:
            raise pan.PanError("部分传输未完成；已保存全部任务进度，直接恢复这个任务即可。",
                               details={**result, "resume_command": "resume " + task["id"]})
        return result

    def upload_directory(self, source, destination, *, overwrite=False, parents=True, mode="auto",
                         chunk_size=None, chunk_retries=pan.CHUNK_RETRIES, workers=None):
        upload_options(mode, chunk_size, chunk_retries)
        worker_options(workers)
        source = Path(source).expanduser().absolute()
        destination = canonical_remote(destination)
        if source.is_symlink() or not source.is_dir():
            raise pan.PanError("目录上传源必须是普通目录；不跟随符号链接。")
        directories, files = [source], []
        for parent, names, filenames in os.walk(source, followlinks=False, onerror=walk_error):
            for name in sorted(names):
                path = Path(parent) / name
                if path.is_symlink():
                    raise pan.PanError("目录上传不跟随符号链接。", details={"path": str(path)})
                directories.append(path)
            for name in sorted(filenames):
                path = Path(parent) / name
                if path.is_symlink() or not path.is_file():
                    raise pan.PanError("目录中存在非普通文件。", details={"path": str(path)})
                files.append(path)
        fingerprints = {str(path): fingerprint(path) for path in files}
        manifest = {"directories": sorted(path.relative_to(source).as_posix() for path in directories),
                    "files": sorted((path.relative_to(source).as_posix(), fingerprints[str(path)]["sha256"],
                                     fingerprints[str(path)]["bytes"]) for path in files)}
        generation = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        pairs = [(path, canonical_remote(destination + "/" + path.relative_to(source).as_posix())) for path in files]
        for path in directories:
            relative = path.relative_to(source).as_posix()
            target = destination if relative == "." else canonical_remote(destination + "/" + relative)
            existing = self._meta(self.client, target)
            if existing and (not existing.get("is_dir") or existing.get("insertable") is False):
                raise pan.PanError("目录上传发现目录冲突或目录不可写。", details={"path": target})
        for path, target in pairs:
            existing = self._meta(self.client, target)
            record = self.store.load(self._task("upload", str(path), target, generation=fingerprints[str(path)]["sha256"])["id"])
            owned = bool(record and same_content(fingerprints[str(path)], record.get("fingerprint"))
                         and ((record.get("status") == "completed" and self._same_version(record.get("result"), existing))
                              or record.get("phase") in {"commit", "multipart", "verify"}))
            if existing and (existing.get("is_dir") or (not overwrite and not owned)):
                raise pan.PanError("目录上传发现同名冲突；处理冲突或明确覆盖后再上传。", details={"path": target})
        self._parent(self.client, destination, parents)
        task = self._task("upload-directory", str(source), destination, generation=generation)
        with self.store.lock(self.account + "\0" + self.client.root_id + "\0upload-directory\0" + destination):
            self.store.clear_cancel(task["id"])
            self.checkpoint(task, overwrite=overwrite, parents=parents, mode=mode, chunk_size=chunk_size,
                            chunk_retries=chunk_retries, manifest=manifest, workers=workers,
                            total_bytes=sum(path.stat().st_size for path in files), confirmed_offset=0)
            client = ManagedPan(self.client, self, task)
            try:
                for path in sorted(directories, key=lambda value: len(value.parts)):
                    self.check_cancel(task)
                    relative = path.relative_to(source).as_posix()
                    self._mkdir(client, destination if relative == "." else canonical_remote(destination + "/" + relative))
            except pan.PanError as exc:
                raise self._failure(task, exc)
            except KeyboardInterrupt:
                self.checkpoint(task, status="interrupted")
                raise
            return self._batch(task, pairs, lambda pair: self.upload(pair[0], pair[1], overwrite=overwrite, parents=parents,
                               mode=mode, chunk_size=chunk_size, chunk_retries=chunk_retries, workers=workers))

    def _remote_tree(self, source):
        pending, visited, folders, files = [source], set(), [], []
        while pending:
            folder = pending.pop(0)
            if folder in visited:
                raise pan.PanError("目录列表包含重复目录；已停止遍历。")
            visited.add(folder)
            folders.append(folder)
            entries = self.client.paged(lambda off, limit: self.client.ls(folder, off, limit), all_pages=True)["entries"]
            for entry in entries:
                path = canonical_remote(entry.get("path", ""))
                if path == source or not path.startswith(source.rstrip("/") + "/") or str(PurePosixPath(path).parent) != folder:
                    raise pan.PanError("服务器返回的子项不在指定目录内；已停止下载。")
                if entry.get("is_dir"):
                    pending.append(path)
                else:
                    files.append(path)
        return folders, files

    def _local_child(self, base, relative):
        parts = PurePosixPath(relative).parts
        for part in parts:
            if part in {"", ".", ".."} or "/" in part or "\\" in part or "\x00" in part:
                raise pan.PanError("远端文件名不能安全保存到本地。")
            if os.name == "nt" and (re.search(r'[<>:"|?*]', part) or part.endswith((" ", "."))
                or part.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *("COM" + str(i) for i in range(1, 10)),
                                                 *("LPT" + str(i) for i in range(1, 10))}):
                raise pan.PanError("远端文件名不能在 Windows 上原样保存。", details={"name": part})
        target = base.joinpath(*parts)
        if not target.resolve().is_relative_to(base.resolve()):
            raise pan.PanError("下载目标越出了指定目录。")
        return target

    def download_directory(self, source, destination, *, overwrite=False, manifest=None, workers=None):
        source = canonical_remote(source)
        destination = Path(destination).expanduser().absolute()
        worker_options(workers)
        if manifest is None:
            for pending in self.store.unfinished(self.account, self.client.root_id, "download-directory", str(destination)):
                if pending.get("source") == source and isinstance(pending.get("manifest"), dict):
                    manifest = pending["manifest"]
                    break
        if manifest is None:
            folders, files = self._remote_tree(source)
            plan = []
            for path in files:
                meta = self._meta(self.client, path)
                if not meta or meta.get("is_dir") or type(meta.get("version")) is not int or not meta.get("size"):
                    raise pan.PanError("目录中的文件缺少可固定的版本或大小。", details={"path": path})
                plan.append({"path": path, "version": meta["version"], "bytes": meta["size"]["bytes"]})
            manifest = {"folders": folders, "files": plan}
        else:
            folders, plan = manifest["folders"], manifest["files"]
            if any(path != source and not path.startswith(source.rstrip("/") + "/") for path in folders):
                raise pan.PanError("目录任务的路径记录不正确。")
        if destination.exists() and not destination.is_dir():
            raise pan.PanError("目录下载的本地目标必须是目录。")
        for folder in folders:
            target = destination if folder == source else self._local_child(destination, folder[len(source.rstrip("/")) + 1:])
            if target.exists() and not target.is_dir():
                raise pan.PanError("目录下载发现本地目录被同名文件占用。", details={"path": str(target)})
        pairs, seen = [], set()
        for item in plan:
            path = canonical_remote(item["path"])
            if not path.startswith(source.rstrip("/") + "/"):
                raise pan.PanError("目录任务的文件路径越出指定目录。")
            target = self._local_child(destination, path[len(source.rstrip("/")) + 1:])
            key = os.path.normcase(str(target))
            if key in seen:
                raise pan.PanError("多个远端文件映射到同一个本地目标；停止下载。")
            seen.add(key)
            if target.exists() and not overwrite:
                record = self._task("download", json.dumps([path, item["version"], 0, None], ensure_ascii=False), str(target))
                if record["status"] != "completed" or fingerprint(target)["sha256"] != record["result"]["sha256"]:
                    raise pan.PanError("目录下载发现本地同名文件；处理冲突或明确覆盖后再下载。", details={"path": str(target)})
            pairs.append((path, target, item["version"]))
        generation = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        task = self._task("download-directory", source, str(destination), generation=generation)
        with self.store.lock(self.account + "\0download-directory\0" + os.path.normcase(str(destination))):
            self.store.clear_cancel(task["id"])
            self.checkpoint(task, overwrite=overwrite, confirmed_offset=0,
                            total_bytes=sum(item["bytes"] for item in plan), manifest=manifest, workers=workers)
            try:
                destination.mkdir(parents=True, exist_ok=True)
                for folder in folders:
                    self.check_cancel(task)
                    if folder != source:
                        self._local_child(destination, folder[len(source.rstrip("/")) + 1:]).mkdir(parents=True, exist_ok=True)
            except pan.PanError as exc:
                raise self._failure(task, exc)
            except OSError as exc:
                raise self._failure(task, pan.PanError("无法创建本地下载目录；已保留任务记录。",
                                    details={"failure_stage": "local_io", "errno": exc.errno})) from None
            except KeyboardInterrupt:
                self.checkpoint(task, status="interrupted")
                raise
            return self._batch(task, pairs, lambda pair: self.download(pair[0], pair[1], version=pair[2], overwrite=overwrite, workers=workers))

    def resume(self, task_id, *, workers=None):
        worker_options(workers)
        task = self.store.load(task_id)
        if task is None or task.get("account") != self.account:
            raise pan.PanError("当前账号没有这个传输任务。")
        client = pan.Pan(self.client.session, task["root_id"], refresh=self.client.refresh, opener=self.client.opener,
                         timeout=self.client.timeout, transfer_timeout=self.client.transfer_timeout)
        client.request_secrets = self.client.request_secrets
        manager = TransferManager(client, store=self.store, progress=self.progress)
        if workers is None:
            workers = task.get("workers")
        if task["direction"] == "upload":
            source = Path(task["source"])
            if source.is_symlink() or not source.is_file():
                raise pan.PanError("原上传源文件不再是普通文件。", code="transfer_source_changed")
            if task.get("fingerprint") and not same_content(task["fingerprint"], fingerprint(source)):
                raise pan.PanError("源文件已变化；不能恢复原文件的上传任务。", code="transfer_source_changed",
                                   details={"task_id": task_id})
            return manager.upload(task["source"], task["destination"], overwrite=task.get("overwrite", False),
                                  parents=task.get("parents", True), mode=task.get("mode", "auto"),
                                  chunk_size=task.get("chunk_size", pan.CHUNK_SIZE), chunk_retries=task.get("chunk_retries", pan.CHUNK_RETRIES), workers=workers)
        if task["direction"] == "download":
            path, version, offset, count = json.loads(task["source"])
            return manager.download(path, task["destination"], version=version, offset=offset, nbytes=count,
                                    overwrite=task.get("overwrite", False), workers=workers)
        if task["direction"] == "upload-directory":
            original = task.get("manifest")
            if original:
                source = Path(task["source"])
                files, directories = [], ["."]
                for parent, names, filenames in os.walk(source, followlinks=False, onerror=walk_error):
                    if any((Path(parent) / name).is_symlink() for name in names + filenames):
                        raise pan.PanError("原上传目录出现符号链接；已停止恢复。", code="transfer_source_changed")
                    directories.extend((Path(parent) / name).relative_to(source).as_posix() for name in names)
                    for name in filenames:
                        path = Path(parent) / name
                        digest = fingerprint(path)
                        files.append((path.relative_to(source).as_posix(), digest["sha256"], digest["bytes"]))
                current = {"directories": sorted(directories), "files": [list(item) for item in sorted(files)]}
                if current != original:
                    raise pan.PanError("目录内容已变化；不能把新内容当作原任务恢复。", code="transfer_source_changed")
            return manager.upload_directory(task["source"], task["destination"], overwrite=task.get("overwrite", False),
                        parents=task.get("parents", True), mode=task.get("mode", "auto"),
                        chunk_size=task.get("chunk_size", pan.CHUNK_SIZE), chunk_retries=task.get("chunk_retries", pan.CHUNK_RETRIES), workers=workers)
        if task["direction"] == "download-directory":
            return manager.download_directory(task["source"], task["destination"], overwrite=task.get("overwrite", False),
                                              manifest=task.get("manifest"), workers=workers)
        raise pan.PanError("这个任务类型不能恢复。")
