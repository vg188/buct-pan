#!/usr/bin/env python3
"""Offline contract tests; no university account, browser login or remote writes."""

import _bootstrap
import contextlib
from email.parser import BytesParser
from email import policy
import io
import json
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch
from urllib import error, parse

import pan

TOKEN = "fixture-secret-never-real"
SESSION = pan.Session(TOKEN, "fixture-root", "fixture-user")


class Response:
    def __init__(self, value=None, *, raw=None, length=None):
        self.buffer = io.BytesIO(raw if raw is not None else json.dumps(value).encode())
        self.headers = {} if length is None else {"Content-Length": str(length)}
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return self.buffer.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.buffer.close()


class Opener:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def open(self, req, **kwargs):
        self.requests.append(req)
        if not self.replies:
            raise AssertionError("Unexpected extra HTTP request")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, Response) else Response(reply)


def http_error(status, payload):
    return error.HTTPError("https://example.invalid/?token=" + TOKEN, status, "fixture", {},
                           io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode()))


class UploadServer(pan.Pan):
    def __init__(self, *, existing=False, bad_offset=False, fail_commit=False):
        super().__init__(SESSION)
        self.existing, self.bad_offset, self.fail_commit = existing, bad_offset, fail_commit
        self.calls, self.received = [], bytearray()

    def meta(self, path):
        if self.existing:
            return {"id": "existing"}
        raise pan.PanError("fixture missing", status=404)

    def api(self, method, route, params=(), data=None):
        self.calls.append((method, route, dict(params), data))
        if route == "/chunked_upload":
            self.received.extend(data)
            offset = len(self.received) + (1 if self.bad_offset else 0)
            return {"id": "fixture-upload", "offset": offset}
        if route == "/fileops/commit_chunked_upload":
            if self.fail_commit:
                raise pan.PanError("fixture connection interrupted")
            return {"id": "fixture-meta", "size": {"bytes": len(self.received)},
                    "md5": pan.hashlib.md5(self.received).hexdigest()}
        raise AssertionError("Unexpected write endpoint")


class TransportTests(unittest.TestCase):
    def test_query_preserves_unicode_reserved_characters(self):
        opener = Opener({"id": "fixture-meta"})
        client = pan.Pan(SESSION, opener=opener)
        path = "/中文 #?/带空格.txt"
        client.meta(path)
        url = parse.urlsplit(opener.requests[0].full_url)
        query = parse.parse_qs(url.query)
        self.assertEqual(query["path"], [path])
        self.assertEqual(query["token"], [TOKEN])
        self.assertEqual(opener.requests[0].method, "POST")
        self.assertEqual(query["list"], ["false"])

    def test_html_404_is_a_resource_error(self):
        client = pan.Pan(SESSION, opener=Opener(http_error(404, b"Sorry, Page Not Found")))
        with self.assertRaises(pan.PanError) as caught:
            client.meta("/missing")
        self.assertEqual(caught.exception.status, 404)
        self.assertIn("资源", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_http_auth_refusal_replays_only_denied_request(self):
        opener = Opener(http_error(401, {"code": 4010000}), {"id": "fixture-root"})
        new = pan.Session("fixture-new-secret", SESSION.root_id, SESSION.user_id)
        refresh = MagicMock(return_value=new)
        client = pan.Pan(SESSION, opener=opener, refresh=refresh)
        self.assertEqual(client.space()["id"], "fixture-root")
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(parse.parse_qs(parse.urlsplit(opener.requests[1].full_url).query)["token"], [new.token])

    def test_second_401_stops(self):
        opener = Opener(http_error(401, {}), http_error(401, {}))
        refresh = MagicMock(return_value=SESSION)
        with self.assertRaises(pan.AuthRequired):
            pan.Pan(SESSION, opener=opener, refresh=refresh).space()
        self.assertEqual(len(opener.requests), 2)
        self.assertEqual(refresh.call_count, 1)

    def test_json_auth_error_inside_http_200(self):
        opener = Opener({"status": 401, "code": 4010000}, {"id": "fixture-root"})
        refresh = MagicMock(return_value=SESSION)
        self.assertEqual(pan.Pan(SESSION, opener=opener, refresh=refresh).space()["id"], "fixture-root")
        self.assertEqual(refresh.call_count, 1)

    def test_changed_account_stops_before_replay(self):
        opener = Opener(http_error(401, {}))
        refresh = MagicMock(return_value=pan.Session("new-fixture-token", "another-root", "another-user"))
        with self.assertRaisesRegex(pan.PanError, "账号"):
            pan.Pan(SESSION, opener=opener, refresh=refresh).mkdir("/folder")
        self.assertEqual(len(opener.requests), 1)

    def test_uncertain_network_failure_is_not_retried(self):
        opener = Opener(error.URLError("interrupted token=" + TOKEN))
        refresh = MagicMock()
        with self.assertRaises(pan.PanError) as caught:
            pan.Pan(SESSION, opener=opener, refresh=refresh).mkdir("/folder")
        self.assertEqual(len(opener.requests), 1)
        refresh.assert_not_called()
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_error_message_embedded_secret_is_redacted(self):
        client = pan.Pan(SESSION, opener=Opener(http_error(400, {"message": "bad " + TOKEN})))
        with self.assertRaises(pan.PanError) as caught:
            client.space()
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_share_error_does_not_echo_request_password(self):
        password = "fixture-private-share-password"
        client = pan.Pan(SESSION, opener=Opener(http_error(400, {"message": "bad password " + password})))
        with self.assertRaises(pan.PanError) as caught:
            client.api("POST", "/fixture", {"password": password})
        self.assertNotIn(password, str(caught.exception))

    def test_cross_origin_redirect_is_blocked(self):
        with self.assertRaises(pan.PanError):
            pan.SameOriginRedirect().redirect_request(None, None, 302, "fixture", {}, "https://example.invalid/")

    def test_full_pagination_does_not_stop_on_short_intermediate_page(self):
        fetch = MagicMock(side_effect=[
            {"total": 3, "offset": 0, "entries": [{"id": "1"}]},
            {"total": 3, "offset": 1, "entries": [{"id": "2"}, {"id": "3"}]},
        ])
        result = pan.Pan(SESSION).paged(fetch, limit=2, all_pages=True)
        self.assertEqual(len(result["entries"]), 3)
        self.assertEqual(fetch.call_args_list[1].args, (1, 2))

    def test_repeated_page_stops(self):
        fetch = MagicMock(return_value={"total": 3, "entries": [{"id": "1"}]})
        with self.assertRaises(pan.PanError):
            pan.Pan(SESSION).paged(fetch, all_pages=True)
        self.assertEqual(fetch.call_count, 2)

    def test_find_reports_truncation(self):
        client = pan.Pan(SESSION)
        client.ls = MagicMock(return_value={"total": 1, "entries": [{"name": "child", "path": "/child", "is_dir": True}]})
        result = client.find("nothing", max_folders=1)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["searched_folders"], 1)


