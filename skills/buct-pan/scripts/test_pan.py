#!/usr/bin/env python3
"""Offline contract tests; no university account, browser login or remote writes."""

import contextlib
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
            server.upload(local, "/中文/a.bin", chunk_size=2, parents=True)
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
            server.upload(local, "/empty.bin")
        self.assertEqual([item[1] for item in server.calls], ["/chunked_upload", "/fileops/commit_chunked_upload"])
        self.assertEqual(server.calls[0][3], b"")

    def test_wrong_offset_prevents_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "a.bin"
            local.write_bytes(b"abcdef")
            server = UploadServer(bad_offset=True)
            with self.assertRaises(pan.PanError) as caught:
                server.upload(local, "/a.bin", chunk_size=2)
        self.assertEqual(len(server.calls), 1)
        self.assertEqual(caught.exception.details["phase"], "chunk")

    def test_existing_remote_file_is_protected(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "a.bin"
            local.write_bytes(b"abc")
            server = UploadServer(existing=True)
            with self.assertRaises(pan.PanError):
                server.upload(local, "/a.bin")
        self.assertEqual(server.calls, [])

    def test_ambiguous_commit_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder) / "a.bin"
            local.write_bytes(b"abc")
            server = UploadServer(fail_commit=True)
            with self.assertRaises(pan.PanError) as caught:
                server.upload(local, "/a.bin")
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
        opener = Opener({"id": "fixture-share", "url": "http://10.10.95.8/share?id=fixture-share", "password": "fixture-share-pass"})
        client = pan.Pan(SESSION, opener=opener)
        client.meta = MagicMock(return_value={"id": "fixture-meta"})
        with patch("pan.time.time", return_value=1000):
            result = client.share("/a", ttl_seconds=60, password="fixture-share-pass")
        query = parse.parse_qs(parse.urlsplit(opener.requests[0].full_url).query)
        self.assertEqual(query["expires_at_millis"], ["1060000"])
        self.assertNotIn("timeout", query)
        self.assertEqual(result["url"], "https://pan.buct.edu.cn/share?id=fixture-share")
        self.assertEqual(result["password"], "[REDACTED]")
        self.assertNotIn(TOKEN, json.dumps(result))

    def test_share_password_matching_domain_does_not_corrupt_link(self):
        opener = Opener({"url": "http://10.10.95.8/share?id=fixture-share", "password": "pan"})
        client = pan.Pan(SESSION, opener=opener)
        client.meta = MagicMock(return_value={"id": "fixture-meta"})
        result = client.share("/a", password="pan")
        self.assertEqual(result["url"], "https://pan.buct.edu.cn/share?id=fixture-share")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
