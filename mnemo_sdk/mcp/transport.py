"""HTTP layer of Mnemo MCP.

Requests go through ``MnemoClient``'s own request path, so retries and error
parsing are the SDK's. This module pins down everything around it:

* the request header set is fixed; nothing a tool caller supplies becomes a
  header, and nothing from the user's environment (``.netrc``, cookies) is added;
* redirects are never followed, so the credential is never replayed elsewhere;
* every request has one overall deadline, counted from its start: once its
  connection is open (TLS handshake, sending, response headers, response
  body) it is interrupted when the deadline passes, and a response body is
  read up to a size cap, whatever the server sends;
* a connection carries one request and is then closed, so nothing left over
  from one answer can be read as the next;
* only a ``200`` with a JSON object is a success.
"""

import http.cookiejar
import json
import os
import socket
import threading
from typing import Any, Dict, Optional
from urllib.parse import quote, urlsplit

import requests
import requests.adapters
import urllib3.connection
import urllib3.connectionpool

from mnemo_sdk.client import MnemoClient, _USER_AGENT
from mnemo_sdk.errors import MnemoAPIError, MnemoErrorCode
from mnemo_sdk.mcp.config import (
    CREDENTIAL_API_KEY,
    CREDENTIAL_CAPABILITY,
    Config,
    https_proxy_from_env,
    proxy_problem,
)

CAPABILITY_HEADER = "X-Mnemo-Capability"
USER_AGENT = f"{_USER_AGENT} mnemo-protocol-mcp"

# Response headers a tool result may quote. They describe how to pay or when
# to retry; none of them carries a credential.
_QUOTABLE_RESPONSE_HEADERS = (
    "PAYMENT-REQUIRED",
    "WWW-Authenticate",
    "Link",
    "Retry-After",
)
_MAX_HEADER_CHARS = 16384
# A 4096-dimension embed answer is about 100 KiB.
MAX_RESPONSE_BYTES = 1048576


class ResponseReadError(requests.exceptions.ConnectionError):
    """No complete response arrived within the limits. The request may have
    been sent, so the server may have processed it."""


class _NoCookies(http.cookiejar.DefaultCookiePolicy):
    def set_ok(self, cookie, request):  # noqa: D401 - policy hook
        return False

    def return_ok(self, cookie, request):
        return False


# -- the overall deadline ---------------------------------------------------
#
# ``requests`` timeouts bound one connect and each single read, not a whole
# request: a server that sends one byte of its status line, headers or body at
# a time is never caught by them. So each request runs under one deadline. The
# connection in use registers itself with the deadline of the calling thread,
# and when the deadline passes its socket is shut down, which ends whatever
# the request is waiting on.

_current = threading.local()


class _Deadline:
    """One request's time limit, owned by the thread that sends it."""

    def __init__(self, seconds: float) -> None:
        self.expired = threading.Event()
        self._lock = threading.Lock()
        self._conn: Any = None
        self._resp: Any = None
        self._done = False
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True

    def start(self) -> None:
        self._timer.start()

    def cancel(self) -> None:
        """End the deadline. Once this returns, it will not touch a socket:
        the connection may by then be serving another request."""
        self._timer.cancel()
        with self._lock:
            self._done = True
            self._conn = None
            self._resp = None

    def watch_connection(self, conn: Any) -> None:
        with self._lock:
            self._conn = conn

    def watch_response(self, resp: Any) -> None:
        with self._lock:
            self._resp = resp

    def _fire(self) -> None:
        with self._lock:
            if self._done:
                return
            self.expired.set()
            _shutdown_socket(getattr(self._conn, "sock", None))
            if self._resp is not None:
                _shutdown_response(self._resp)


def _shutdown_socket(sock: Any) -> bool:
    """Shut down the TCP connection under ``sock`` from another thread.

    Always the plain socket call, never ``sock.shutdown()``: on a TLS socket
    that method first drops the TLS state and only then shuts down, and a
    write from the request thread in between would go out unencrypted. With
    the TLS state left in place, such a write is still encrypted and fails on
    the closed connection.
    """
    if not isinstance(sock, socket.socket):
        # A TLS wrapper that is not a socket (pyOpenSSL): use the socket under it.
        sock = getattr(sock, "socket", None)
        if not isinstance(sock, socket.socket):
            return False
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
        return True
    except (OSError, ValueError):
        return False