class FileTests(unittest.TestCase):
    def test_multichunk_upload_uses_returned_id_and_offsets(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "input.bin"
            local.write_bytes(b"abcdef")
            server = UploadServer()
            server.upload(local, "/中文/a.bin", chunk_size=2, parents=True, mode="chunked")
        chunks = [item for item in server.calls if item[1] == "/chunked_upload"]
        self.assertEqual([item[2]["offset"] for item in chunks], [0, 2, 4])
        self.assertEqual([item[3] for item in chunks], [b"ab", b"cd", b"ef"])
        self.assertEqual(chunks[0][2]["upload_id"], None)
        self.assertEqual(chunks[1][2]["upload_id"], "fixture-upload")
        self.assertTrue(server.calls[-1][2]["parents"])
        self.assertIsNone(server.calls[-1][2]["overwrite"])

    def test_empty_file_establishes_session_before_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "empty.bin"
            local.write_bytes(b"")
            server = UploadServer()
            server.upload(local, "/empty.bin", mode="chunked")
        self.assertEqual([item[1] for item in server.calls], ["/chunked_upload", "/fileops/commit_chunked_upload"])
        self.assertEqual(server.calls[0][3], b"")

    def test_wrong_offset_prevents_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "a.bin"
            local.write_bytes(b"abcdef")
            server = UploadServer(bad_offset=True)
            with self.assertRaises(pan.PanError) as caught:
                server.upload(local, "/a.bin", chunk_size=2, mode="chunked")
        self.assertEqual(len(server.calls), 1)
        self.assertEqual(caught.exception.details["phase"], "chunk")

    def test_existing_remote_file_is_protected(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "a.bin"
            local.write_bytes(b"abc")
            server = UploadServer(existing=True)
            with self.assertRaises(pan.PanError):
                server.upload(local, "/a.bin", mode="chunked")
        self.assertEqual(server.calls, [])

    def test_ambiguous_commit_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "a.bin"
            local.write_bytes(b"abc")
            server = UploadServer(fail_commit=True)
            with self.assertRaises(pan.PanError) as caught:
                server.upload(local, "/a.bin", mode="chunked")
        self.assertEqual(sum(item[1] == "/fileops/commit_chunked_upload" for item in server.calls), 1)
        self.assertEqual(caught.exception.details["confirmed_offset"], 3)
        self.assertEqual(caught.exception.details["phase"], "commit")
        self.assertTrue(caught.exception.details["result_uncertain"])

    def test_download_encodes_path_once_and_preserves_slice(self):
        response = Response(raw=b"slice", length=5)
        opener = Opener(response)
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output.bin"
            result = pan.Pan(SESSION, opener=opener).download("/中文 #?/a.txt", output, offset=5, nbytes=5)
            self.assertEqual(output.read_bytes(), b"slice")
            self.assertEqual(result["bytes"], 5)
        url = parse.urlsplit(opener.requests[0].full_url)
        self.assertEqual(parse.unquote(url.path), "/v1/roots/fixture-root/files/p/中文 #?/a.txt")
        self.assertEqual(parse.parse_qs(url.query)["bytes"], ["5"])
        self.assertTrue(all(0 < n <= 1024 * 1024 for n in response.read_sizes))

    def test_existing_local_file_is_protected_before_request(self):
        opener = Opener()
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output.bin"
            output.write_bytes(b"original")
            with self.assertRaises(pan.PanError):
                pan.Pan(SESSION, opener=opener).download("/a", output)
            self.assertEqual(output.read_bytes(), b"original")
        self.assertEqual(opener.requests, [])

    def test_incomplete_download_never_replaces_original(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output.bin"
            output.write_bytes(b"original")
            client = pan.Pan(SESSION, opener=Opener(Response(raw=b"short", length=20)))
            with self.assertRaises(pan.PanError):
                client.download("/a", output, overwrite=True)
            self.assertEqual(output.read_bytes(), b"original")
            self.assertEqual(list(Path(folder).glob("*.part")), [])

    def test_raw_stream_retries_a_partial_response_without_appending_failed_bytes(self):
        class Interrupted(Response):
            def read(self, size=-1):
                if self.buffer.tell():
                    raise ConnectionResetError("fixture")
                return super().read(min(size, 2))
        opener = Opener(Interrupted(raw=b"abcdef", length=6), Response(raw=b"abcdef", length=6))
        with tempfile.TemporaryDirectory() as folder, patch("pan.time.sleep"):
            output = Path(folder) / "output.bin"
            output.write_bytes(b"original")
            result = pan.Pan(SESSION, opener=opener).save_stream("/fixture", output, overwrite=True)
            self.assertEqual(output.read_bytes(), b"abcdef")
            self.assertEqual(result["bytes"], 6)
        self.assertEqual(len(opener.requests), 2)

    def test_raw_stream_explicit_refusal_is_not_retried(self):
        opener = Opener(http_error(403, {"message": "fixture"}))
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output.bin"
            output.write_bytes(b"original")
            with self.assertRaises(pan.PanError):
                pan.Pan(SESSION, opener=opener).save_stream("/fixture", output, overwrite=True)
            self.assertEqual(output.read_bytes(), b"original")
        self.assertEqual(len(opener.requests), 1)

    def test_zip_uses_fixed_route_and_repeated_meta_id(self):
        opener = Opener(Response(raw=b"fixture zip", length=11))
        with tempfile.TemporaryDirectory() as folder:
            output = str(Path(folder) / "files.zip")
            args = pan.build_parser().parse_args(["zip", "--meta-id", "one", "--meta-id", "two", "--output", output])
            pan.dispatch(args, pan.Pan(SESSION, opener=opener))
        url = parse.urlsplit(opener.requests[0].full_url)
        self.assertEqual(url.path, "/v1/roots/fixture-root/files/zip_download")
        self.assertEqual(parse.parse_qs(url.query)["meta_id"], ["one", "two"])

    def test_share_expiry_and_public_url_never_include_account_token(self):
        opener = Opener({"id": "fixture-share", "url": "http://10.10.95.8/share?id=fixture-share", "password": "fixture-share-pass",
                         "created_at": {"millis": 1000000}, "expires_at": {"millis": 1060000}})
        client = pan.Pan(SESSION, opener=opener)
        client.meta = MagicMock(return_value={"id": "fixture-meta"})
        with patch("pan.time.time", return_value=1000):
            result = client.share("/a", ttl_seconds=60, password="fixture-share-pass")
        query = parse.parse_qs(parse.urlsplit(opener.requests[0].full_url).query)
        self.assertEqual(query["timeout"], ["60s"])
        self.assertNotIn("expires_at_millis", query)
        self.assertEqual(result["url"], "https://pan.buct.edu.cn/#/share?id=fixture-share")
        self.assertEqual(result["password"], "[REDACTED]")
        self.assertNotIn(TOKEN, json.dumps(result))

    def test_share_password_matching_domain_does_not_corrupt_link(self):
        now = int(pan.time.time() * 1000)
        opener = Opener({"id": "fixture-share", "url": "http://10.10.95.8/share?id=fixture-share", "password": "pan",
                         "created_at": {"millis": now}, "expires_at": {"millis": now + 3600000}})
        client = pan.Pan(SESSION, opener=opener)
        client.meta = MagicMock(return_value={"id": "fixture-meta"})
        result = client.share("/a", password="pan")
        self.assertEqual(result["url"], "https://pan.buct.edu.cn/#/share?id=fixture-share")
        self.assertEqual(result["password"], "[REDACTED]")

    def test_root_mutations_and_parent_traversal_are_rejected(self):
        for value in ("/", "///", "/dir/../a", "relative"):
            with self.subTest(value=value), self.assertRaises(pan.PanError):
                pan.remote_path(value, allow_root=False)
        for value in (".", ".."):
            with self.subTest(identifier=value), self.assertRaises(pan.PanError):
                pan.identifier(value)


class GroupTests(unittest.TestCase):
    def client(self, entries, opener=None):
        client = pan.Pan(SESSION, opener=opener)
        client.groups = MagicMock(return_value={"total": len(entries), "entries": entries})
        return client

    def test_group_name_selects_its_root(self):
        client = self.client([{"name": "项目资料", "id": "group-id", "root_id": "group-root"}])
        client.use_group("项目资料")
        self.assertEqual(client.root_id, "group-root")

    def test_group_id_disambiguates_names(self):
        client = self.client([{"name": "同名", "id": "one", "root_id": "root-one"},
                              {"name": "同名", "id": "two", "root_id": "root-two"}])
        client.use_group("two")
        self.assertEqual(client.root_id, "root-two")

    def test_group_root_id_selects_joined_group(self):
        client = self.client([{"name": "项目资料", "id": "group-id", "root_id": "group-root"}])
        client.use_group("group-root")
        self.assertEqual(client.root_id, "group-root")

    def test_unknown_group_keeps_personal_root(self):
        client = self.client([{"name": "项目资料", "id": "group-id", "root_id": "group-root"}])
        with self.assertRaises(pan.PanError):
            client.use_group("other")
        self.assertEqual(client.root_id, SESSION.root_id)

    def test_ambiguous_group_does_not_choose_silently(self):
        client = self.client([{"name": "同名", "id": "one", "root_id": "root-one"},
                              {"name": "同名", "id": "two", "root_id": "root-two"}])
        with self.assertRaises(pan.PanError) as caught:
            client.use_group("同名")
        self.assertEqual(len(caught.exception.details["candidates"]), 2)
        self.assertEqual(client.root_id, SESSION.root_id)

    def test_file_commands_use_selected_group_root(self):
        opener = Opener({"total": 0, "entries": []})
        client = self.client([{"name": "项目资料", "id": "group-id", "root_id": "group-root"}], opener)
        client.use_group("项目资料")
        client.ls("/共享资料")
        query = parse.parse_qs(parse.urlsplit(opener.requests[0].full_url).query)
        self.assertEqual(query["root_id"], ["group-root"])
        self.assertEqual(query["path"], ["/共享资料"])

    def test_group_and_explicit_root_are_mutually_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            pan.build_parser().parse_args(["--root-id", "root", "--group", "group", "space"])

    def test_empty_group_never_dispatches_personal_file_operation(self):
        cache = MagicMock()
        cache.load.return_value = SESSION
        output = io.StringIO()
        with patch("pan.SessionCache", return_value=cache), patch("pan.ensure_session", return_value=SESSION), patch("pan.dispatch") as dispatch, contextlib.redirect_stdout(output):
            self.assertEqual(pan.main(["--group", "", "rm", "/shared.txt"]), 2)
        dispatch.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["error"], "PanError")

    def test_empty_explicit_root_never_falls_back_to_personal_space(self):
        with self.assertRaises(pan.PanError):
            pan.Pan(SESSION, root_id="")


class AuthTests(unittest.TestCase):
    def test_session_representation_hides_token(self):
        self.assertNotIn(TOKEN, repr(SESSION))

    def test_cache_roundtrip_and_windows_encryption(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = pan.SessionCache(Path(folder) / "private")
            cache.save(SESSION)
            self.assertEqual(cache.load(), SESSION)
            if os.name == "nt":
                self.assertNotIn(TOKEN.encode(), cache.path.read_bytes())
            else:
                self.assertEqual(cache.path.stat().st_mode & 0o777, 0o600)
            cache.clear()
            self.assertIsNone(cache.load())

    def test_no_browser_missing_session_does_not_authenticate(self):
        cache = MagicMock()
        cache.load.return_value = None
        with patch("pan.authenticate") as auth, self.assertRaises(pan.AuthRequired):
            pan.ensure_session(cache, no_browser=True)
        auth.assert_not_called()

    def test_expired_cached_session_is_cleared_and_reauthenticated(self):
        cache = MagicMock()
        cache.load.return_value = SESSION
        with patch("pan.Pan.space", side_effect=pan.AuthRequired("expired")), patch("pan.authenticate", return_value=SESSION) as auth:
            self.assertEqual(pan.ensure_session(cache), SESSION)
        cache.clear.assert_called_once()
        auth.assert_called_once()

    def test_browser_navigation_events_are_pumped_before_capture(self):
        try:
            import playwright.sync_api
        except ImportError:
            self.skipTest("Python Playwright not installed")

        class Page:
            url = "https://sidportal.buct.edu.cn/login?service=https%3A%2F%2Fpan.buct.edu.cn"
            pumped = False

            def bring_to_front(self):
                pass

            def wait_for_timeout(self, milliseconds):
                self.pumped = True
                self.url = pan.ORIGIN + "/"

            def evaluate(self, expression):
                return {"token": TOKEN, "rootId": SESSION.root_id, "userId": SESSION.user_id}

        page = Page()
        browser = types.SimpleNamespace(contexts=[types.SimpleNamespace(pages=[page])])
        runtime = types.SimpleNamespace(chromium=MagicMock())
        runtime.chromium.connect_over_cdp.return_value = browser
        manager = MagicMock()
        manager.__enter__.return_value = runtime
        cache = MagicMock()
        with patch("playwright.sync_api.sync_playwright", return_value=manager), patch("pan.browser_endpoint", return_value=pan.DEFAULT_CDP), patch("pan.Pan.space", return_value={}), contextlib.redirect_stderr(io.StringIO()):
            result = pan.authenticate(cache, wait_seconds=5)
        self.assertTrue(page.pumped)
        self.assertEqual(result, SESSION)
        cache.save.assert_called_once_with(SESSION)

    def test_cli_redacts_nested_token_and_credential_url(self):
        cache = MagicMock()
        cache.load.return_value = SESSION
        client = MagicMock()
        client.space.return_value = {"token": TOKEN, "message": TOKEN, "url": "https://pan.buct.edu.cn/?token=" + TOKEN}
        output = io.StringIO()
        with patch("pan.SessionCache", return_value=cache), patch("pan.ensure_session", return_value=SESSION), patch("pan.Pan", return_value=client), contextlib.redirect_stdout(output):
            self.assertEqual(pan.main(["--no-browser", "space"]), 0)
        self.assertNotIn(TOKEN, output.getvalue())

    def test_permanent_delete_requires_explicit_flag(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            pan.build_parser().parse_args(["purge", "fixture-trash"])


class RangeUploadServer(pan.Pan):
    """Model the live server's absolute writes, including a lost response after a partial write."""

    def __init__(self, failures=(), *, fail_offset=2, refusal=None, incomplete_meta=False,
                 network_error="ConnectionResetError", reject_sequence=None):
        super().__init__(SESSION)
        self.failures = list(failures)
        self.fail_offset, self.refusal, self.incomplete_meta = fail_offset, refusal, incomplete_meta
        self.network_error, self.reject_sequence = network_error, reject_sequence
        self.calls, self.received = [], bytearray()

    def meta(self, path):
        raise pan.PanError("fixture missing", status=404)

    def api(self, method, route, params=(), data=None):
        params = dict(params)
        self.calls.append((route, params, data))
        if route == "/chunked_upload":
            offset = params["offset"]
            if self.reject_sequence and self.reject_sequence in data:
                end = offset + len(data) // 2
                if len(self.received) < end:
                    self.received.extend(b"\0" * (end - len(self.received)))
                self.received[offset:end] = data[:len(data) // 2]
                raise pan.PanError("fixture binary range closure", details={"failure_stage": "request",
                                                                           "network_error": "RemoteDisconnected"})
            if offset == self.fail_offset and self.refusal:
                raise pan.PanError("fixture refused", status=self.refusal)
            failure = self.failures.pop(0) if offset == self.fail_offset and self.failures else None
            payload = data[:1] if failure == "partial" else data
            end = offset + len(payload)
            if len(self.received) < end:
                self.received.extend(b"\0" * (end - len(self.received)))
            self.received[offset:end] = payload
            if failure:
                raise pan.PanError("fixture response lost", details={"failure_stage": "response",
                                                                    "network_error": self.network_error})
            return {"id": "fixture-upload", "offset": offset + len(data)}
        if route == "/fileops/commit_chunked_upload":
            if self.incomplete_meta:
                return {"id": "unverified"}
            return {"id": "fixture-meta", "size": {"bytes": len(self.received)},
                    "md5": pan.hashlib.md5(self.received).hexdigest()}
        raise AssertionError("Unexpected endpoint")


class UploadRecoveryTests(unittest.TestCase):
    def test_partial_or_complete_lost_chunk_is_rewritten_at_the_same_offset(self):
        for failure in ("partial", "accepted"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / "input.bin"
                source.write_bytes(b"abcdef")
                server = RangeUploadServer([failure])
                with patch("pan.time.sleep"):
                    result = server.upload(source, "/result.bin", mode="chunked", chunk_size=2)
                chunks = [call for call in server.calls if call[0] == "/chunked_upload"]
                self.assertEqual([call[1]["offset"] for call in chunks], [0, 2, 2, 4])
                self.assertEqual(chunks[1][1], chunks[2][1])
                self.assertEqual(chunks[1][2], chunks[2][2])
                self.assertEqual(server.received, b"abcdef")
                self.assertEqual(result["md5"], pan.hashlib.md5(b"abcdef").hexdigest())
                self.assertEqual(result["chunk_retries_used"], 1)
                self.assertEqual(sum(c[0] == "/fileops/commit_chunked_upload" for c in server.calls), 1)

    def test_exhausted_chunk_retries_stop_without_advancing_or_committing(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.bin"
            source.write_bytes(b"abcdef")
            server = RangeUploadServer(["partial", "accepted", "accepted"], network_error="TimeoutError")
            with patch("pan.time.sleep"), self.assertRaises(pan.PanError) as caught:
                server.upload(source, "/result.bin", mode="chunked", chunk_size=2, chunk_retries=2)
        self.assertEqual([c[1]["offset"] for c in server.calls], [0, 2, 2, 2])
        self.assertEqual(caught.exception.details["confirmed_offset"], 2)
        self.assertEqual(caught.exception.details["chunk_attempt"], 3)
        self.assertTrue(caught.exception.details["chunk_retry_exhausted"])

    def test_first_chunk_with_no_returned_id_is_not_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.bin"
            source.write_bytes(b"abcdef")
            server = RangeUploadServer(["accepted"], fail_offset=0)
            with patch("pan.time.sleep"), self.assertRaises(pan.PanError) as caught:
                server.upload(source, "/result.bin", mode="chunked", chunk_size=2)
        self.assertEqual(len(server.calls), 1)
        self.assertIsNone(caught.exception.details["upload_id"])
        self.assertFalse(caught.exception.details["same_range_retry_safe"])

    def test_explicit_permission_size_or_resource_refusal_is_not_retried(self):
        for status in (400, 403, 404, 413):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / "input.bin"
                source.write_bytes(b"abcdef")
                server = RangeUploadServer(refusal=status)
                with patch("pan.time.sleep"), self.assertRaises(pan.PanError) as caught:
                    server.upload(source, "/result.bin", mode="chunked", chunk_size=2)
                self.assertEqual(caught.exception.status, status)
                self.assertEqual([c[1]["offset"] for c in server.calls], [0, 2])

    def test_retry_limit_zero_keeps_the_stop_on_first_failure_behavior(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.bin"
            source.write_bytes(b"abcdef")
            server = RangeUploadServer(["accepted"])
            with self.assertRaises(pan.PanError):
                server.upload(source, "/result.bin", mode="chunked", chunk_size=2, chunk_retries=0)
        self.assertEqual([c[1]["offset"] for c in server.calls], [0, 2])

    def test_chunk_body_stays_unencoded_with_the_binary_media_type(self):
        payload = b"a+b%25&=\0\xff"
        metadata = {"id": "file", "size": {"bytes": len(payload)}, "md5": pan.hashlib.md5(payload).hexdigest()}
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": len(payload)}, metadata)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.bin"
            source.write_bytes(payload)
            pan.Pan(SESSION, opener=opener).upload(source, "/result.bin", mode="chunked")
        self.assertEqual(opener.requests[1].get_header("Content-type"), "application/octet-stream")
        self.assertEqual(opener.requests[1].data, payload)

    def test_transient_http_refusal_retries_only_the_known_chunk(self):
        payload = b"abcdef"
        metadata = {"id": "file", "size": {"bytes": 6}, "md5": pan.hashlib.md5(payload).hexdigest()}
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 2}, http_error(503, {}),
                        {"id": "upload", "offset": 4}, {"id": "upload", "offset": 6}, metadata)
        with tempfile.TemporaryDirectory() as folder, patch("pan.time.sleep"):
            source = Path(folder) / "input.bin"
            source.write_bytes(payload)
            result = pan.Pan(SESSION, opener=opener).upload(source, "/result.bin", mode="chunked", chunk_size=2)
        self.assertEqual(opener.requests[2].full_url, opener.requests[3].full_url)
        self.assertEqual(opener.requests[2].data, opener.requests[3].data)
        self.assertEqual(result["chunk_retries_used"], 1)

    def test_business_error_code_without_status_is_not_a_success_payload(self):
        opener = Opener({"code": 5000000, "message": "fixture server failure"})
        with self.assertRaises(pan.PanError) as caught:
            pan.Pan(SESSION, opener=opener).api("POST", "/fixture")
        self.assertEqual(caught.exception.status, 500)
        self.assertEqual(caught.exception.code, 5000000)
        self.assertEqual(len(opener.requests), 1)

    def test_video_codec_code_remains_a_success_payload(self):
        client = pan.Pan(SESSION, opener=Opener({"code": "h264"}))
        self.assertEqual(client.api("GET", "/fixture"), {"code": "h264"})

    def test_commit_refusal_without_status_is_not_confirmed_or_replayed(self):
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 3},
                        {"code": 4030501, "message": "fixture insert denied"})
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.bin"
            source.write_bytes(b"abc")
            with self.assertRaises(pan.PanError) as caught:
                pan.Pan(SESSION, opener=opener).upload(source, "/result.bin", mode="chunked")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.details["phase"], "commit")
        self.assertEqual(sum("commit_chunked_upload" in r.full_url for r in opener.requests), 1)

    def test_incomplete_commit_metadata_does_not_confirm_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.bin"
            source.write_bytes(b"abcdef")
            server = RangeUploadServer(incomplete_meta=True)
            with self.assertRaises(pan.PanError) as caught:
                server.upload(source, "/result.bin", mode="chunked")
        self.assertEqual(caught.exception.details["phase"], "committed")
        self.assertTrue(caught.exception.details["result_uncertain"])

    def test_response_reset_reports_the_reason_without_credentials(self):
        class Interrupted(Response):
            def read(self, size=-1):
                raise ConnectionResetError("fixture " + TOKEN)
        opener = Opener(Interrupted())
        with self.assertRaises(pan.PanError) as caught:
            pan.Pan(SESSION, opener=opener).api("POST", "/fixture")
        self.assertEqual(caught.exception.details["network_error"], "ConnectionResetError")
        self.assertNotIn(TOKEN, json.dumps(caught.exception.details))
        self.assertEqual(len(opener.requests), 1)

    def test_gateway_413_preserves_redacted_response_excerpt(self):
        opener = Opener(http_error(413, b"<html>Request Entity Too Large token=" + TOKEN.encode() + b"</html>"))
        refresh = MagicMock()
        with self.assertRaises(pan.PanError) as caught:
            pan.Pan(SESSION, opener=opener, refresh=refresh).api("POST", "/fixture", data=b"a")
        self.assertEqual(caught.exception.status, 413)
        self.assertIn("Request Entity Too Large", caught.exception.details["response_excerpt"])
        self.assertNotIn(TOKEN, json.dumps(caught.exception.details))
        refresh.assert_not_called()

    def test_rejected_binary_range_is_subdivided_without_losing_or_encoding_bytes(self):
        payload = b"abcdeXYfghij"
        with tempfile.TemporaryDirectory() as folder, patch("pan.time.sleep"):
            source = Path(folder) / "input.bin"
            source.write_bytes(payload)
            server = RangeUploadServer(reject_sequence=b"XY")
            result = server.upload(source, "/result.bin", mode="chunked", chunk_size=4)
        self.assertEqual(server.received, payload)
        self.assertEqual(result["md5"], pan.hashlib.md5(payload).hexdigest())
        self.assertEqual(result["chunk_retries_used"], 2)
        self.assertGreater(result["chunk_subdivisions"], 0)
        self.assertTrue(all(c[1]["upload_id"] == "fixture-upload" for c in server.calls[1:] if c[0] == "/chunked_upload"))
        self.assertEqual(sum(c[0] == "/fileops/commit_chunked_upload" for c in server.calls), 1)

    def test_temporary_subrange_failure_retries_the_identical_known_range(self):
        payload = b"abcdefghijklmnop"
        for failure in (error.URLError(TimeoutError("fixture temporary timeout")), http_error(503, {})):
            with self.subTest(failure=type(failure).__name__), patch("pan.time.sleep"):
                closures = [error.URLError(pan.http.client.RemoteDisconnected("fixture closure")) for _ in range(3)]
                replies = [{"id": "known-upload", "offset": offset + 1} for offset in range(len(payload))]
                opener = Opener(*closures, failure, *replies)
                result, used = pan.Pan(SESSION, opener=opener)._upload_chunk("known-upload", 0, payload, 2)
                self.assertEqual(result["offset"], len(payload))
                self.assertEqual(used, 3)
                self.assertEqual([req.data for req in opener.requests[:3]], [payload] * 3)
                self.assertEqual(opener.requests[3].full_url, opener.requests[4].full_url)
                self.assertEqual(opener.requests[3].data, opener.requests[4].data)
                self.assertEqual(opener.requests[3].data, payload[:1])
                self.assertEqual(b"".join(req.data for req in opener.requests[4:]), payload)
                self.assertTrue(all(parse.parse_qs(parse.urlsplit(req.full_url).query)["upload_id"] == ["known-upload"]
                                    for req in opener.requests))

    def test_persistent_subrange_timeout_stops_at_the_configured_retry_limit(self):
        closures = [error.URLError(pan.http.client.RemoteDisconnected("fixture closure")) for _ in range(3)]
        timeouts = [error.URLError(TimeoutError("fixture persistent timeout")) for _ in range(3)]
        opener = Opener(*closures, *timeouts)
        with patch("pan.time.sleep"), self.assertRaises(pan.PanError) as caught:
            pan.Pan(SESSION, opener=opener)._upload_chunk("known-upload", 0, b"abcdefghijklmnop", 2)
        self.assertEqual(len(opener.requests), 6)
        self.assertEqual(caught.exception.details["chunk_attempt"], 3)
        self.assertEqual(caught.exception.details["chunk_retry_limit"], 2)
        self.assertEqual(caught.exception.details["confirmed_offset"], 0)
        self.assertTrue(caught.exception.details["chunk_retry_exhausted"])
        self.assertEqual([req.data for req in opener.requests[3:]], [b"a"] * 3)

    def test_closed_subranges_split_without_repeating_every_rejected_range(self):
        payload, requests = b"0123456789abcdef" * 2, []
        received = bytearray(len(payload))
        def opened(req, **kwargs):
            requests.append(req)
            if len(req.data) > 1:
                raise error.URLError(pan.http.client.RemoteDisconnected("fixture range closure"))
            offset = int(parse.parse_qs(parse.urlsplit(req.full_url).query)["offset"][0])
            received[offset:offset + len(req.data)] = req.data
            return Response({"id": "known-upload", "offset": offset + len(req.data)})
        with patch("pan.time.sleep"):
            result, used = pan.Pan(SESSION, opener=types.SimpleNamespace(open=opened))._upload_chunk(
                "known-upload", 0, payload, 2)
        self.assertEqual(received, payload)
        self.assertEqual(result["offset"], len(payload))
        self.assertEqual(used, 2)
        self.assertEqual(sum(len(req.data) == len(payload) for req in requests), 3)
        self.assertEqual(sum(len(req.data) == 2 for req in requests), 16)
        self.assertEqual(len(requests), 51)

    def test_unrecoverable_byte_stops_with_the_subrange_confirmation_offset(self):
        with tempfile.TemporaryDirectory() as folder, patch("pan.time.sleep"):
            source = Path(folder) / "input.bin"
            source.write_bytes(b"abcdeXfg")
            server = RangeUploadServer(reject_sequence=b"X")
            with self.assertRaises(pan.PanError) as caught:
                server.upload(source, "/result.bin", mode="chunked", chunk_size=4)
        self.assertEqual(caught.exception.details["confirmed_offset"], 5)
        self.assertEqual(caught.exception.details["chunk_offset"], 5)
        self.assertEqual(caught.exception.details["chunk_bytes"], 1)
        self.assertFalse(any(c[0] == "/fileops/commit_chunked_upload" for c in server.calls))

    def test_adaptive_request_budget_stops_before_another_write(self):
        with tempfile.TemporaryDirectory() as folder, patch("pan.time.sleep"), patch("pan.CHUNK_ADAPTIVE_REQUESTS", 5):
            source = Path(folder) / "input.bin"
            source.write_bytes(b"abcdeXYf")
            server = RangeUploadServer(reject_sequence=b"XY")
            with self.assertRaises(pan.PanError) as caught:
                server.upload(source, "/result.bin", mode="chunked", chunk_size=4)
        self.assertEqual(caught.exception.details["failure_stage"], "adaptive_limit")
        self.assertEqual(caught.exception.details["chunk_adaptive_requests"], 5)
        self.assertEqual(caught.exception.details["confirmed_offset"], 6)
        self.assertFalse(any(c[0] == "/fileops/commit_chunked_upload" for c in server.calls))


class MultipartOpener(Opener):
    def __init__(self, *replies):
        super().__init__(*replies)
        self.bodies, self.blocks, self.timeouts = [], [], []

    def open(self, req, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        if isinstance(req.data, pan.MultipartBody):
            blocks = list(req.data)
            self.blocks.append(blocks)
            self.bodies.append(b"".join(blocks))
        return super().open(req, **kwargs)


class MultipartTests(unittest.TestCase):
    def test_auto_upload_streams_mime_with_unicode_target_and_exact_length(self):
        payload = b"abc" * 800000
        metadata = {"id": "new-file", "size": {"bytes": len(payload)}, "md5": pan.hashlib.md5(payload).hexdigest()}
        opener = MultipartOpener(http_error(404, {}), metadata)
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "local.bin"
            local.write_bytes(payload)
            result = pan.Pan(SESSION, opener=opener).upload(local, "/目录/实验 空格#.txt")
        req = opener.requests[1]
        content_type = req.get_header("Content-type")
        message = BytesParser(policy=policy.default).parsebytes(
            ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode() + opener.bodies[0])
        parts = list(message.iter_parts())
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].get_param("name", header="content-disposition"), "file")
        self.assertEqual(parts[0].get_filename(), "实验 空格#.txt")
        self.assertEqual(parts[0].get_payload(decode=True), payload)
        self.assertEqual(int(req.get_header("Content-length")), len(opener.bodies[0]))
        self.assertTrue(all(len(block) <= 1024 * 1024 for block in opener.blocks[0]))
        self.assertIn("text/plain", req.get_header("Accept"))
        self.assertEqual(parse.unquote(parse.urlsplit(req.full_url).path), "/v1/roots/fixture-root/files/p//目录")
        self.assertEqual(result, metadata)

    def test_zero_byte_auto_upload_uses_multipart_not_put(self):
        opener = MultipartOpener(http_error(404, {}), {"id": "empty", "size": {"bytes": 0}, "md5": pan.hashlib.md5(b"").hexdigest()})
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "empty.txt"
            source.write_bytes(b"")
            pan.Pan(SESSION, opener=opener).upload(source, "/empty.txt")
        self.assertEqual([req.method for req in opener.requests], ["POST", "POST"])
        self.assertIsInstance(opener.requests[1].data, pan.MultipartBody)
        self.assertEqual(opener.requests[1].data.sent_bytes, 0)

    def test_multipart_auth_refusal_reopens_complete_source(self):
        payload = b"complete payload"
        opener = MultipartOpener(http_error(404, {}), http_error(401, {"code": 4010000}),
                                 {"id": "new", "size": {"bytes": len(payload)}, "md5": pan.hashlib.md5(payload).hexdigest()})
        refresh = MagicMock(return_value=pan.Session("renewed-fixture", SESSION.root_id, SESSION.user_id))
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.txt"
            source.write_bytes(payload)
            pan.Pan(SESSION, opener=opener, refresh=refresh).upload(source, "/input.txt")
        self.assertEqual(opener.bodies[0], opener.bodies[1])
        self.assertEqual(refresh.call_count, 1)

    def test_transfer_timeouts_are_separate_from_metadata_timeout(self):
        opener = MultipartOpener(http_error(404, {}), {"id": "chunk", "offset": 3},
                                 {"id": "file", "size": {"bytes": 3}, "md5": pan.hashlib.md5(b"abc").hexdigest()})
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.txt"
            source.write_bytes(b"abc")
            pan.Pan(SESSION, opener=opener, timeout=17, transfer_timeout=91).upload(source, "/input.txt", mode="chunked")
        self.assertEqual(opener.timeouts, [17, 91, 91])

    def test_interrupted_multipart_reply_checks_meta_without_resending_file(self):
        class Interrupted(Response):
            def read(self, size=-1):
                raise TimeoutError("fixture interrupted response")

        payload = b"accepted by server"
        metadata = {"id": "accepted", "version": 7, "size": {"bytes": len(payload)}, "md5": pan.hashlib.md5(payload).hexdigest()}
        opener = MultipartOpener(http_error(404, {}), Interrupted(), metadata)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.txt"
            source.write_bytes(payload)
            result = pan.Pan(SESSION, opener=opener).upload(source, "/input.txt")
        self.assertTrue(result["upload_reconciled"])
        self.assertEqual(len(opener.bodies), 1)
        self.assertEqual(len(opener.requests), 3)

    def test_old_identical_version_does_not_prove_uncertain_commit_succeeded(self):
        payload = b"same data"
        metadata = {"id": "old", "version": 5, "size": {"bytes": len(payload)}, "md5": pan.hashlib.md5(payload).hexdigest()}
        opener = Opener(metadata, {"id": "chunk", "offset": len(payload)}, error.URLError("fixture timeout"), metadata)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.txt"
            source.write_bytes(payload)
            with self.assertRaises(pan.PanError) as caught:
                pan.Pan(SESSION, opener=opener).upload(source, "/input.txt", mode="chunked", overwrite=True)
        self.assertEqual(caught.exception.details["phase"], "commit")
        self.assertTrue(caught.exception.details["result_uncertain"])
        self.assertEqual(sum("commit_chunked_upload" in req.full_url for req in opener.requests), 1)

    def test_auto_size_boundary_and_resume_choose_the_expected_protocol(self):
        with tempfile.TemporaryDirectory() as folder, patch("pan.MULTIPART_LIMIT", 4):
            source = Path(folder) / "input.txt"
            source.write_bytes(b"12345")
            server = UploadServer()
            server.upload(source, "/input.txt", chunk_size=2)
            source.write_bytes(b"1234")
            opener = MultipartOpener(http_error(404, {}), {"id": "at-cutoff", "size": {"bytes": 4}, "md5": pan.hashlib.md5(b"1234").hexdigest()})
            pan.Pan(SESSION, opener=opener).upload(source, "/at-cutoff.txt")
            self.assertEqual(len(opener.bodies), 1)
            source.write_bytes(b"123")
            resumed = UploadServer()
            resumed.received = bytearray(b"1")
            resumed.upload(source, "/resumed.txt", upload_id="fixture-upload", offset=1)
            self.assertEqual(resumed.received, b"123")
            self.assertEqual(resumed.calls[0][2]["offset"], 1)
        self.assertEqual([call[2]["offset"] for call in server.calls if call[1] == "/chunked_upload"], [0, 2, 4])


class UploadChecksumTests(unittest.TestCase):
    @staticmethod
    def metadata(payload, *, version=17):
        return {"id": "file", "size": {"bytes": len(payload)}, "version": version,
                "md5": "/2026/12/13/10/fixture-storage-locator"}

    def upload(self, opener, payload, **options):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input.bin"
            source.write_bytes(payload)
            return pan.Pan(SESSION, opener=opener).upload(source, "/result.bin", **options)

    def test_storage_locator_uses_exact_download_ranges_of_the_committed_version(self):
        payload = b"a+b%&\0\xffXYZ"
        metadata = self.metadata(payload)
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": len(payload)}, metadata,
                        *(Response(raw=payload[i:i + 4], length=len(payload[i:i + 4]))
                          for i in range(0, len(payload), 4)))
        with patch("pan.VERIFY_RANGE_SIZE", 4):
            result = self.upload(opener, payload, mode="chunked")
        self.assertEqual(result["md5"], metadata["md5"])
        self.assertEqual(result["upload_verified_by"], "download")
        self.assertEqual(result["verified_md5"], pan.hashlib.md5(payload).hexdigest())
        self.assertEqual(result["verified_sha256"], pan.hashlib.sha256(payload).hexdigest())
        self.assertEqual(result["verification_bytes"], len(payload))
        downloads = [req for req in opener.requests if req.method == "GET"]
        self.assertEqual(len(downloads), 3)
        self.assertEqual([parse.parse_qs(parse.urlsplit(req.full_url).query)["offset"] for req in downloads],
                         [["0"], ["4"], ["8"]])
        self.assertTrue(all(parse.parse_qs(parse.urlsplit(req.full_url).query)["version"] == ["17"]
                            for req in downloads))

    def test_locator_fallback_also_verifies_multipart_without_reposting(self):
        payload = b"uploaded bytes"
        opener = MultipartOpener(http_error(404, {}), self.metadata(payload), Response(raw=payload))
        result = self.upload(opener, payload)
        self.assertEqual(result["verified_md5"], pan.hashlib.md5(payload).hexdigest())
        self.assertEqual(len(opener.bodies), 1)
        self.assertEqual([req.method for req in opener.requests], ["POST", "POST", "GET"])

    def test_same_size_corrupted_download_is_a_committed_failure(self):
        payload = b"abcdef"
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 6}, self.metadata(payload),
                        Response(raw=b"abcxef", length=6))
        with self.assertRaises(pan.PanError) as caught:
            self.upload(opener, payload, mode="chunked")
        self.assertEqual(caught.exception.details["phase"], "committed")
        self.assertEqual(caught.exception.details["verification_offset"], 6)
        self.assertEqual(sum("commit_chunked_upload" in req.full_url for req in opener.requests), 1)

    def test_interrupted_download_retries_the_range_without_hashing_partial_bytes_twice(self):
        class Interrupted(Response):
            def read(self, size=-1):
                if self.buffer.tell():
                    raise ConnectionResetError("fixture " + TOKEN)
                return self.buffer.read(2)
        payload = b"abcdef"
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 6}, self.metadata(payload),
                        Interrupted(raw=payload), Response(raw=payload, length=6))
        with patch("pan.time.sleep"):
            result = self.upload(opener, payload, mode="chunked")
        self.assertEqual(result["verified_md5"], pan.hashlib.md5(payload).hexdigest())
        self.assertEqual(opener.requests[-2].full_url, opener.requests[-1].full_url)
        self.assertEqual([req.method for req in opener.requests[-2:]], ["GET", "GET"])

    def test_short_download_stops_after_bounded_read_only_retries(self):
        payload = b"abcdef"
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 6}, self.metadata(payload),
                        *(Response(raw=b"ab") for _ in range(3)))
        with patch("pan.time.sleep"), self.assertRaises(pan.PanError) as caught:
            self.upload(opener, payload, mode="chunked")
        self.assertEqual(caught.exception.details["phase"], "committed")
        self.assertEqual(caught.exception.details["verification_attempt"], 3)
        self.assertEqual(caught.exception.details["verification_offset"], 0)
        self.assertEqual(sum(req.method == "GET" for req in opener.requests), 3)
        self.assertEqual(sum("commit_chunked_upload" in req.full_url for req in opener.requests), 1)

    def test_download_refusal_stops_without_retrying_or_reposting(self):
        payload = b"abcdef"
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 6}, self.metadata(payload),
                        http_error(403, {"message": "fixture denied " + TOKEN}))
        with self.assertRaises(pan.PanError) as caught:
            self.upload(opener, payload, mode="chunked")
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.details["phase"], "committed")
        self.assertEqual(sum(req.method == "GET" for req in opener.requests), 1)
        self.assertNotIn(TOKEN, str(caught.exception) + json.dumps(caught.exception.details))

    def test_valid_but_wrong_metadata_md5_stops_before_download(self):
        payload = b"abcdef"
        metadata = self.metadata(payload)
        metadata["md5"] = "0" * 32
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 6}, metadata)
        with self.assertRaises(pan.PanError):
            self.upload(opener, payload, mode="chunked")
        self.assertFalse(any(req.method == "GET" for req in opener.requests))

    def test_locator_with_wrong_size_or_missing_version_cannot_confirm_upload(self):
        payload = b"abcdef"
        for invalid in ({"size": {"bytes": 7}}, {"version": None}, {"version": True}):
            with self.subTest(invalid=invalid):
                metadata = {**self.metadata(payload), **invalid}
                opener = Opener(http_error(404, {}), {"id": "upload", "offset": 6}, metadata)
                with self.assertRaises(pan.PanError):
                    self.upload(opener, payload, mode="chunked")
                self.assertFalse(any(req.method == "GET" for req in opener.requests))

    def test_lost_commit_reply_reads_meta_once_and_verifies_the_download_once(self):
        payload = b"abcdef"
        opener = Opener(http_error(404, {}), {"id": "upload", "offset": 6}, error.URLError("fixture reset"),
                        self.metadata(payload), Response(raw=payload, length=6))
        result = self.upload(opener, payload, mode="chunked")
        self.assertTrue(result["upload_reconciled"])
        self.assertEqual(result["verified_md5"], pan.hashlib.md5(payload).hexdigest())
        self.assertEqual(sum("commit_chunked_upload" in req.full_url for req in opener.requests), 1)
        self.assertEqual(sum(req.method == "GET" for req in opener.requests), 1)
        self.assertEqual(sum("get_meta" in req.full_url for req in opener.requests), 2)

    def test_unchanged_overwrite_version_cannot_be_reconciled_by_downloading(self):
        payload = b"abcdef"
        metadata = self.metadata(payload)
        opener = Opener(metadata, {"id": "upload", "offset": 6}, error.URLError("fixture reset"), metadata)
        with self.assertRaises(pan.PanError) as caught:
            self.upload(opener, payload, mode="chunked", overwrite=True)
        self.assertEqual(caught.exception.details["phase"], "commit")
        self.assertFalse(any(req.method == "GET" for req in opener.requests))


