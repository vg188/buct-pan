"""Observable concurrency, durable range acknowledgements, and read integrity tests."""
import _bootstrap
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import ssl
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib import parse
from urllib import request

import pan
import parallel_io
import transfers
import transport
from test_transfers import Response, Server, SESSION


def query(req):
    return {key: values[0] for key, values in parse.parse_qs(parse.urlsplit(req.full_url).query).items()}


class AccelerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.private = patch("pan.private_directory", side_effect=lambda path: path.mkdir(parents=True, exist_ok=True))
        self.private.start()
        self.sleep = patch("pan.time.sleep")
        self.sleep.start()
        self.server = Server()
        self.client = pan.Pan(SESSION, opener=self.server)
        self.store = transfers.TaskStore(self.directory / "tasks")
        self.manager = transfers.TransferManager(self.client, store=self.store)
        self.source = self.directory / "input.bin"
        self.payload = b"0123456789abcdef" * 4
        self.source.write_bytes(self.payload)

    def tearDown(self):
        self.sleep.stop()
        self.private.stop()
        self.temp.cleanup()

    def requests(self, endpoint):
        return [request for request in self.server.requests if request[1].rsplit("/", 1)[-1] == endpoint]

    def task(self, direction="upload"):
        return next(self.store.load(item["id"]) for item in self.store.list(self.manager.account)["entries"]
                    if item["direction"] == direction)

    def upload(self, **kwargs):
        return self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=8, workers=3, **kwargs)

    def install_reordered_chunks(self):
        original, ready = self.server.open, threading.Event()
        def opened(req, **kwargs):
            values = query(req)
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data:
                offset = int(values["offset"])
                if offset == 0 and len(req.data) > 1:
                    self.assertTrue(ready.wait(2))
                    threading.Event().wait(0.15)
                result = original(req, **kwargs)
                if offset == 16:
                    ready.set()
                return result
            return original(req, **kwargs)
        self.server.open = opened
        return original

    def install_locator_commits(self):
        put = self.server.put
        self.server.put = lambda path, payload, **options: put(path, payload, locator=True)

    def test_out_of_order_uploads_save_ranges_without_marking_holes_complete(self):
        self.install_reordered_chunks()
        snapshots, save = [], self.store.save
        def saved(task):
            save(task)
            snapshots.append(json.loads(json.dumps(task)))
        with patch.object(self.store, "save", side_effect=saved):
            result = self.upload()
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        self.assertEqual(result["upload_workers"], 3)
        self.assertTrue(any(task.get("uploaded_ranges") and task["confirmed_offset"] == 0 for task in snapshots))
        self.assertEqual(self.task()["uploaded_ranges"], [[0, len(self.payload)]])
        chunks = self.requests("chunked_upload")
        self.assertEqual((chunks[-1][2]["offset"], chunks[-1][3]), ("63", self.payload[-1:]))
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_resume_skips_acknowledged_ranges_beyond_an_unfinished_prefix(self):
        original, ready = self.server.open, threading.Event()
        def opened(req, **kwargs):
            values = query(req)
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data:
                if int(values["offset"]) == 0:
                    self.assertTrue(ready.wait(2))
                    threading.Event().wait(0.15)
                    raise self.server.http_error(req, 403)
                result = original(req, **kwargs)
                ready.set()
                return result
            return original(req, **kwargs)
        self.server.open = opened
        with self.assertRaises(pan.PanError) as failed:
            self.upload()
        self.assertEqual(failed.exception.status, 403)
        task = self.task()
        self.assertEqual(task["confirmed_offset"], 0)
        self.assertTrue(task["uploaded_ranges"])
        self.assertFalse(self.requests("commit_chunked_upload"))
        self.server.open = original
        self.server.requests.clear()
        result = transfers.TransferManager(self.client, store=self.store).resume(task["id"])
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        for request in self.requests("chunked_upload"):
            if len(request[3]) > 1:
                start = int(request[2]["offset"])
                self.assertFalse(any(left <= start < right for left, right in task["uploaded_ranges"]))
        self.assertEqual(result["upload_workers"], 3)

    def test_partial_write_is_replayed_at_the_same_offset_with_parallel_upload(self):
        self.server.chunk_failures[8] = ["partial"]
        result = self.upload()
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        blocks = [request[3] for request in self.requests("chunked_upload") if request[2].get("offset") == "8"]
        self.assertEqual(blocks, [self.payload[8:16], self.payload[8:16]])
        self.assertEqual(result["chunk_retries_used"], 1)

    def test_parallel_http_413_subdivision_preserves_all_original_bytes(self):
        self.server.max_chunk = 2
        result = self.upload()
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        self.assertGreater(result["chunk_subdivisions"], 0)

    def test_parallel_temporary_subrange_timeout_preserves_content_and_acknowledged_ranges(self):
        self.server.reject_sequence = b"23"
        self.server.chunk_failures[0] = ["timeout"]
        result = self.upload()
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        self.assertEqual(self.task()["uploaded_ranges"], [[0, len(self.payload)]])
        self.assertEqual(result["transfer_status"], "completed")
        first_byte = [req for req in self.requests("chunked_upload") if req[2].get("offset") == "0" and req[3] == self.payload[:1]]
        self.assertEqual(len(first_byte), 2)
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_parallel_request_budget_stops_before_commit(self):
        self.server.max_chunk = 1
        with patch("pan.CHUNK_ADAPTIVE_REQUESTS", 3), self.assertRaises(pan.PanError):
            self.upload()
        self.assertFalse(self.requests("commit_chunked_upload"))
        self.assertLessEqual(len(self.requests("chunked_upload")), 1 + 3 * 3)

    def test_last_failed_range_uses_idle_workers_within_the_original_pool(self):
        self.payload = bytes(range(16))
        self.source.write_bytes(self.payload)
        self.server.max_chunk = 1
        original, barrier, lock = self.server.open, threading.Barrier(3), threading.Lock()
        active = peak = 0
        def opened(req, **kwargs):
            nonlocal active, peak
            if not req.full_url.split("?", 1)[0].endswith("/chunked_upload") or not req.data:
                return original(req, **kwargs)
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if len(req.data) == 1 and int(query(req)["offset"]) < 3:
                    barrier.wait(timeout=2)
                return original(req, **kwargs)
            finally:
                with lock:
                    active -= 1
        self.server.open = opened
        result = self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=16, workers=3)
        self.assertEqual(peak, 3)
        self.assertEqual(result["chunk_subdivisions"], 1)
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)
        chunks = self.requests("chunked_upload")
        self.assertEqual((chunks[-1][2]["offset"], chunks[-1][3]), ("15", self.payload[-1:]))
        for _, _, values, block, _ in chunks:
            start = int(values.get("offset", 0))
            self.assertEqual(block, self.payload[start:start + len(block)])

    def test_all_scheduled_descendants_share_one_original_range_budget(self):
        self.server.max_chunk = 1
        with patch("pan.CHUNK_ADAPTIVE_REQUESTS", 8), self.assertRaises(pan.PanError) as failure:
            self.manager.upload(self.source, "/result.bin", mode="chunked", chunk_size=64, workers=3)
        data = [req for req in self.requests("chunked_upload") if req[3]]
        self.assertEqual(len(data), 8)
        self.assertEqual(failure.exception.details["failure_stage"], "adaptive_limit")
        self.assertEqual(failure.exception.details["chunk_adaptive_requests"], 8)
        self.assertEqual(failure.exception.details["original_chunk_bytes"], 64)
        self.assertFalse(self.requests("commit_chunked_upload"))

    def test_remote_disconnected_ranges_split_without_full_block_backoff(self):
        original = self.server.open
        def opened(req, **kwargs):
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data and len(req.data) > 2:
                raise pan.PanError("fixture closed range", details={"failure_stage": "request",
                                                                   "network_error": "RemoteDisconnected"})
            return original(req, **kwargs)
        self.server.open = opened
        result = self.upload()
        self.assertEqual(result["chunk_retries_used"], 0)
        self.assertEqual(result["chunk_subdivisions"], 8)
        self.assertEqual(self.server.content["/result.bin"], self.payload)

    def test_zero_retries_disables_scheduled_subdivision(self):
        self.server.max_chunk = 2
        with self.assertRaises(pan.PanError) as failure:
            self.upload(chunk_retries=0)
        self.assertEqual(failure.exception.status, 413)
        self.assertTrue(all(len(req[3]) == 8 for req in self.requests("chunked_upload") if req[3]))
        self.assertFalse(self.requests("commit_chunked_upload"))

    def test_scheduled_subrange_refusal_stops_without_commit(self):
        self.server.max_chunk = 2
        original = self.server.open
        def opened(req, **kwargs):
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data == self.payload[:1]:
                raise self.server.http_error(req, 403)
            return original(req, **kwargs)
        self.server.open = opened
        with self.assertRaises(pan.PanError) as failure:
            self.upload()
        self.assertEqual(failure.exception.status, 403)
        self.assertFalse(self.requests("commit_chunked_upload"))

    def test_cancelled_subdivisions_save_ranges_and_resume_skips_them(self):
        self.server.max_chunk = 2
        cancelled = False
        def progress(event):
            nonlocal cancelled
            if not cancelled and event["phase"] == "chunk" and event["bytes"]:
                cancelled = True
                self.store.cancel(event["task_id"], self.manager.account)
        self.manager.progress = progress
        with self.assertRaises(pan.PanError) as failure:
            self.upload()
        self.assertEqual(failure.exception.code, "transfer_cancelled")
        task = self.task()
        confirmed = task["uploaded_ranges"]
        self.assertTrue(confirmed)
        self.assertFalse(self.requests("commit_chunked_upload"))
        self.server.requests.clear()
        self.manager.progress = None
        self.manager.resume(task["id"])
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)
        for _, _, values, block, _ in self.requests("chunked_upload")[:-1]:
            start = int(values["offset"])
            self.assertFalse(any(start < right and start + len(block) > left for left, right in confirmed))

    def test_unsupported_parallel_offset_drains_workers_and_falls_back_to_sequential(self):
        original = self.server.open
        def opened(req, **kwargs):
            response = original(req, **kwargs)
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data and threading.current_thread() is not threading.main_thread():
                value = json.loads(response.read())
                response.close()
                value["offset"] += 1
                return Response(value)
            return response
        self.server.open = opened
        result = self.upload()
        self.assertEqual(self.task()["workers"], 1)
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)
        self.assertEqual(result["bytes"], 64)

    def test_changed_session_id_is_a_failure_and_never_a_parallel_fallback(self):
        original = self.server.open
        def opened(req, **kwargs):
            response = original(req, **kwargs)
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data:
                value = json.loads(response.read())
                response.close()
                value["id"] = "unexpected-session"
                return Response(value)
            return response
        self.server.open = opened
        with self.assertRaises(pan.PanError):
            self.upload()
        self.assertFalse(self.requests("commit_chunked_upload"))

    def test_cancellation_retains_acknowledged_ranges_and_resume_reuses_them(self):
        cancelled = False
        def progress(event):
            nonlocal cancelled
            if not cancelled and event["phase"] == "chunk" and event["bytes"]:
                cancelled = True
                self.store.cancel(event["task_id"], self.manager.account)
        self.manager.progress = progress
        with self.assertRaises(pan.PanError) as failure:
            self.upload()
        self.assertEqual(failure.exception.code, "transfer_cancelled")
        self.assertFalse(self.requests("commit_chunked_upload"))
        task = self.task()
        self.assertEqual(task["status"], "cancelled")
        self.assertTrue(task["uploaded_ranges"])
        self.manager.progress = None
        self.manager.resume(task["id"])
        self.assertEqual(self.server.content["/result.bin"], self.payload)

    def test_keyboard_interrupt_leaves_a_resumable_parallel_journal(self):
        interrupted = False
        def progress(event):
            nonlocal interrupted
            if not interrupted and event["phase"] == "chunk" and event["bytes"]:
                interrupted = True
                raise KeyboardInterrupt
        self.manager.progress = progress
        with self.assertRaises(KeyboardInterrupt):
            self.upload()
        task = self.task()
        self.assertEqual(task["status"], "interrupted")
        self.assertFalse(self.requests("commit_chunked_upload"))
        self.manager.progress = None
        self.manager.resume(task["id"])
        self.assertEqual(self.server.content["/result.bin"], self.payload)

    def test_lost_parallel_commit_reply_is_verified_without_repeating_commit(self):
        self.server.commit_loss = "after"
        with self.assertRaises(KeyboardInterrupt):
            self.upload()
        task = self.task()
        self.assertEqual(task["phase"], "commit")
        self.server.commit_loss = None
        result = self.manager.resume(task["id"])
        self.assertEqual(result["transfer_status"], "completed")
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_changed_source_stops_parallel_upload_before_commit(self):
        original, changed = self.server.open, threading.Event()
        def opened(req, **kwargs):
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data and not changed.is_set():
                changed.set()
                self.source.write_bytes(b"x" * 64)
                stat = self.source.stat()
                os.utime(self.source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            return original(req, **kwargs)
        self.server.open = opened
        with self.assertRaises(pan.PanError):
            self.upload()
        self.assertFalse(self.requests("commit_chunked_upload"))

    def test_corrupt_noncontiguous_range_record_stops_before_network_access(self):
        self.upload()
        task = self.task()
        task.update(uploaded_ranges=[[8, 64]], confirmed_offset=8)
        self.store.save(task)
        before = len(self.server.requests)
        with self.assertRaises(pan.PanError) as failure:
            self.manager.resume(task["id"])
        self.assertEqual(failure.exception.code, "transfer_state_invalid")
        self.assertEqual(len(self.server.requests), before)

    def test_parallel_empty_file_is_committed_once_without_a_final_byte_write(self):
        self.source.write_bytes(b"")
        self.upload()
        self.assertEqual(self.server.content["/result.bin"], b"")
        self.assertEqual(len(self.requests("chunked_upload")), 1)
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_parallel_multipart_fallback_uses_the_same_managed_strategy(self):
        self.server.multipart_413 = True
        result = self.manager.upload(self.source, "/result.bin", workers=3, chunk_size=8)
        self.assertEqual(result["upload_workers"], 3)
        self.assertEqual(self.server.content["/result.bin"], self.payload)

    def test_offset_fallback_also_applies_after_automatic_multipart_413(self):
        self.server.multipart_413 = True
        original = self.server.open
        def opened(req, **kwargs):
            response = original(req, **kwargs)
            if req.full_url.split("?", 1)[0].endswith("/chunked_upload") and req.data and threading.current_thread() is not threading.main_thread():
                value = json.loads(response.read())
                response.close()
                value["offset"] += 1
                return Response(value)
            return response
        self.server.open = opened
        result = self.manager.upload(self.source, "/result.bin", workers=3, chunk_size=8)
        self.assertEqual(result["upload_workers"], 1)
        self.assertEqual(self.server.content["/result.bin"], self.payload)
        self.assertEqual(len(self.requests("commit_chunked_upload")), 1)

    def test_resume_with_one_worker_skips_acknowledged_later_ranges(self):
        fingerprint = transfers.fingerprint(self.source)
        task = self.manager._task("upload", str(self.source), "/result.bin", generation=fingerprint["sha256"])
        self.manager.checkpoint(task, fingerprint=fingerprint, total_bytes=64, mode="chunked", workers=3,
                                chunk_size=8, chunk_retries=2, overwrite=False, parents=True, previous=None)
        self.manager._bootstrap(transfers.ManagedPan(self.client, self.manager, task), task)
        self.client._upload_chunk(task["upload_id"], 8, self.payload[8:], 2)
        self.manager.checkpoint(task, uploaded_ranges=[[8, 64]], confirmed_offset=0, status="interrupted")
        self.server.requests.clear()
        result = self.manager.resume(task["id"], workers=1)
        data_chunks = [request for request in self.requests("chunked_upload") if len(request[3]) > 1]
        self.assertEqual([request[2]["offset"] for request in data_chunks], ["0"])
        self.assertEqual(result["upload_workers"], 1)
        self.assertEqual(self.server.content["/result.bin"], self.payload)

    def test_parallel_download_saves_ranges_in_order_and_matches_both_hashes(self):
        self.server.put("/download.bin", self.payload)
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 8):
            result = self.manager.download("/download.bin", target, workers=3)
        self.assertEqual(target.read_bytes(), self.payload)
        self.assertEqual(result["md5"], hashlib.md5(self.payload).hexdigest())
        self.assertEqual(result["sha256"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(result["download_workers"], 3)

    def test_parallel_download_retries_partial_ranges_without_duplicate_data(self):
        self.server.put("/download.bin", self.payload)
        self.server.read_failures[8] = ["partial"]
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 8):
            self.manager.download("/download.bin", target, workers=3)
        self.assertEqual(target.read_bytes(), self.payload)

    def test_failed_parallel_download_retains_only_the_confirmed_prefix(self):
        self.server.put("/download.bin", self.payload)
        self.server.read_failures[8] = ["refuse"]
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 8), self.assertRaises(pan.PanError):
            self.manager.download("/download.bin", target, workers=3)
        task = self.task("download")
        self.assertEqual(task["confirmed_offset"], 8)
        self.assertFalse(target.exists())
        self.assertEqual(Path(task["part"]).read_bytes(), self.payload[:8])
        with patch("transfers.RANGE_BYTES", 8):
            self.manager.resume(task["id"])
        self.assertEqual(target.read_bytes(), self.payload)

    def test_transient_parallel_read_exhaustion_continues_sequentially_from_prefix(self):
        self.server.put("/download.bin", self.payload)
        self.server.read_failures[8] = ["partial"] * 3
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 8):
            result = self.manager.download("/download.bin", target, workers=3)
        self.assertEqual(result["download_workers"], 1)
        self.assertEqual(target.read_bytes(), self.payload)

    def test_parallel_download_cancellation_never_publishes_a_local_file(self):
        self.server.put("/download.bin", self.payload)
        target = self.directory / "download.bin"
        def progress(event):
            if event["phase"] == "download" and event["bytes"]:
                self.store.cancel(event["task_id"], self.manager.account)
        self.manager.progress = progress
        with patch("transfers.RANGE_BYTES", 8), self.assertRaises(pan.PanError) as failure:
            self.manager.download("/download.bin", target, workers=3)
        self.assertEqual(failure.exception.code, "transfer_cancelled")
        self.assertFalse(target.exists())

    def test_parallel_verification_reads_the_fixed_old_version_after_overwrite(self):
        metadata = self.server.put("/verify.bin", self.payload, locator=True)
        original, changed = self.server.open, False
        def opened(req, **kwargs):
            nonlocal changed
            if req.method == "GET" and "/files/" in req.full_url and not changed:
                changed = True
                self.server.put("/verify.bin", b"x" * 64, locator=True)
            return original(req, **kwargs)
        self.server.open = opened
        with patch("pan.VERIFY_RANGE_SIZE", 8):
            result = self.client._verify_download("/verify.bin", 64, hashlib.md5(self.payload).hexdigest(),
                                                 metadata["version"], meta_id=metadata["id"], workers=3)
        self.assertEqual(result["verified_sha256"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(result["verification_workers"], 3)
        self.assertTrue(all(request[2]["version"] == str(metadata["version"]) for request in self.server.requests if "/files/" in request[1]))

    def test_parallel_verification_corruption_is_a_failure_and_never_a_write_retry(self):
        metadata = self.server.put("/verify.bin", self.payload, locator=True)
        self.server.corrupt_read = True
        with patch("pan.VERIFY_RANGE_SIZE", 8), self.assertRaises(pan.PanError):
            self.client._verify_download("/verify.bin", 64, hashlib.md5(self.payload).hexdigest(),
                                        metadata["version"], meta_id=metadata["id"], workers=3)
        self.assertTrue(all(request[0] == "GET" for request in self.server.requests))

    def test_parallel_verification_retry_exhaustion_uses_sequential_reads_only(self):
        metadata = self.server.put("/verify.bin", self.payload, locator=True)
        self.server.read_failures[8] = ["partial"] * 3
        with patch("pan.VERIFY_RANGE_SIZE", 8):
            result = self.client._verify_download("/verify.bin", 64, hashlib.md5(self.payload).hexdigest(),
                                                 metadata["version"], meta_id=metadata["id"], workers=3)
        self.assertEqual(result["verification_workers"], 1)
        self.assertEqual(result["verified_sha256"], hashlib.sha256(self.payload).hexdigest())

    def test_progress_reports_actual_verify_workers_after_read_fallback(self):
        original_put = self.server.put
        self.server.put = lambda path, payload, **kwargs: original_put(path, payload, locator=True)
        self.server.read_failures[8] = ["partial"] * 3
        events = []
        self.manager.progress = events.append
        with patch("pan.VERIFY_RANGE_SIZE", 8):
            result = self.upload()
        self.assertEqual(result["verification_workers"], 1)
        self.assertEqual([event for event in events if event["phase"] == "verify"][-1]["workers"], 1)

    def test_parallel_authentication_refusals_renew_the_session_only_once(self):
        self.server.put("/download.bin", self.payload)
        original, barrier = self.server.open, threading.Barrier(3)
        refresh = Mock(return_value=pan.Session("fixture-new-token", SESSION.root_id, SESSION.user_id))
        self.client.refresh = refresh
        def opened(req, **kwargs):
            if req.method == "GET" and "/files/" in req.full_url and query(req)["token"] == SESSION.token:
                barrier.wait(timeout=2)
                raise self.server.http_error(req, 401)
            return original(req, **kwargs)
        self.server.open = opened
        target = self.directory / "download.bin"
        with patch("transfers.RANGE_BYTES", 8):
            self.manager.download("/download.bin", target, workers=3)
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual(target.read_bytes(), self.payload)
        self.assertEqual(self.client.session.token, "fixture-new-token")

    def test_invalid_worker_counts_stop_cli_before_any_network_request(self):
        for command in (["upload", str(self.source), "/bad.bin"], ["download", "/bad.bin", "--output", str(self.directory / "bad.bin")],
                        ["verify", "/bad.bin"], ["resume", "0" * 32]):
            with self.subTest(command=command), self.assertRaises(pan.PanError):
                pan.dispatch(pan.build_parser().parse_args(command + ["--workers", str(parallel_io.MAX_WORKERS + 1)]), self.client)
        self.assertFalse(self.server.requests)

    def test_cli_worker_options_are_used_for_upload_download_and_verification(self):
        self.client.transfers = lambda **kwargs: self.manager
        with patch("transfers.RANGE_BYTES", 8), patch("pan.VERIFY_RANGE_SIZE", 8):
            result = pan.dispatch(pan.build_parser().parse_args(["upload", str(self.source), "/cli.bin", "--upload-mode", "chunked", "--workers", "3"]), self.client)
            self.assertEqual(result["upload_workers"], 3)
            target = self.directory / "cli.bin"
            result = pan.dispatch(pan.build_parser().parse_args(["download-id", self.server.entries["/cli.bin"]["id"], "--output", str(target), "--workers", "3"]), self.client)
            self.assertEqual(result["download_workers"], 3)
            result = pan.dispatch(pan.build_parser().parse_args(["verify", "/cli.bin", "--source", str(self.source), "--workers", "3"]), self.client)
            self.assertEqual(result["verification_workers"], 3)

    def test_automatic_large_file_strategy_uses_parallel_upload_and_download(self):
        with patch("parallel_io.PARALLEL_MIN_BYTES", 1), patch("transfers.RANGE_BYTES", 8):
            result = self.manager.upload(self.source, "/automatic.bin", mode="chunked", chunk_size=8)
            self.assertEqual(result["upload_workers"], 16)
            result = self.manager.download("/automatic.bin", self.directory / "automatic.bin")
            self.assertEqual(result["download_workers"], 4)

    def test_automatic_upload_balances_smaller_blocks_and_caps_verification_separately(self):
        self.install_locator_commits()
        self.client.transfers = lambda **kwargs: self.manager
        for workers, threshold, huge in ((16, 128, 256), (64, 64, 128), (128, 64, 64)):
            with self.subTest(workers=workers), patch("parallel_io.PARALLEL_MIN_BYTES", 1), \
                 patch("parallel_io.MEDIUM_UPLOAD_MIN_BYTES", threshold), \
                 patch("parallel_io.HUGE_UPLOAD_MIN_BYTES", huge), \
                 patch("parallel_io.MANY_READ_MIN_BYTES", 32), patch("transfers.PARALLEL_UPLOAD_CHUNK_BYTES", 8), \
                 patch("transfers.RANGE_BYTES", 8), patch("pan.VERIFY_RANGE_SIZE", 8):
                path = "/automatic-" + str(workers) + ".bin"
                result = pan.dispatch(pan.build_parser().parse_args(["upload", str(self.source), path, "--upload-mode", "chunked"]), self.client)
                self.assertEqual(result["upload_workers"], workers)
                self.assertEqual(result["verification_workers"], 8)
                self.assertEqual(self.store.load(result["task_id"])["chunk_size"], 8)
                self.assertEqual(self.server.content[path], self.payload)
                target = self.directory / (str(workers) + ".bin")
                downloaded = self.manager.download(path, target)
                self.assertEqual(downloaded["download_workers"], 8)
                self.assertEqual(target.read_bytes(), self.payload)

    def test_explicit_upload_block_size_is_preserved_while_read_workers_stay_bounded(self):
        self.install_locator_commits()
        with patch("pan.VERIFY_RANGE_SIZE", 8):
            result = self.manager.upload(self.source, "/explicit.bin", mode="chunked", workers=32, chunk_size=16)
        self.assertEqual(result["upload_workers"], 32)
        self.assertEqual(result["verification_workers"], 8)
        self.assertEqual(self.store.load(result["task_id"])["chunk_size"], 16)
        self.assertEqual(self.server.content["/explicit.bin"], self.payload)

    def test_automatic_block_size_is_saved_and_preserved_when_resuming_with_one_worker(self):
        cancelled = False
        def cancel(event):
            nonlocal cancelled
            if event["phase"] == "chunk" and event["bytes"] and not cancelled:
                cancelled = True
                self.store.cancel(event["task_id"], self.manager.account)
        self.manager.progress = cancel
        with patch("parallel_io.PARALLEL_MIN_BYTES", 1), patch("parallel_io.MEDIUM_UPLOAD_MIN_BYTES", 64), \
             patch("transfers.PARALLEL_UPLOAD_CHUNK_BYTES", 8), self.assertRaises(pan.PanError) as failure:
            self.manager.upload(self.source, "/auto-resume.bin", mode="chunked")
        task = self.store.load(failure.exception.details["task_id"])
        self.assertEqual(task["chunk_size"], 8)
        self.assertEqual(task["workers"], 64)
        self.manager.progress = None
        result = self.manager.resume(task["id"], workers=1)
        self.assertEqual(result["upload_workers"], 1)
        self.assertEqual(self.store.load(task["id"])["chunk_size"], 8)
        self.assertEqual(self.server.content["/auto-resume.bin"], self.payload)
        final = self.requests("chunked_upload")[-1]
        self.assertEqual(final[2]["offset"], str(len(self.payload) - 1))
        self.assertEqual(final[3], self.payload[-1:])


class ParallelQueueTests(unittest.TestCase):
    def test_automatic_worker_thresholds_preserve_explicit_settings(self):
        mib = 1024 * 1024
        for size, upload, read in ((0, 1, 1), (128 * mib - 1, 1, 1), (128 * mib, 16, 4),
                                   (256 * mib - 1, 16, 4), (256 * mib, 64, 8),
                                   (1024 * mib, 64, 8), (2048 * mib - 1, 64, 8), (2048 * mib, 128, 8)):
            with self.subTest(size=size):
                self.assertEqual(parallel_io.select_workers(None, size, direction="upload"), upload)
                self.assertEqual(parallel_io.select_workers(None, size), read)
                self.assertEqual(parallel_io.select_workers(3, size, direction="upload"), 3)

    def test_queue_does_not_eagerly_read_all_jobs_and_closes_unconsumed_results(self):
        created, files = [], []
        def jobs():
            for number in range(1000):
                created.append(number)
                yield number
        def execute(job, check_stop):
            check_stop()
            result = io.BytesIO(bytes([job]))
            files.append(result)
            return result
        with closing(parallel_io.parallel_jobs(jobs(), 2, execute)) as results:
            job, result = next(results)
            self.assertEqual(job, 0)
            self.assertEqual(result.read(), b"\0")
            self.assertLessEqual(len(created), 3)
        self.assertTrue(all(result.closed for result in files))

    def test_worker_failure_closes_completed_file_results(self):
        files = []
        def execute(job, check_stop):
            check_stop()
            if job == 1:
                raise OSError("fixture read error")
            result = io.BytesIO(b"fixture")
            files.append(result)
            return result
        with self.assertRaises(OSError):
            with closing(parallel_io.parallel_jobs(range(8), 3, execute)) as results:
                for _, result in results:
                    with result:
                        result.read()
        self.assertTrue(all(result.closed for result in files))

    def test_expansion_failure_stops_workers_and_closes_file_results(self):
        files = []
        def execute(job, check_stop):
            check_stop()
            result = io.BytesIO(b"fixture")
            files.append(result)
            return result
        def expand(job, result):
            raise ValueError("fixture expansion failed")
        with self.assertRaisesRegex(ValueError, "expansion failed"):
            with closing(parallel_io.parallel_jobs(range(8), 3, execute, ordered=False, expand=expand)) as results:
                list(results)
        self.assertTrue(all(result.closed for result in files))


class KeepAliveTests(unittest.TestCase):
    def setUp(self):
        self.requests, self.barrier = [], threading.Barrier(3)
        collected, barrier = self.requests, self.barrier
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args):
                pass
            def do_GET(self):
                self.respond()
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.respond()
            def respond(self):
                collected.append((self.command, self.path, self.client_address[1], dict(self.headers)))
                if self.path == "/uncertain":
                    self.close_connection = True
                    return
                if self.path == "/parallel":
                    barrier.wait(timeout=2)
                self.send_response(302 if self.path == "/redirect" else 200)
                if self.path == "/redirect":
                    self.send_header("Location", "http://other.invalid/private")
                body = b"payload"
                self.send_header("Content-Length", "99" if self.path == "/partial" else str(len(body)))
                if self.path in {"/close", "/partial"}:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
        class QuietServer(ThreadingHTTPServer):
            daemon_threads = True
            def handle_error(self, *args):
                pass
        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = "http://127.0.0.1:" + str(self.server.server_port)
        self.opener = transport.create_opener(pan.SameOriginRedirect(), request.ProxyHandler({}))

    def tearDown(self):
        self.opener.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def get(self, path="/ok"):
        with self.opener.open(self.origin + path, timeout=2) as response:
            return response.read()

    def test_fully_consumed_responses_reuse_the_same_tcp_connection(self):
        self.assertEqual(self.get(), b"payload")
        self.assertEqual(self.get(), b"payload")
        self.assertEqual(self.requests[0][2], self.requests[1][2])
        self.assertEqual(self.opener.stats["connections_created"], 1)
        self.assertEqual(self.opener.stats["connections_reused"], 1)

    def test_partially_consumed_response_is_closed_instead_of_reused(self):
        response = self.opener.open(self.origin + "/ok", timeout=2)
        self.assertEqual(response.read(3), b"pay")
        response.close()
        self.assertEqual(self.get(), b"payload")
        self.assertNotEqual(self.requests[0][2], self.requests[1][2])

    def test_incomplete_response_drops_the_socket_and_preserves_the_read_error(self):
        with self.assertRaises(http.client.IncompleteRead):
            self.get("/partial")
        self.assertEqual(self.get(), b"payload")
        self.assertEqual(self.opener.stats["connections_created"], 2)

    def test_server_connection_close_is_respected(self):
        self.assertEqual(self.get("/close"), b"payload")
        self.assertEqual(self.get(), b"payload")
        self.assertEqual(self.opener.stats["connections_created"], 2)

    def test_new_writes_use_a_fresh_socket_even_when_an_idle_socket_exists(self):
        self.get()
        with self.opener.open(request.Request(self.origin + "/new-write", data=b"fixture", method="POST"), timeout=2) as response:
            self.assertEqual(response.read(), b"payload")
        self.assertNotEqual(self.requests[0][2], self.requests[1][2])

    def test_known_upload_session_can_reuse_a_drained_socket(self):
        self.get()
        with self.opener.open(request.Request(self.origin + "/v1/chunked_upload?upload_id=known&offset=0", data=b"fixture", method="POST"), timeout=2) as response:
            self.assertEqual(response.read(), b"payload")
        self.assertEqual(self.requests[0][2], self.requests[1][2])

    def test_uncertain_post_is_never_implicitly_replayed_by_the_transport(self):
        with self.assertRaises(http.client.RemoteDisconnected):
            self.opener.open(request.Request(self.origin + "/uncertain", data=b"fixture", method="POST"), timeout=2)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.get(), b"payload")

    def test_concurrent_reads_use_exclusive_connections_and_bound_idle_sockets(self):
        self.opener.pool.max_idle = 2
        with ThreadPoolExecutor(max_workers=3) as executor:
            self.assertEqual(list(executor.map(lambda _: self.get("/parallel"), range(3))), [b"payload"] * 3)
        self.assertEqual(len({entry[2] for entry in self.requests}), 3)
        self.assertLessEqual(self.opener.stats["idle_connections"], 2)
        self.assertEqual(self.get(), b"payload")
        self.assertEqual(self.opener.stats["connections_created"], 3)

    def test_cross_origin_redirect_remains_blocked(self):
        with patch("pan.ORIGIN", self.origin), self.assertRaises(pan.PanError):
            self.get("/redirect")
        self.assertEqual(len(self.requests), 1)

    def test_expired_idle_socket_is_discarded_before_a_new_request(self):
        self.get()
        self.opener.pool.idle_seconds = 0
        self.get()
        self.assertEqual(self.opener.stats["connections_created"], 2)

    def test_proxy_authentication_is_used_only_for_the_https_tunnel(self):
        created = []
        class Connection:
            def __init__(self, host, **kwargs):
                self.host, self.headers, self.tunnel = host, None, None
                created.append(self)
            def set_tunnel(self, host, headers):
                self.tunnel = host, headers
            def request(self, method, selector, data, headers, **kwargs):
                self.headers = headers
            def getresponse(self):
                class EmptyResponse:
                    reason, will_close, length = "OK", True, 0
                    def close(self):
                        pass
                return EmptyResponse()
            def close(self):
                pass
        req = request.Request("https://origin.invalid/resource", headers={"Proxy-Authorization": "fixture-proxy-token"})
        req.set_proxy("proxy.invalid:8080", "https")
        req.timeout = 2
        pool = transport.ConnectionPool()
        with pool.open(Connection, req):
            pass
        self.assertEqual(created[0].host, "proxy.invalid:8080")
        self.assertEqual(created[0].tunnel, ("origin.invalid", {"Proxy-Authorization": "fixture-proxy-token"}))
        self.assertNotIn("Proxy-Authorization", created[0].headers)
        pool.close()