def _shutdown_response(resp: Any) -> None:
    """Best effort: unblock a read that is waiting on the response's socket."""
    raw = getattr(resp, "raw", None)
    candidates = [
        getattr(getattr(raw, "connection", None), "sock", None),
        getattr(getattr(raw, "_connection", None), "sock", None),
        getattr(getattr(getattr(getattr(raw, "_fp", None), "fp", None), "raw", None), "_sock", None),
    ]
    for sock in candidates:
        if _shutdown_socket(sock):
            return


class _Watched:
    """Mixin for a urllib3 connection: it registers with the calling thread's
    deadline before it connects and before each request it carries."""

    def connect(self):  # type: ignore[no-untyped-def]
        deadline = getattr(_current, "deadline", None)
        if deadline is not None:
            deadline.watch_connection(self)
        super().connect()  # type: ignore[misc]
        if deadline is not None and deadline.expired.is_set():
            _shutdown_socket(getattr(self, "sock", None))
            raise socket.timeout("the request deadline passed while connecting")

    def request(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        deadline = getattr(_current, "deadline", None)
        if deadline is not None:
            deadline.watch_connection(self)
            if deadline.expired.is_set():
                raise socket.timeout("the request deadline passed before sending")
        return super().request(*args, **kwargs)  # type: ignore[misc]


class _WatchedHTTPConnection(_Watched, urllib3.connection.HTTPConnection):
    pass


class _WatchedHTTPSConnection(_Watched, urllib3.connection.HTTPSConnection):
    pass


class _SingleUse:
    """Mixin for a urllib3 pool: a connection carries one request and is then
    closed, never reused.

    A reused connection carries state from one request into the next. If a
    response was not read to its true end (an interim ``103`` taken for the
    answer, for example), the next request on that connection would read the
    rest of it as its own answer: one vector's verdict reported for another.
    It also means a deadline that fires late can only ever reach a connection
    that is already closed. The cost is one TLS handshake per request.
    """

    def _put_conn(self, conn):  # type: ignore[no-untyped-def]
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - it is being discarded either way
                pass
        super()._put_conn(None)  # type: ignore[misc]


class _WatchedHTTPPool(_SingleUse, urllib3.connectionpool.HTTPConnectionPool):
    ConnectionCls = _WatchedHTTPConnection


class _WatchedHTTPSPool(_SingleUse, urllib3.connectionpool.HTTPSConnectionPool):
    ConnectionCls = _WatchedHTTPSConnection


_WATCHED_POOLS = {"http": _WatchedHTTPPool, "https": _WatchedHTTPSPool}


class _WatchedAdapter(requests.adapters.HTTPAdapter):
    """An adapter whose connections, direct or through an http(s) proxy,
    register with the request deadline."""

    def init_poolmanager(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = dict(_WATCHED_POOLS)

    def proxy_manager_for(self, proxy, **proxy_kwargs):  # type: ignore[no-untyped-def]
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        manager.pool_classes_by_scheme = dict(_WATCHED_POOLS)
        return manager


def _split_timeout(timeout: Any, deadline_seconds: float) -> Any:
    """(connect, read) timeouts for one request.

    A connection attempt cannot be interrupted by the deadline, and a host
    with several addresses is tried one address after another. With a connect
    timeout as long as the deadline, one unreachable address would use up the
    whole request. A third of it leaves time to reach the next address and
    still get an answer.
    """
    if isinstance(timeout, tuple):
        return timeout
    read = float(timeout) if isinstance(timeout, (int, float)) and timeout > 0 else float(deadline_seconds)
    return (max(1.0, min(read, deadline_seconds) / 3.0), read)


class PinnedSession(requests.Session):
    """A ``requests`` session that adds nothing of its own to a request.

    It ignores ``.netrc`` and environment settings, stores no cookies, never
    follows a redirect, uses each connection for one request, and gives every
    request one overall deadline (``deadline_seconds``, counted from the start
    of the request) and a size cap on the response. Once the connection is
    open the request is interrupted when the deadline passes; a connection
    attempt still in progress ends at its own, shorter timeout first. An https
    proxy and a CA bundle are taken from the usual environment variables
    explicitly, for https targets only.
    """

    def __init__(self, api_url: str, deadline_seconds: float) -> None:
        super().__init__()
        self.trust_env = False
        self.stream = True
        self.cookies.set_policy(_NoCookies())
        self._deadline_seconds = float(deadline_seconds)
        self.headers.clear()
        parts = urlsplit(api_url)
        if parts.scheme == "https":
            bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
            if bundle and os.path.isfile(bundle):
                self.verify = bundle
            proxy = https_proxy_from_env(api_url)
            if proxy:
                problem = proxy_problem(proxy)
                if problem:
                    raise ValueError(problem)
                self.proxies = {"https": proxy}
        # Connections are single-use (see _SingleUse); the pool only has to
        # be large enough that concurrent calls never wait for a slot.
        adapter = _WatchedAdapter(pool_connections=4, pool_maxsize=64)
        self.mount("https://", adapter)
        self.mount("http://", adapter)
        self.hooks["response"].append(self._read_bounded)

    def send(self, request, **kwargs):  # type: ignore[override]
        kwargs["allow_redirects"] = False
        kwargs["stream"] = True
        kwargs["timeout"] = _split_timeout(kwargs.get("timeout"), self._deadline_seconds)
        deadline = _Deadline(self._deadline_seconds)
        previous = getattr(_current, "deadline", None)
        _current.deadline = deadline
        deadline.start()
        failure: Optional[BaseException] = None
        resp = None
        try:
            # The response hooks run inside this call, so the body is read
            # under the same deadline as the connect and the headers.
            resp = super().send(request, **kwargs)
        except ResponseReadError as exc:
            failure = exc
        except (requests.RequestException, OSError) as exc:
            failure = exc
        finally:
            deadline.cancel()
            _current.deadline = previous
        if deadline.expired.is_set() and not isinstance(failure, ResponseReadError):
            # Raised outside the handler above on purpose: the error carries
            # no trace of the underlying exception, so it can never be read
            # as "the request was not sent".
            if resp is not None:
                resp.close()
            raise ResponseReadError("no complete response within the time limit")
        if failure is not None:
            raise failure
        return resp

    def _read_bounded(self, resp: requests.Response, *args: Any, **kwargs: Any) -> None:
        """Read the body now, bounded in size and by the request deadline, and
        store it on the response so that later ``.content`` / ``.json()``
        calls cannot block."""
        deadline = getattr(_current, "deadline", None)
        if deadline is not None:
            deadline.watch_response(resp)

        def late() -> bool:
            return deadline is not None and deadline.expired.is_set()

        chunks = []
        total = 0
        try:
            if late():
                raise ResponseReadError("no complete response within the time limit")
            for chunk in resp.iter_content(chunk_size=8192):
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    raise ResponseReadError(
                        f"response larger than {MAX_RESPONSE_BYTES} bytes")
                if late():
                    raise ResponseReadError("no complete response within the time limit")
                chunks.append(chunk)
            if late():
                raise ResponseReadError("no complete response within the time limit")
        except ResponseReadError:
            resp.close()
            raise
        except (requests.RequestException, OSError, ValueError, AttributeError) as exc:
            resp.close()
            reason = "time limit" if late() else type(exc).__name__
            raise ResponseReadError(f"response could not be read ({reason})") from None
        resp._content = b"".join(chunks)
        resp._content_consumed = True


def new_session(api_url: str, deadline_seconds: float) -> PinnedSession:
    """A pinned session with the fixed non-credential headers set."""
    session = PinnedSession(api_url, deadline_seconds)
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        # One request per connection: ask the other side to close it too.
        "Connection": "close",
    })
    return session