class AddedApiTests(unittest.TestCase):
    def test_comment_body_uses_utf8_json(self):
        opener = Opener({"id": "file"}, {"id": "comment", "contents": "中文评论"})
        result = pan.Pan(SESSION, opener=opener).comment_add("/file.txt", "中文评论")
        req = opener.requests[1]
        self.assertEqual(json.loads(req.data), {"contents": "中文评论"})
        self.assertIn("application/json", req.get_header("Content-type"))
        self.assertEqual(result["contents"], "中文评论")

    def test_filtered_files_preserve_repeated_suffixes_and_boolean(self):
        opener = Opener({"total": 0, "entries": []})
        pan.Pan(SESSION, opener=opener).list_files("/资料", suffixes=["txt", "pdf"], tag="中文", published=False, time_unit="YEAR", time_value="2026")
        query = parse.parse_qs(parse.urlsplit(opener.requests[0].full_url).query)
        self.assertEqual(query["suffixes"], ["txt", "pdf"])
        self.assertEqual(query["publish_state"], ["false"])
        self.assertEqual(query["tag"], ["中文"])
        self.assertEqual(query["time_unit"], ["year"])

    def test_copy_across_uses_target_space_and_preserves_new_token_after_check(self):
        new = pan.Session("new-fixture-token", SESSION.root_id, SESSION.user_id)
        opener = Opener({"id": "source"}, http_error(401, {}), http_error(404, {}), {"id": "copied"})
        refresh = MagicMock(return_value=new)
        result = pan.Pan(SESSION, opener=opener, refresh=refresh).copy_across("/source.txt", "/target.txt", "group-root")
        query = parse.parse_qs(parse.urlsplit(opener.requests[-1].full_url).query)
        self.assertEqual(query["to_root_id"], ["group-root"])
        self.assertEqual(query["token"], [new.token])
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual(result["id"], "copied")

    def test_copy_destination_conflict_stops_before_any_write(self):
        opener = Opener({"id": "source"}, {"id": "existing-target"})
        with self.assertRaises(pan.PanError):
            pan.Pan(SESSION, opener=opener).copy_across("/source.txt", "/target.txt", "group-root")
        self.assertFalse(any("copy_across_group" in req.full_url for req in opener.requests))


