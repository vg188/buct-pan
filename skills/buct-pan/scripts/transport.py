"""urllib-compatible persistent connections, without implicit request replay.

The standard urllib handlers still own proxies, TLS validation, and redirects.
Only fully consumed responses return a connection to this bounded idle pool.
"""
import hashlib
import http.client
import ssl
import threading
import time
from urllib import error, parse, request


class PooledResponse:
    def __init__(self, response, connection, pool, key, *, reusable=True):
        self.response, self.connection, self.pool, self.key = response, connection, pool, key
        self.closed, self.failed, self.reusable = False, False, reusable

    def __getattr__(self, name):
        return getattr(self.response, name)

    def read(self, size=None):
        try:
            return self.response.read(None if size is None or size < 0 else size)
        except BaseException:
            self.failed = True
            raise

    def readinto(self, buffer):
        try:
            return self.response.readinto(buffer)
        except BaseException:
            self.failed = True
            raise

    def close(self):
        if self.closed:
            return
        self.closed = True
        healthy = (self.reusable and not self.failed and not self.response.will_close
                   and self.response.isclosed() and self.response.length in {None, 0})
        try:
            self.response.close()
        finally:
            self.pool.release(self.key, self.connection, healthy)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *args):
        if exc_type is not None:
            self.failed = True
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class ConnectionPool:
    def __init__(self, *, max_idle=128, idle_seconds=20):
        self.max_idle, self.idle_seconds = max_idle, idle_seconds
        self.lock, self.idle = threading.Lock(), []
        self.created, self.reused, self.closed = 0, 0, False

    def acquire(self, key, factory, *, reuse):
        now = time.monotonic()
        with self.lock:
            if self.closed:
                raise error.URLError("Connection pool is closed")
            retained, selected = [], None
            for idle_key, connection, since in self.idle:
                if now - since >= self.idle_seconds:
                    connection.close()
                elif reuse and selected is None and idle_key == key:
                    selected = connection
                else:
                    retained.append((idle_key, connection, since))
            self.idle = retained
            if selected is not None:
                self.reused += 1
                return selected
            self.created += 1
        return factory()

    def release(self, key, connection, healthy):
        with self.lock:
            if healthy and not self.closed and len(self.idle) < self.max_idle:
                self.idle.append((key, connection, time.monotonic()))
            else:
                connection.close()

    def open(self, http_class, req, **connection_args):
        if not req.host:
            raise error.URLError("no host given")
        headers = dict(req.unredirected_hdrs)
        headers.update({key: value for key, value in req.headers.items() if key not in headers})
        headers = {key.title(): value for key, value in headers.items()}
        headers.setdefault("Connection", "keep-alive")
        tunnel_host, tunnel_headers = req._tunnel_host, {}
        if tunnel_host and "Proxy-Authorization" in headers:
            tunnel_headers["Proxy-Authorization"] = headers.pop("Proxy-Authorization")
        proxy_key = hashlib.sha256(str(tunnel_headers).encode()).hexdigest()
        key = (http_class, req.host, tunnel_host, proxy_key, req.timeout,
               id(connection_args.get("context")))
        url = parse.urlsplit(req.get_full_url())
        known_chunk = (req.get_method() == "POST" and url.path == "/v1/chunked_upload"
                       and bool(parse.parse_qs(url.query).get("upload_id")))
        # A stale socket must not create new uncertainty for commits/multipart writes.
        reuse = req.get_method() in {"GET", "HEAD"} or known_chunk

        def create():
            connection = http_class(req.host, timeout=req.timeout, **connection_args)
            if tunnel_host:
                connection.set_tunnel(tunnel_host, headers=tunnel_headers)
            return connection

        connection = self.acquire(key, create, reuse=reuse)
        try:
            try:
                connection.request(req.get_method(), req.selector, req.data, headers,
                                   encode_chunked=req.has_header("Transfer-encoding"))
            except OSError as exc:
                raise error.URLError(exc) from exc
            response = connection.getresponse()
        except BaseException:
            connection.close()
            raise
        response.url, response.msg = req.get_full_url(), response.reason
        return PooledResponse(response, connection, self, key,
                              reusable=headers["Connection"].lower() != "close")

    @property
    def stats(self):
        with self.lock:
            return {"connections_created": self.created, "connections_reused": self.reused,
                    "idle_connections": len(self.idle)}

    def close(self):
        with self.lock:
            self.closed = True
            for _, connection, _ in self.idle:
                connection.close()
            self.idle.clear()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class KeepAliveHTTPHandler(request.HTTPHandler):
    def __init__(self, pool):
        super().__init__()
        self.pool = pool

    def http_open(self, req):
        return self.pool.open(http.client.HTTPConnection, req)


class KeepAliveHTTPSHandler(request.HTTPSHandler):
    def __init__(self, pool):
        super().__init__(context=ssl.create_default_context())
        self.pool = pool

    def https_open(self, req):
        return self.pool.open(http.client.HTTPSConnection, req, context=self._context)


class PooledOpener:
    def __init__(self, *handlers):
        self.pool = ConnectionPool()
        self.opener = request.build_opener(*handlers, KeepAliveHTTPHandler(self.pool), KeepAliveHTTPSHandler(self.pool))

    def open(self, *args, **kwargs):
        return self.opener.open(*args, **kwargs)

    @property
    def stats(self):
        return self.pool.stats

    def close(self):
        self.pool.close()


def create_opener(*handlers):
    return PooledOpener(*handlers)