def _reject_constant(token: str) -> None:
    raise ValueError(f"non-finite number {token}")


def _no_duplicate_keys(pairs):
    """A JSON object that names a field twice is not a well-formed answer:
    which value counts would depend on the parser."""
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key in JSON object")
        out[key] = value
    return out


class LastResponse:
    """What the most recent HTTP response on this thread looked like."""

    def __init__(self, status: int, headers: Dict[str, str], body: Optional[Any]) -> None:
        self.status = status
        self.headers = headers
        self.body = body


class ApiClient(MnemoClient):
    """``MnemoClient`` acting as one identity: an account API key or a
    namespace capability. Built from a ready ``Config`` only."""

    def __init__(self, config: Config, *, retry_attempts: int = 3) -> None:
        if config.credential_kind not in (CREDENTIAL_API_KEY, CREDENTIAL_CAPABILITY):
            raise ValueError("ApiClient needs an API key or a capability")
        super().__init__(
            api_key=config.credential,
            api_url=config.api_url,
            timeout=config.timeout,
            retry_attempts=retry_attempts,
        )
        self.credential_kind = config.credential_kind
        self.secret = config.credential
        session = new_session(config.api_url, config.timeout)
        if config.credential_kind == CREDENTIAL_CAPABILITY:
            # A capability is sent in its own header and never as an API key.
            session.headers[CAPABILITY_HEADER] = config.credential
        else:
            session.headers["X-API-Key"] = config.credential
        self._session.close()
        self._session = session
        self._local = threading.local()
        session.hooks["response"].append(self._remember)

    # -- response capture ------------------------------------------------

    def _remember(self, resp: requests.Response, *args: Any, **kwargs: Any) -> None:
        headers = {}
        for name in _QUOTABLE_RESPONSE_HEADERS:
            value = resp.headers.get(name)
            if isinstance(value, str) and value:
                headers[name] = value[:_MAX_HEADER_CHARS]
        body = None
        try:
            body = json.loads(resp.content.decode("utf-8"), parse_constant=_reject_constant,
                              object_pairs_hook=_no_duplicate_keys)
        except (ValueError, RecursionError):
            body = None
        self._local.last = LastResponse(resp.status_code, headers, body)

    def forget_last_response(self) -> None:
        self._local.last = None

    def last_response(self) -> Optional[LastResponse]:
        return getattr(self._local, "last", None)

    # -- strict success ------------------------------------------------------

    def _strict(self) -> Dict[str, Any]:
        """The body of the response just received, if and only if it was a
        ``200`` carrying a JSON object. Anything else is an API error: a 2xx
        or 3xx that is not 200 is never treated as an answer."""
        last = self.last_response()
        if last is None:
            raise MnemoAPIError("no response was recorded", status_code=0,
                                code=MnemoErrorCode.NETWORK_ERROR)
        if last.status != 200:
            raise MnemoAPIError(f"unexpected HTTP status {last.status}",
                                status_code=last.status, code=MnemoErrorCode.SERVER_ERROR)
        if not isinstance(last.body, dict):
            raise MnemoAPIError("the response was not a JSON object", status_code=200,
                                code=MnemoErrorCode.SERVER_ERROR)
        return last.body

    def post_verify(self, vector, idempotency_key: str) -> Dict[str, Any]:
        """``POST /v1/verify`` with the body ``{"vector": ...}`` and the given
        ``Idempotency-Key`` on every attempt. Returns the raw answer."""
        self.forget_last_response()
        self._post_with_retry("/v1/verify", {"vector": vector},
                              headers={"Idempotency-Key": idempotency_key})
        return self._strict()

    def post_embed(self, vector, model_id: str, model_version: str) -> Dict[str, Any]:
        """``POST /v1/embed``, sent at most once when the outcome is unknown."""
        self.forget_last_response()
        self._post_with_retry(
            "/v1/embed",
            {"vector": vector, "model_id": model_id, "model_version": model_version},
            idempotent=False,
        )
        return self._strict()

    def lineage(self, vector_uid: str) -> Dict[str, Any]:
        """``GET /v1/lineage/{vector_uid}``. The identifier is validated by the
        caller and percent-encoded here, so it cannot change the path."""
        self.forget_last_response()
        self._get_with_retry("/v1/lineage/" + quote(vector_uid, safe=""))
        return self._strict()

    def namespace_status(self) -> Dict[str, Any]:
        """``GET /v1/agent/namespace`` (capability only)."""
        self.forget_last_response()
        self._get_with_retry("/v1/agent/namespace")
        return self._strict()