class SharedApiTests(unittest.TestCase):
    def test_ignored_share_duration_is_revoked_before_link_is_delivered(self):
        opener = Opener({"id": "new-share", "url": "http://10.10.95.8/share?id=new-share"}, {})
        client = pan.Pan(SESSION, opener=opener)
        client.meta = MagicMock(return_value={"id": "file"})
        with self.assertRaises(pan.PanError) as caught:
            client.share("/file.txt", ttl_seconds=60)
        self.assertTrue(caught.exception.details["revoked"])
        self.assertEqual([req.method for req in opener.requests], ["POST", "DELETE"])
        self.assertTrue(parse.urlsplit(opener.requests[1].full_url).path.endswith("/shares/new-share"))

    def test_anonymous_access_never_includes_the_account_token(self):
        share_token = "fixture-scoped-share-token"
        opener = Opener({"token": share_token}, Response(raw=b"abc", length=3))
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "file.txt"
            pan.SharedPan("share-id", opener=opener).share_download(output)
            self.assertEqual(output.read_bytes(), b"abc")
        first = parse.parse_qs(parse.urlsplit(opener.requests[0].full_url).query, keep_blank_values=True)
        second = parse.parse_qs(parse.urlsplit(opener.requests[1].full_url).query)
        self.assertNotIn("token", first)
        self.assertEqual(second["token"], [share_token])
        self.assertFalse(any(TOKEN in req.full_url for req in opener.requests))

    def test_single_share_zip_is_rejected_before_request(self):
        opener = Opener()
        with self.assertRaises(pan.PanError):
            pan.SharedPan("share-id", opener=opener).share_zip(["one"], "unused.zip")
        self.assertEqual(opener.requests, [])

    def test_share_transfer_uses_account_and_share_tokens_in_their_own_fields(self):
        account_opener = Opener(http_error(404, {}), {"id": "transferred"})
        share_opener = Opener({"token": "fixture-share-token"})
        account = pan.Pan(SESSION, opener=account_opener)
        shared = pan.SharedPan("share-id", opener=share_opener)
        shared.share_transfer(account, "/target.txt")
        query = parse.parse_qs(parse.urlsplit(account_opener.requests[-1].full_url).query)
        self.assertEqual(query["token"], [TOKEN])
        self.assertEqual(query["share_access_token"], ["fixture-share-token"])
        self.assertNotIn(TOKEN, share_opener.requests[0].full_url)

    def test_share_url_accepts_the_official_hash_route(self):
        self.assertEqual(pan.share_identifier("https://pan.buct.edu.cn/#/share?id=fixture-share"), "fixture-share")
        with self.assertRaises(pan.PanError):
            pan.share_identifier("https://example.invalid/share?id=fixture-share")

    def test_share_meta_command_does_not_open_the_account_cache(self):
        shared = MagicMock()
        shared.share_meta.return_value = {"id": "share-id"}
        shared.request_secrets = set()
        with patch("pan.SessionCache", side_effect=AssertionError("Account cache must not be read")), \
             patch("pan.SharedPan", return_value=shared), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pan.main(["share-meta", "share-id"]), 0)

    def test_full_catalog_is_available_offline_without_account_cache(self):
        output = io.StringIO()
        with patch("pan.SessionCache", side_effect=AssertionError("No account cache")), \
             patch.object(pan.Pan, "_open", side_effect=AssertionError("No HTTP requests")), \
             contextlib.redirect_stdout(output):
            self.assertEqual(pan.main(["api-catalog", "--all"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["total"], 167)
        self.assertEqual(len({entry["sdk"] for entry in result["entries"]}), 167)
        self.assertEqual(sum(result["counts"].values()), 167)


class RuntimeTests(unittest.TestCase):
    def test_version_exits_without_reading_account_or_sending_requests(self):
        output = io.StringIO()
        with patch("pan.SessionCache", side_effect=AssertionError("No account cache")), \
             patch.object(pan.Pan, "_open", side_effect=AssertionError("No HTTP")), \
             contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit_status:
            pan.main(["--version"])
        self.assertEqual(exit_status.exception.code, 0)
        version = (Path(pan.__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(output.getvalue().strip(), "buct-pan v" + version)

    def test_doctor_reports_version_and_requirements_without_account_authentication(self):
        cache = MagicMock()
        cache.load.return_value = None
        with patch("pan.SessionCache", return_value=cache), \
             patch("pan.cdp_info", side_effect=OSError("No local browser")), \
             patch("pan.ensure_session", side_effect=AssertionError("No account authentication")), \
             patch("pan.emit") as emitted:
            self.assertEqual(pan.main(["doctor"]), 0)
        result = emitted.call_args.args[0]
        self.assertEqual(result["skill_version"], pan.skill_runtime.release_info()["version"])
        self.assertEqual(result["python_requirement"], ">=3.11")
        self.assertEqual(result["cache_protection"], "windows_dpapi" if os.name == "nt" else "user_private_file")
        self.assertFalse(result["online_checked"])
        self.assertIsNone(result["authenticated"])

    def test_unsupported_python_stops_before_opening_account_cache(self):
        with patch("pan.skill_runtime.python_supported", return_value=False), \
             patch("pan.SessionCache", side_effect=AssertionError("No account cache")), \
             patch("pan.emit") as emitted:
            self.assertEqual(pan.main(["--no-browser", "space"]), 2)
        self.assertEqual(emitted.call_args.args[0]["code"], "unsupported_python")

    def test_corrupted_catalog_reports_its_error_without_reading_account_cache(self):
        for contents in ("not JSON", '{"entries":"wrong"}', '{"entries":null}'):
            with self.subTest(contents=contents), \
                 patch("pathlib.Path.read_text", return_value=contents), \
                 patch("pan.SessionCache", side_effect=AssertionError("No account cache")), \
                 patch("pan.emit") as emitted:
                self.assertEqual(pan.main(["api-catalog"]), 2)
            self.assertEqual(emitted.call_args.args[0]["code"], "invalid_api_catalog")

    def test_missing_auth_dependency_points_to_the_packaged_requirements(self):
        with patch.dict(pan.sys.modules, {"playwright.sync_api": None}), \
             patch("pan.browser_endpoint", side_effect=AssertionError("No browser starts")), \
             self.assertRaises(pan.PanError) as failure:
            pan.authenticate(MagicMock())
        self.assertIn("requirements-auth.txt", str(failure.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