class TLSContextTests(unittest.TestCase):
    def test_default_pool_retains_a_full_transfer_burst_for_the_next_batch(self):
        class Connection:
            closed = False
            def close(self):
                self.closed = True
        pool = transport.ConnectionPool()
        connections = [pool.acquire("fixture", Connection, reuse=False) for _ in range(parallel_io.MAX_WORKERS)]
        for connection in connections:
            pool.release("fixture", connection, True)
        reused = [pool.acquire("fixture", Connection, reuse=True) for _ in connections]
        self.assertEqual({id(c) for c in reused}, {id(c) for c in connections})
        self.assertEqual(pool.stats["connections_created"], len(connections))
        self.assertEqual(pool.stats["connections_reused"], len(connections))
        for connection in reused:
            pool.release("fixture", connection, True)
        pool.close()
        self.assertTrue(all(connection.closed for connection in connections))

    def test_fresh_connections_share_a_context_that_requires_certificate_and_hostname_validation(self):
        pool = transport.ConnectionPool()
        handler = transport.KeepAliveHTTPSHandler(pool)
        requests = [request.Request("https://origin.invalid/first", data=b"first"),
                    request.Request("https://origin.invalid/second", data=b"second")]
        with patch.object(pool, "open") as opened:
            for item in requests:
                handler.https_open(item)
        contexts = [call.kwargs["context"] for call in opened.call_args_list]
        self.assertIs(contexts[0], contexts[1])
        self.assertEqual(contexts[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(contexts[0].check_hostname)
        pool.close()

    def test_certificate_failure_closes_the_connection_without_replaying_the_request(self):
        connections = []
        class Connection:
            def __init__(self, host, **kwargs):
                self.closed, self.requests = False, 0
                connections.append(self)
            def request(self, *args, **kwargs):
                self.requests += 1
                raise ssl.SSLCertVerificationError("untrusted certificate")
            def close(self):
                self.closed = True
        pool = transport.ConnectionPool()
        handler = transport.KeepAliveHTTPSHandler(pool)
        item = request.Request("https://origin.invalid/write", data=b"fixture")
        item.timeout = 2
        with patch("transport.http.client.HTTPSConnection", Connection), self.assertRaises(request.URLError):
            handler.https_open(item)
        self.assertEqual(len(connections), 1)
        self.assertEqual(connections[0].requests, 1)
        self.assertTrue(connections[0].closed)
        self.assertEqual(pool.stats["idle_connections"], 0)
        pool.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
