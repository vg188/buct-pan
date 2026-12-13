"""Behavioral tests of the managed facade; all requests go to an in-memory server."""
import _bootstrap
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import error, parse

import pan
import transfers

SESSION = pan.Session("fixture-private-token", "fixture-root", "fixture-user")


class Response:
    def __init__(self, value=None, *, raw=None, fail_after=None):
        self.buffer = io.BytesIO(json.dumps(value).encode() if raw is None else raw)
        self.headers = {} if raw is None else {"Content-Length": str(len(raw))}
        self.fail_after = fail_after

    def read(self, size=-1):
        if self.fail_after is not None and self.buffer.tell() >= self.fail_after:
            raise ConnectionResetError("fixture-private-token")
        return self.buffer.read(min(size, self.fail_after) if self.fail_after is not None and size > 0 else size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.buffer.close()

    def close(self):
        self.buffer.close()


class Server:
    def __init__(self):
        self.requests, self.sessions = [], {}
        self.entries = {"/": {"id": "root", "version": 1, "is_dir": True, "path": "/", "insertable": True}}
        self.content, self.history = {}, {}
        self.version = 1
        self.chunk_failures = {}
        self.read_failures = {}
        self.max_chunk = None
        self.reject_sequence = None
        self.multipart_413 = False
        self.commit_loss = None
        self.corrupt_read = False
        self.bootstrap_losses = 0
        self.multipart_refusals = {}
        self.commit_refusal = None

    def put(self, path, payload, *, locator=False):
        self.version += 1
        metadata = {"id": "file-" + pan.hashlib.sha256(path.encode()).hexdigest()[:12], "path": path, "is_dir": False, "version": self.version,
                    "size": {"bytes": len(payload)}, "md5": "/2026/12/13/fixture-storage" if locator else pan.hashlib.md5(payload).hexdigest()}
        self.entries[path], self.content[path] = metadata, payload
        self.history[(path, self.version)] = (metadata, payload)
        return metadata

    def http_error(self, req, code):
        return error.HTTPError(req.full_url, code, "fixture", {}, io.BytesIO(json.dumps({"message": "fixture"}).encode()))

    def open(self, req, **kwargs):
        location = parse.urlsplit(req.full_url)
        query = {key: values[0] for key, values in parse.parse_qs(location.query, keep_blank_values=True).items()}
        route = location.path
        self.requests.append((req.method, route, query, req.data, kwargs.get("timeout")))
        if route == "/v1/fileops/get_meta":
            if query["path"] not in self.entries:
                raise self.http_error(req, 404)
            return Response(self.entries[query["path"]])
        if route == "/v1/fileops/list_folder_by_page":
            items = [entry for path, entry in self.entries.items() if path != query["path"] and str(Path(path).as_posix()).rsplit("/", 1)[0] == query["path"].rstrip("/")]
            return Response({"total": len(items), "entries": items, "offset": int(query["offset"])})
        if route == "/v1/fileops/create_folder":
            path = query["path"]
            self.entries[path] = {"id": "dir-" + path, "is_dir": True, "path": path, "version": 1, "insertable": True}
            return Response(self.entries[path])
        if route == "/v1/chunked_upload":
            upload_id = query.get("upload_id")
            if not upload_id:
                upload_id = "session-" + str(len(self.sessions))
                self.sessions[upload_id] = bytearray()
                if self.bootstrap_losses:
                    self.bootstrap_losses -= 1
                    raise error.URLError(ConnectionResetError("fixture-private-token"))
            offset, data = int(query.get("offset", 0)), req.data
            if self.max_chunk is not None and len(data) > self.max_chunk:
                raise self.http_error(req, 413)
            if self.reject_sequence and self.reject_sequence in data:
                raise error.URLError(ConnectionResetError("fixture-private-token"))
            failures = self.chunk_failures.get(offset, [])
            failure = failures.pop(0) if failures and data else None
            accepted = data[:1] if failure in {"partial", "stop"} else data
            content = self.sessions[upload_id]
            if len(content) < offset + len(accepted):
                content.extend(b"\0" * (offset + len(accepted) - len(content)))
            content[offset:offset + len(accepted)] = accepted
            if failure:
                if failure == "stop":
                    raise KeyboardInterrupt
                if failure == "timeout":
                    raise error.URLError(TimeoutError("fixture temporary timeout"))
                raise error.URLError(ConnectionResetError("fixture-private-token"))
            return Response({"id": upload_id, "offset": offset + len(data)})
        if route == "/v1/fileops/commit_chunked_upload":
            if self.commit_refusal:
                raise self.http_error(req, self.commit_refusal)
            if self.commit_loss == "before":
                raise error.URLError("fixture response lost")
            path = query["path"]
            if path in self.entries and query.get("overwrite") != "true":
                raise self.http_error(req, 409)
            result = self.put(path, bytes(self.sessions[query["upload_id"]]))
            if self.commit_loss == "after":
                raise KeyboardInterrupt
            return Response(result)
        if req.method == "POST" and "/files/p" in route and isinstance(req.data, pan.MultipartBody):
            wire = b"".join(req.data)
            if self.multipart_413:
                raise self.http_error(req, 413)
            parent = parse.unquote(route.split("/files/p/", 1)[1])
            import email.parser
            message = email.parser.BytesParser().parsebytes(("Content-Type: " + req.data.content_type + "\r\n\r\n").encode() + wire)
            part = next(message.walk().__iter__())
            part = next(item for item in message.walk() if item.get_content_disposition() == "form-data")
            filename = part.get_filename()
            payload = part.get_payload(decode=True)
            path = parent.rstrip("/") + "/" + filename
            if self.multipart_refusals.get(path):
                raise self.http_error(req, self.multipart_refusals[path])
            return Response(self.put(path, payload))
        if (req.method == "GET" and "/files/" in route
            and not route.endswith(("/meta", "/revisions"))):
            if "/files/p" in route:
                path = parse.unquote(route.split("/files/p", 1)[1]).replace("//", "/")
            else:
                meta_id = parse.unquote(route.rsplit("/", 1)[-1])
                path = next(path for (path, _), (meta, _) in self.history.items() if meta.get("id") == meta_id)
            version = int(query["version"])
            _, payload = self.history[(path, version)]
            offset, count = int(query["offset"]), int(query["bytes"])
            part = payload[offset:offset + count]
            if self.corrupt_read:
                part = bytes([part[0] ^ 1]) + part[1:] if part else part
            failures = self.read_failures.get(offset, [])
            failure = failures.pop(0) if failures else None
            if failure == "stop":
                raise KeyboardInterrupt
            if failure == "refuse":
                raise self.http_error(req, 403)
            return Response(raw=part, fail_after=1 if failure == "partial" else None)
        if req.method == "GET" and route.endswith("/revisions"):
            entries = [{key: meta[key] for key in ("version", "size", "md5")} for (_, _), (meta, _) in self.history.items()
                       if meta["id"] in parse.unquote(route)]
            return Response({"total": len(entries), "entries": entries})
        if req.method == "GET" and route.endswith("/meta") and "/files/" in route:
            meta_id = parse.unquote(route.split("/files/", 1)[1].removesuffix("/meta"))
            return Response(next(entry for entry in self.entries.values() if entry.get("id") == meta_id))
        raise AssertionError("Unexpected endpoint: " + route)


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.private = patch("pan.private_directory", side_effect=lambda directory: directory.mkdir(parents=True, exist_ok=True))
        self.private.start()
        self.sleep = patch("pan.time.sleep")
        self.sleep.start()
        self.server = Server()
        self.client = pan.Pan(SESSION, opener=self.server)
        self.store = transfers.TaskStore(self.directory / "tasks")
        self.manager = transfers.TransferManager(self.client, store=self.store)
        self.source = self.directory / "input.bin"
        self.source.write_bytes(b"abcdeXYfghij")

    def tearDown(self):
        self.sleep.stop()
        self.private.stop()
        self.temp.cleanup()

    def requests(self, suffix):
        return [request for request in self.server.requests if request[1].rsplit("/", 1)[-1] == suffix]

    def reads(self):
        return [request for request in self.server.requests if request[0] == "GET" and "/files/" in request[1]
                and not request[1].endswith(("/meta", "/revisions"))]

    def test_first_data_chunk_is_recoverable_because_empty_new_session_is_created_first(self):
        self.server.reject_sequence = b"XY"
        result = self.manager.upload(self.source, "/result.bin", mode="chunked")
        chunks = self.requests("chunked_upload")
        self.assertEqual(chunks[0][3], b"")
        self.assertNotIn("upload_id", chunks[0][2])
        self.assertTrue(all(request[2].get("upload_id") for request in chunks[1:]))
        self.assertEqual(self.server.content["/result.bin"], self.source.read_bytes())
        self.assertGreater(result["chunk_subdivisions"], 0)

    def test_unknown_empty_session_reply_is_retried_without_replaying_any_file_bytes(self):
        self.server.bootstrap_losses = 2
        self.manager.upload(self.source, "/result.bin", mode="chunked")
        chunks = self.requests("chunked_upload")
        self.assertEqual([request[3] for request in chunks[:3]], [b"", b"", b""])
        self.assertEqual(len(self.server.sessions), 3)
        self.assertEqual(self.server.content["/result.bin"], self.source.read_bytes())

    def test_http_413_for_known_chunk_subdivides_original_bytes(self):
        self.server.max_chunk = 2
        result = self.manager.upload(self.source, "/result.bin", mode="chunked")
        self.assertEqual(self.server.content["/result.bin"], self.source.read_bytes())
        self.assertGreater(result["chunk_subdivisions"], 0)

    def test_multipart_413_automatically_switches_to_chunked(self):
        self.server.multipart_413 = True
        self.manager.upload(self.source, "/result.bin")
        self.assertEqual(self.server.content["/result.bin"], self.source.read_bytes())
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_interrupt_saves_confirmed_offset_and_same_command_resumes_same_id(self):
        self.server.chunk_failures[4] = ["stop"]
        with self.assertRaises(KeyboardInterrupt):
            self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=4)
        task = self.store.list(self.manager.account)["entries"][0]
        saved = self.store.load(task["id"])
        self.assertEqual(saved["confirmed_offset"], 4)
        self.assertEqual(saved["status"], "interrupted")
        self.server.requests.clear()
        result = self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=4)
        first = self.requests("chunked_upload")[0]
        self.assertEqual(first[2]["upload_id"], saved["upload_id"])
        self.assertEqual(first[2]["offset"], "4")
        self.assertEqual(self.server.content["/result.bin"], self.source.read_bytes())
        self.assertEqual(result["task_id"], task["id"])

    def test_same_upload_after_completion_does_not_create_another_version(self):
        result = self.manager.upload(self.source, "/result.bin", mode="chunked")
        self.server.requests.clear()
        repeated = self.manager.upload(self.source, "/result.bin")
        self.assertTrue(repeated["already_completed"])
        self.assertEqual(result["version"], repeated["version"])
        self.assertFalse(self.requests("chunked_upload"))
        self.assertFalse(self.requests("commit_chunked_upload"))

    def test_interrupted_commit_is_verified_without_commit_replay(self):
        self.server.commit_loss = "after"
        with self.assertRaises(KeyboardInterrupt):
            self.manager.upload(self.source, "/result.bin", mode="chunked")
        self.server.commit_loss = None
        result = self.manager.upload(self.source, "/result.bin")
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)
        self.assertEqual(result["transfer_status"], "completed")

    def test_unproven_commit_never_replays_even_after_another_command(self):
        self.server.commit_loss = "before"
        with self.assertRaises(pan.PanError):
            self.manager.upload(self.source, "/result.bin", mode="chunked")
        self.server.commit_loss = None
        with self.assertRaises(pan.PanError):
            self.manager.upload(self.source, "/result.bin")
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_existing_target_is_preserved(self):
        self.server.put("/result.bin", b"original")
        with self.assertRaises(pan.PanError):
            self.manager.upload(self.source, "/result.bin")
        self.assertEqual(self.server.content["/result.bin"], b"original")
        self.assertFalse(self.requests("chunked_upload"))

    def test_directory_destination_appends_the_local_filename(self):
        self.manager.upload(self.source, "/new/")
        self.assertIn("/new/input.bin", self.server.content)

    def test_download_interrupt_retains_data_and_resumes_same_version(self):
        payload = b"abcdefghijkl"
        meta = self.server.put("/data.bin", payload)
        self.server.read_failures[4] = ["stop"]
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 4), self.assertRaises(KeyboardInterrupt):
            self.manager.download("/data.bin", target)
        task_id = self.store.list(self.manager.account)["entries"][0]["id"]
        task = self.store.load(task_id)
        self.assertEqual(task["confirmed_offset"], 4)
        self.assertEqual(Path(task["part"]).read_bytes(), b"abcd")
        self.server.requests.clear()
        with patch("transfers.RANGE_BYTES", 4):
            result = self.manager.resume(task_id)
        self.assertEqual(target.read_bytes(), payload)
        reads = self.reads()
        self.assertEqual(reads[0][2]["offset"], "4")
        self.assertTrue(all(request[2]["version"] == str(meta["version"]) for request in reads))
        self.assertEqual(result["sha256"], pan.hashlib.sha256(payload).hexdigest())

    def test_partial_range_retry_does_not_duplicate_bytes(self):
        payload = b"abcdefghijkl"
        self.server.put("/data.bin", payload)
        self.server.read_failures[4] = ["partial", "partial"]
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 4):
            self.manager.download("/data.bin", target)
        self.assertEqual(target.read_bytes(), payload)

    def test_corrupt_download_does_not_replace_existing_file(self):
        self.server.put("/data.bin", b"abcdef")
        self.server.corrupt_read = True
        target = self.directory / "download.bin"
        target.write_bytes(b"keep")
        with self.assertRaises(pan.PanError):
            self.manager.download("/data.bin", target, overwrite=True)
        self.assertEqual(target.read_bytes(), b"keep")

    def test_storage_locator_download_returns_actual_digests(self):
        payload = b"abcdef"
        self.server.put("/data.bin", payload, locator=True)
        target = self.directory / "download.bin"
        result = self.manager.download("/data.bin", target)
        self.assertEqual(result["md5"], pan.hashlib.md5(payload).hexdigest())
        self.assertEqual(result["sha256"], pan.hashlib.sha256(payload).hexdigest())
        self.assertEqual(result["integrity"], "size_and_version")

    def test_tampered_staging_prefix_stops_resume(self):
        self.server.put("/data.bin", b"abcdefghijkl")
        self.server.read_failures[4] = ["stop"]
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 4), self.assertRaises(KeyboardInterrupt):
            self.manager.download("/data.bin", target)
        task_id = self.store.list(self.manager.account)["entries"][0]["id"]
        Path(self.store.load(task_id)["part"]).write_bytes(b"xxxx")
        with self.assertRaises(pan.PanError):
            self.manager.resume(task_id)
        self.assertFalse(target.exists())

    def test_successful_download_can_be_repeated_without_network_data_reads(self):
        self.server.put("/data.bin", b"abcdef")
        target = self.directory / "download.bin"
        self.manager.download("/data.bin", target)
        self.server.requests.clear()
        result = self.manager.download("/data.bin", target)
        self.assertTrue(result["already_completed"])
        self.assertFalse(self.reads())

    def test_upload_directory_preserves_empty_directories_and_nested_files(self):
        directory = self.directory / "tree"
        (directory / "empty").mkdir(parents=True)
        (directory / "nested").mkdir()
        (directory / "nested/a.bin").write_bytes(b"nested")
        (directory / "b.bin").write_bytes(b"root")
        result = self.manager.upload(directory, "/tree")
        self.assertTrue(result["success"])
        self.assertEqual(result["transfer_status"], "completed")
        self.assertEqual(self.server.content["/tree/nested/a.bin"], b"nested")
        self.assertEqual(self.server.content["/tree/b.bin"], b"root")
        self.assertTrue(self.server.entries["/tree/empty"]["is_dir"])
        self.assertEqual(result["completed"], 2)

    def test_directory_conflict_is_found_before_any_write(self):
        directory = self.directory / "tree"
        directory.mkdir()
        (directory / "a.bin").write_bytes(b"a")
        (directory / "b.bin").write_bytes(b"b")
        self.server.put("/tree/b.bin", b"keep")
        with self.assertRaises(pan.PanError):
            self.manager.upload(directory, "/tree")
        self.assertFalse(any(request[1] == "/v1/fileops/create_folder" or isinstance(request[3], pan.MultipartBody)
                             for request in self.server.requests))
        self.assertNotIn("/tree/a.bin", self.server.content)

    def test_directory_download_preserves_structure(self):
        self.server.entries["/tree"] = {"id": "tree", "path": "/tree", "is_dir": True, "insertable": True}
        self.server.entries["/tree/empty"] = {"id": "empty", "path": "/tree/empty", "is_dir": True}
        self.server.entries["/tree/nested"] = {"id": "nested", "path": "/tree/nested", "is_dir": True}
        self.server.put("/tree/nested/a.bin", b"nested")
        self.server.put("/tree/b.bin", b"root")
        target = self.directory / "tree"
        result = self.manager.download("/tree", target)
        self.assertTrue(result["success"])
        self.assertEqual(result["transfer_status"], "completed")
        self.assertEqual((target / "nested/a.bin").read_bytes(), b"nested")
        self.assertTrue((target / "empty").is_dir())

    def test_cancel_marker_is_separate_from_checkpoint_writes(self):
        task = self.manager._task("upload", str(self.source), "/result.bin")
        self.store.save(task)
        self.store.cancel(task["id"], self.manager.account)
        self.manager.checkpoint(task, status="running")
        with self.assertRaises(pan.PanError) as caught:
            self.manager.check_cancel(task)
        self.assertEqual(caught.exception.code, "transfer_cancelled")

    def test_other_account_cannot_resume_or_cancel_task(self):
        result = self.manager.upload(self.source, "/result.bin")
        other = transfers.TransferManager(pan.Pan(pan.Session("other-token", "other-root", "other-user")), store=self.store)
        with self.assertRaises(pan.PanError):
            other.resume(result["task_id"])
        with self.assertRaises(pan.PanError):
            self.store.cancel(result["task_id"], other.account)

    def test_journal_never_stores_authentication_token(self):
        self.server.chunk_failures[4] = ["partial", "partial", "partial"]
        try:
            self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=4)
        except pan.PanError:
            pass
        for path in self.store.directory.glob("*.json"):
            self.assertNotIn(SESSION.token, path.read_text(encoding="utf-8"))

    def test_os_lock_prevents_two_simultaneous_writers_and_releases(self):
        path = self.store.directory / "fixture.lock"
        with transfers.TaskLock(path):
            with self.assertRaises(pan.PanError):
                with transfers.TaskLock(path):
                    self.fail("Second writer acquired the lock")
        with transfers.TaskLock(path):
            pass

    def test_changed_source_uses_new_session_for_a_new_command_but_cannot_resume_old_task(self):
        self.server.chunk_failures[4] = ["stop"]
        with self.assertRaises(KeyboardInterrupt):
            self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=4)
        old_task_id = self.store.list(self.manager.account)["entries"][0]["id"]
        self.source.write_bytes(b"new file data")
        with self.assertRaises(pan.PanError) as caught:
            self.manager.resume(old_task_id)
        self.assertEqual(caught.exception.code, "transfer_source_changed")
        result = self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=4)
        self.assertNotEqual(result["task_id"], old_task_id)
        self.assertEqual(self.server.content["/result.bin"], b"new file data")
        self.assertEqual(len(self.server.sessions), 2)

    def test_task_resume_reselects_original_group_root(self):
        group = pan.Pan(SESSION, "fixture-group-root", opener=self.server)
        manager = transfers.TransferManager(group, store=self.store)
        self.server.chunk_failures[4] = ["stop"]
        with self.assertRaises(KeyboardInterrupt):
            manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=4)
        task_id = self.store.list(manager.account)["entries"][0]["id"]
        self.server.requests.clear()
        self.manager.resume(task_id)
        commit = self.requests("commit_chunked_upload")[0]
        self.assertEqual(commit[2]["root_id"], "fixture-group-root")

    def test_commit_refusal_can_be_retried_on_a_new_command_without_uploading_bytes_again(self):
        self.server.commit_refusal = 403
        with self.assertRaises(pan.PanError):
            self.manager.upload(self.source, "/result.bin", mode="chunked")
        task_id = self.store.list(self.manager.account)["entries"][0]["id"]
        self.assertEqual(self.store.load(task_id)["phase"], "chunk")
        self.server.commit_refusal = None
        self.server.requests.clear()
        self.manager.resume(task_id)
        self.assertFalse(self.requests("chunked_upload"))
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_directory_resume_does_not_repeat_successful_files(self):
        source = self.directory / "tree"
        source.mkdir()
        (source / "a.bin").write_bytes(b"a")
        (source / "b.bin").write_bytes(b"b")
        self.server.multipart_refusals["/tree/b.bin"] = 403
        with self.assertRaises(pan.PanError) as caught:
            self.manager.upload(source, "/tree")
        task_id = caught.exception.details["task_id"]
        self.assertEqual(caught.exception.details["transfer_status"], "interrupted")
        version = self.server.entries["/tree/a.bin"]["version"]
        self.server.multipart_refusals.clear()
        result = self.manager.resume(task_id)
        self.assertTrue(result["success"])
        self.assertEqual(result["transfer_status"], "completed")
        self.assertEqual(self.server.entries["/tree/a.bin"]["version"], version)
        self.assertEqual(self.server.content["/tree/b.bin"], b"b")

    def test_changed_directory_manifest_cannot_silently_drop_pending_files_on_resume(self):
        source = self.directory / "tree"
        source.mkdir()
        (source / "a.bin").write_bytes(b"a")
        (source / "b.bin").write_bytes(b"b")
        self.server.multipart_refusals["/tree/b.bin"] = 403
        with self.assertRaises(pan.PanError) as caught:
            self.manager.upload(source, "/tree")
        task_id = caught.exception.details["task_id"]
        (source / "b.bin").unlink()
        with self.assertRaises(pan.PanError) as changed:
            self.manager.resume(task_id)
        self.assertEqual(changed.exception.code, "transfer_source_changed")

    def test_directory_cancel_stops_current_child_before_commit(self):
        source = self.directory / "tree"
        source.mkdir()
        (source / "a.bin").write_bytes(b"a" * 10)
        original_open = self.server.open
        cancelled = False
        def open_and_cancel(req, **kwargs):
            nonlocal cancelled
            if isinstance(req.data, pan.MultipartBody) and not cancelled:
                cancelled = True
                self.store.cancel(self.manager.parent_task, self.manager.account)
            return original_open(req, **kwargs)
        self.server.open = open_and_cancel
        with self.assertRaises(pan.PanError) as caught:
            self.manager.upload(source, "/tree")
        task = self.store.load(caught.exception.details["task_id"])
        self.assertEqual(task["status"], "cancelled")
        self.assertEqual(caught.exception.details["transfer_status"], "cancelled")
        self.assertNotIn("/tree/a.bin", self.server.content)

    def test_download_resume_pins_original_version_after_remote_overwrite(self):
        original = b"abcdefghijkl"
        meta = self.server.put("/data.bin", original)
        self.server.read_failures[4] = ["stop"]
        target = self.directory / "data.bin"
        with patch("transfers.RANGE_BYTES", 4), self.assertRaises(KeyboardInterrupt):
            self.manager.download("/data.bin", target)
        task_id = self.store.list(self.manager.account)["entries"][0]["id"]
        self.server.put("/data.bin", b"new content")
        with patch("transfers.RANGE_BYTES", 4):
            result = self.manager.resume(task_id)
        self.assertEqual(result["version"], meta["version"])
        self.assertEqual(target.read_bytes(), original)

    def test_directory_download_resume_keeps_manifest_versions(self):
        self.server.entries["/tree"] = {"id": "tree", "path": "/tree", "is_dir": True}
        self.server.put("/tree/a.bin", b"original-a")
        old_b = self.server.put("/tree/b.bin", b"original-b")
        self.server.read_failures[0] = [None, "refuse"]
        target = self.directory / "download-tree"
        with self.assertRaises(pan.PanError) as caught:
            self.manager.download("/tree", target)
        task_id = caught.exception.details["task_id"]
        self.server.put("/tree/b.bin", b"new-b")
        result = self.manager.resume(task_id)
        self.assertTrue(result["success"])
        self.assertEqual((target / "b.bin").read_bytes(), b"original-b")
        self.assertTrue(any(item["version"] == old_b["version"] for item in result["entries"]))

    def test_completed_publication_after_crash_is_recognized_without_download(self):
        payload = b"abcdef"
        self.server.put("/data.bin", payload)
        target = self.directory / "data.bin"
        result = self.manager.download("/data.bin", target)
        task = self.store.load(result["task_id"])
        task.update(status="interrupted", phase="publish")
        self.store.save(task)
        self.server.requests.clear()
        resumed = self.manager.resume(task["id"])
        self.assertEqual(resumed["transfer_status"], "completed")
        self.assertFalse(self.reads())

    def test_download_after_local_deletion_starts_again(self):
        payload = b"abcdef"
        self.server.put("/data.bin", payload)
        target = self.directory / "data.bin"
        self.manager.download("/data.bin", target)
        target.unlink()
        self.manager.download("/data.bin", target)
        self.assertEqual(target.read_bytes(), payload)

    def test_unconfirmed_tail_is_truncated_before_resuming_download(self):
        payload = b"abcdefghijkl"
        self.server.put("/data.bin", payload)
        self.server.read_failures[4] = ["stop"]
        target = self.directory / "data.bin"
        with patch("transfers.RANGE_BYTES", 4), self.assertRaises(KeyboardInterrupt):
            self.manager.download("/data.bin", target)
        task_id = self.store.list(self.manager.account)["entries"][0]["id"]
        part = Path(self.store.load(task_id)["part"])
        with part.open("ab") as stream:
            stream.write(b"unconfirmed bytes")
        self.manager.resume(task_id)
        self.assertEqual(target.read_bytes(), payload)

    def test_corrupt_task_record_is_not_treated_as_a_fresh_upload(self):
        result = self.manager.upload(self.source, "/result.bin")
        path = self.store._path(result["task_id"])
        task = json.loads(path.read_text(encoding="utf-8"))
        task.pop("phase")
        path.write_text(json.dumps(task), encoding="utf-8")
        with self.assertRaises(pan.PanError) as caught:
            self.manager.upload(self.source, "/result.bin")
        self.assertEqual(caught.exception.code, "transfer_state_invalid")

    def test_request_budget_bounds_size_subdivision(self):
        self.server.max_chunk = 0
        with patch("pan.CHUNK_ADAPTIVE_REQUESTS", 5), self.assertRaises(pan.PanError):
            self.manager.upload(self.source, "/result.bin", mode="chunked")
        self.assertLessEqual(len(self.requests("chunked_upload")), 6)
        self.assertFalse(self.requests("commit_chunked_upload"))

    def test_task_state_failure_stops_before_network_content_write(self):
        original_save = self.store.save
        def fail_save(task):
            if task.get("phase") == "chunk":
                raise pan.PanError("fixture storage full", code="transfer_state_write_failed")
            return original_save(task)
        self.store.save = fail_save
        with self.assertRaises(pan.PanError):
            self.manager.upload(self.source, "/result.bin", mode="chunked")
        self.assertFalse(self.requests("chunked_upload"))

    def test_multipart_progress_does_not_mark_sent_data_as_confirmed(self):
        events = []
        manager = transfers.TransferManager(self.client, store=self.store, progress=events.append)
        manager.upload(self.source, "/result.bin")
        sent = [event for event in events if "sent_bytes" in event]
        self.assertTrue(sent)
        self.assertTrue(all(event["bytes"] == 0 for event in sent))
        self.assertEqual(events[-1]["bytes"], self.source.stat().st_size)

    def test_deleted_completed_upload_can_restart_and_resume_without_discarding_the_new_session(self):
        first = self.manager.upload(self.source, "/result.bin", mode="chunked")
        del self.server.entries["/result.bin"]
        self.server.chunk_failures[4] = ["stop"]
        with self.assertRaises(KeyboardInterrupt):
            self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=4)
        saved = self.store.load(first["task_id"])
        self.assertEqual(saved["confirmed_offset"], 4)
        self.manager.resume(saved["id"])
        self.assertEqual(len(self.server.sessions), 2)
        self.assertEqual(self.server.content["/result.bin"], self.source.read_bytes())

    def test_uppercase_server_md5_is_accepted(self):
        original_put = self.server.put
        def put(*args, **kwargs):
            result = original_put(*args, **kwargs)
            result["md5"] = result["md5"].upper()
            return result
        self.server.put = put
        self.manager.upload(self.source, "/result.bin", mode="chunked")
        self.assertEqual(self.server.content["/result.bin"], self.source.read_bytes())
        result = pan.dispatch(pan.build_parser().parse_args(["verify", "/result.bin"]), self.client)
        self.assertEqual(result["integrity"], "server_md5")

    def test_directory_resume_recognizes_a_committed_child_with_a_lost_reply_before_any_new_write(self):
        source = self.directory / "tree"
        source.mkdir()
        (source / "a.bin").write_bytes(b"a")
        self.server.commit_loss = "after"
        with patch("pan.MULTIPART_LIMIT", 0), self.assertRaises(KeyboardInterrupt):
            self.manager.upload(source, "/tree")
        self.server.commit_loss = None
        result = self.manager.upload(source, "/tree")
        self.assertTrue(result["success"])
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_empty_directory_conflict_stops_before_creating_any_remote_directory(self):
        source = self.directory / "tree"
        (source / "empty").mkdir(parents=True)
        self.server.put("/tree/empty", b"keep")
        with self.assertRaises(pan.PanError):
            self.manager.upload(source, "/tree")
        self.assertFalse(self.requests("create_folder"))
        self.assertEqual(self.server.content["/tree/empty"], b"keep")

    def test_unwritable_directory_stops_before_network_writes(self):
        source = self.directory / "tree"
        (source / "empty").mkdir(parents=True)
        self.server.entries["/tree"] = {"id": "tree", "path": "/tree", "is_dir": True, "insertable": False}
        with self.assertRaises(pan.PanError):
            self.manager.upload(source, "/tree")
        self.assertFalse(self.requests("create_folder"))

    def test_repeating_download_after_remote_overwrite_resumes_the_original_version(self):
        original = b"abcdefghijkl"
        meta = self.server.put("/data.bin", original)
        self.server.read_failures[4] = ["stop"]
        target = self.directory / "data.bin"
        with patch("transfers.RANGE_BYTES", 4), self.assertRaises(KeyboardInterrupt):
            self.manager.download("/data.bin", target)
        self.server.put("/data.bin", b"new content")
        result = self.manager.download("/data.bin", target)
        self.assertEqual(result["version"], meta["version"])
        self.assertEqual(target.read_bytes(), original)

    def test_repeating_directory_download_keeps_the_original_manifest_versions(self):
        self.server.entries["/tree"] = {"id": "tree", "path": "/tree", "is_dir": True}
        self.server.put("/tree/a.bin", b"original-a")
        original_b = self.server.put("/tree/b.bin", b"original-b")
        self.server.read_failures[0] = [None, "refuse"]
        target = self.directory / "tree"
        with self.assertRaises(pan.PanError):
            self.manager.download("/tree", target)
        self.server.put("/tree/b.bin", b"new-b")
        result = self.manager.download("/tree", target)
        self.assertTrue(result["success"])
        self.assertEqual((target / "b.bin").read_bytes(), b"original-b")
        self.assertTrue(any(entry["version"] == original_b["version"] for entry in result["entries"]))

    def test_local_directory_conflict_is_found_before_creating_other_directories(self):
        self.server.entries["/tree"] = {"id": "tree", "path": "/tree", "is_dir": True}
        for name in ("new", "blocked"):
            self.server.entries["/tree/" + name] = {"id": name, "path": "/tree/" + name, "is_dir": True}
        target = self.directory / "tree"
        target.mkdir()
        (target / "blocked").write_bytes(b"keep")
        with self.assertRaises(pan.PanError):
            self.manager.download("/tree", target)
        self.assertFalse((target / "new").exists())
        self.assertEqual((target / "blocked").read_bytes(), b"keep")

    def test_failed_local_publication_retains_task_and_can_resume_without_redownloading(self):
        self.server.put("/data.bin", b"abcdef")
        target = self.directory / "data.bin"
        with patch("pan.publish_file", side_effect=PermissionError(errno.EACCES, "fixture")), self.assertRaises(pan.PanError) as caught:
            self.manager.download("/data.bin", target)
        saved = self.store.load(caught.exception.details["task_id"])
        self.assertEqual(saved["phase"], "publish")
        self.assertEqual(saved["status"], "failed")
        self.server.requests.clear()
        self.manager.resume(saved["id"])
        self.assertEqual(target.read_bytes(), b"abcdef")
        self.assertFalse(self.reads())

    def test_a_destination_created_during_download_is_preserved(self):
        self.server.put("/data.bin", b"abcdef")
        target = self.directory / "data.bin"
        def concurrent_file(event):
            if event["phase"] == "publish":
                target.write_bytes(b"concurrent file")
        self.manager.progress = concurrent_file
        with self.assertRaises(pan.PanError):
            self.manager.download("/data.bin", target)
        self.assertEqual(target.read_bytes(), b"concurrent file")

    def test_cli_upload_and_download_return_managed_task_results(self):
        args = pan.build_parser().parse_args(["--quiet", "upload", str(self.source), "/cli.bin"])
        with patch.object(self.client, "transfers", return_value=self.manager):
            uploaded = pan.dispatch(args, self.client)
        target = self.directory / "cli.bin"
        args = pan.build_parser().parse_args(["--quiet", "download", "/cli.bin", "--output", str(target)])
        with patch.object(self.client, "transfers", return_value=self.manager):
            downloaded = pan.dispatch(args, self.client)
        self.assertEqual(uploaded["transfer_status"], "completed")
        self.assertEqual(downloaded["transfer_status"], "completed")
        self.assertEqual(target.read_bytes(), self.source.read_bytes())

    def test_cli_download_id_uses_version_pinned_managed_download(self):
        meta = self.server.put("/data.bin", b"abcdef")
        target = self.directory / "data.bin"
        args = pan.build_parser().parse_args(["--quiet", "download-id", meta["id"], "--output", str(target)])
        with patch.object(self.client, "transfers", return_value=self.manager):
            result = pan.dispatch(args, self.client)
        self.assertEqual(result["version"], meta["version"])
        self.assertEqual(result["transfer_status"], "completed")
        self.assertEqual(target.read_bytes(), b"abcdef")
        self.assertTrue(all(request[1].endswith("/files/" + meta["id"]) for request in self.reads()))

    def test_cancellation_after_the_final_range_prevents_local_publication(self):
        self.server.put("/data.bin", b"abcdef")
        target = self.directory / "data.bin"
        def cancel_before_publish(event):
            if event["phase"] == "publish":
                self.store.cancel(event["task_id"], self.manager.account)
        self.manager.progress = cancel_before_publish
        with self.assertRaises(pan.PanError) as caught:
            self.manager.download("/data.bin", target)
        self.assertEqual(caught.exception.code, "transfer_cancelled")
        self.assertFalse(target.exists())
        self.manager.progress = None
        self.manager.resume(caught.exception.details["task_id"])
        self.assertEqual(target.read_bytes(), b"abcdef")

    def test_directory_strategy_options_are_applied_to_each_child_and_saved(self):
        source = self.directory / "tree"
        source.mkdir()
        (source / "a.bin").write_bytes(b"abcdef")
        result = self.manager.upload(source, "/tree", mode="chunked", chunk_size=2)
        parent = self.store.load(result["task_id"])
        child = self.store.load(parent["children"][0])
        self.assertEqual(child["chunk_size"], 2)
        self.assertEqual(child["mode"], "chunked")
        self.assertEqual([len(request[3]) for request in self.requests("chunked_upload")], [0, 2, 2, 2])

    def test_directory_upload_to_a_parent_keeps_the_source_directory_name(self):
        source = self.directory / "tree"
        (source / "empty").mkdir(parents=True)
        (source / "a.bin").write_bytes(b"a")
        self.manager.upload(source, "/parent/")
        self.assertEqual(self.server.content["/parent/tree/a.bin"], b"a")
        self.assertTrue(self.server.entries["/parent/tree/empty"]["is_dir"])

    def test_cli_verify_compares_the_full_content_with_the_local_source(self):
        self.server.put("/data.bin", self.source.read_bytes(), locator=True)
        args = pan.build_parser().parse_args(["verify", "/data.bin", "--source", str(self.source)])
        result = pan.dispatch(args, self.client)
        self.assertEqual(result["sha256"], pan.hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(result["integrity"], "source_md5_sha256")
        self.server.corrupt_read = True
        with self.assertRaises(pan.PanError):
            pan.dispatch(args, self.client)

    def test_local_task_commands_do_not_validate_network_session_or_open_a_browser(self):
        uploaded = self.manager.upload(self.source, "/data.bin")
        task = self.store.load(uploaded["task_id"])
        task.update(status="interrupted", phase="verify")
        self.store.save(task)
        for command in (["transfers"], ["transfer", task["id"]], ["cancel", task["id"]]):
            output = io.StringIO()
            with patch("pan.SessionCache.load", return_value=SESSION), patch("pan.ensure_session") as auth, \
                 patch("pan.Pan.transfers", return_value=self.manager), contextlib.redirect_stdout(output):
                self.assertEqual(pan.main(command), 0)
                auth.assert_not_called()
            value = json.loads(output.getvalue())
            self.assertIsInstance(value, dict)
        self.assertTrue(self.store.cancelled(task["id"]))

    def test_doctor_distinguishes_auth_refusal_from_an_unreachable_network(self):
        args = pan.build_parser().parse_args(["doctor", "--online"])
        with patch("pan.SessionCache.load", return_value=SESSION), patch("pan.cdp_info", return_value={}), \
             patch("pan.Pan.space", side_effect=pan.AuthRequired("fixture", status=401)):
            result = pan.diagnose(args)
        self.assertTrue(result["network_reachable"])
        self.assertFalse(result["authenticated"])


class JournalReplacementTests(unittest.TestCase):
    def test_transient_windows_sharing_failure_preserves_old_state_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target, temporary = root / "task.json", root / "new.tmp"
            target.write_text("old", encoding="utf-8")
            temporary.write_text("new", encoding="utf-8")
            replace, calls = os.replace, []
            def transient(source, destination):
                calls.append(destination.read_text(encoding="utf-8"))
                if len(calls) == 1:
                    exc = PermissionError(errno.EACCES, "reader holds checkpoint")
                    exc.winerror = 5
                    raise exc
                return replace(source, destination)
            with patch("transfers.os.replace", side_effect=transient), patch("transfers.time.sleep") as wait:
                transfers.replace_journal(temporary, target)
            self.assertEqual(calls, ["old", "old"])
            self.assertEqual(target.read_text(encoding="utf-8"), "new")
            wait.assert_called_once_with(.02)

    def test_real_io_failure_never_retries_or_replaces_old_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target, temporary = root / "task.json", root / "new.tmp"
            target.write_text("old", encoding="utf-8")
            temporary.write_text("new", encoding="utf-8")
            with patch("transfers.os.replace", side_effect=OSError(errno.ENOSPC, "full")) as replace, \
                 patch("transfers.time.sleep") as wait, self.assertRaises(OSError):
                transfers.replace_journal(temporary, target)
            self.assertEqual(replace.call_count, 1)
            wait.assert_not_called()
            self.assertEqual(target.read_text(encoding="utf-8"), "old")

    def test_persistent_sharing_failure_has_a_bounded_retry_budget(self):
        exc = PermissionError(errno.EACCES, "checkpoint remains locked")
        exc.winerror = 32
        with patch("transfers.os.replace", side_effect=exc) as replace, \
             patch("transfers.time.sleep") as wait, self.assertRaises(PermissionError):
            transfers.replace_journal(Path("temporary"), Path("target"))
        self.assertEqual(replace.call_count, 5)
        self.assertEqual(wait.call_count, 4)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_checkpoint_can_be_published_when_a_windows_reader_releases_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target, temporary = root / "task.json", root / "new.tmp"
            target.write_text("old", encoding="utf-8")
            temporary.write_text("new", encoding="utf-8")
            reader = target.open("rb")
            timer = threading.Timer(.05, reader.close)
            timer.start()
            try:
                transfers.replace_journal(temporary, target)
            finally:
                timer.join()
                reader.close()
            self.assertEqual(target.read_text(encoding="utf-8"), "new")


if __name__ == "__main__":
    unittest.main(verbosity=2)
