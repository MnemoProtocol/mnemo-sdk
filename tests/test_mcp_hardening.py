"""Mnemo MCP against a hostile or broken API, a hostile local file and a
hostile environment. Each test here corresponds to a way the adapter was, or
could be, made to misreport, hang, leak or crash."""

import json
import os
import socket
import stat
import threading
import time

import pytest
import requests
import requests.adapters

from mnemo_sdk.mcp import cli
from mnemo_sdk.mcp import tools as T
from mnemo_sdk.mcp import transport
from mnemo_sdk.mcp.config import CREDENTIAL_API_KEY, CREDENTIAL_CAPABILITY, Config, load_config
from mnemo_sdk.mcp.tools import Toolbox
from mnemo_sdk.mcp.transport import ApiClient, PinnedSession, new_session

API = "https://mnemo.test"
KEY = "mnemo_sk_test_0000000000000000"
CAP = "mnemo_eph_EXAMPLE_capability_value"
UID = "0b8f6f0e-7a51-4c1e-9d55-2f6a7f1f9a10"
VEC = [0.001 * (i % 7 + 1) for i in range(512)]
GOOD = {"verified": True, "confidence": 1.0, "vector_uid": UID, "policy_ok": True}


def box(kind=CREDENTIAL_API_KEY, vector_dir=None, api=API, timeout=5):
    config = Config(kind, KEY if kind == CREDENTIAL_API_KEY else CAP, api, vector_dir, timeout)
    return Toolbox(config, "0.0.0-test", client=ApiClient(config, retry_attempts=1))


def dumps(result):
    return json.dumps(result, allow_nan=False)


# ---------------------------------------------------------------- a verdict needs a well-formed answer

@pytest.mark.parametrize("verified", ["false", "no", "0", "False", "true", 1, 0, [0], {"a": 0}, None, "", []])
def test_only_json_true_or_false_is_a_verdict(requests_mock, verified):
    requests_mock.post(f"{API}/v1/verify", json=dict(GOOD, verified=verified))
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "error", verified
    assert out["billing"] == T.CHARGE_UNKNOWN and out["idempotency_key"]


@pytest.mark.parametrize("body", [
    {}, {"error": "upstream timeout"}, {"detail": "Not authenticated"}, {"vector_uid": UID},
])
def test_a_200_without_a_verdict_is_not_a_completed_check(requests_mock, body):
    requests_mock.post(f"{API}/v1/verify", json=body)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "error" and out["status"] != "not_verified"
    assert out["billing"] == T.CHARGE_UNKNOWN


@pytest.mark.parametrize("status_code", [201, 202, 203, 205, 206, 207, 226, 299, 300, 301, 302,
                                         303, 305, 307, 308, 399])
def test_only_status_200_is_a_success(requests_mock, status_code):
    requests_mock.post(f"{API}/v1/verify", status_code=status_code, json=GOOD)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "error" and out["idempotency_key"]
    assert out["http_status"] == status_code


@pytest.mark.parametrize("uid", [["a"], {"x": 1}, 7, True, " ", "", "a" * 129, "../x", "x" * 100000, None])
def test_a_verified_answer_needs_a_well_formed_vector_uid(requests_mock, uid):
    requests_mock.post(f"{API}/v1/verify", json=dict(GOOD, vector_uid=uid))
    assert box().call("mnemo_verify", {"vector": VEC})["status"] == "error"


@pytest.mark.parametrize("confidence", ["1.0", True, None, [1], {"deep": {}}, "\ud800"])
def test_a_verified_answer_needs_a_numeric_confidence(requests_mock, confidence):
    requests_mock.post(f"{API}/v1/verify", json=dict(GOOD, confidence=confidence))
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "error"
    dumps(out).encode("utf-8")


@pytest.mark.parametrize("text", [
    '{"verified": true, "confidence": NaN, "vector_uid": "%s", "policy_ok": true}' % UID,
    '{"verified": true, "confidence": Infinity, "vector_uid": "%s"}' % UID,
    '{"verified": true, "confidence": 1e999, "vector_uid": "%s"}' % UID,
    '{"verified": false, "verified": "yes", "confidence": 1, "vector_uid": "%s"}' % UID,
    "[" * 100000,
    '{"verified": true}' + "x",
    "",
])
def test_non_finite_duplicate_and_broken_json_is_never_a_verdict(requests_mock, text):
    requests_mock.post(f"{API}/v1/verify", text=text)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] in ("error", "unavailable") and out["idempotency_key"]
    assert out["billing"] == T.CHARGE_UNKNOWN
    dumps(out)


@pytest.mark.parametrize("body", [
    {"verified": False},
    {"verified": False, "error": "upstream timeout"},
    {"verified": False, "vector_uid": UID, "confidence": 1.0},
    {"verified": False, "vector_uid": None, "confidence": "0"},
    {"verified": False, "vector_uid": None},
])
def test_a_negative_verdict_must_be_well_formed_too(requests_mock, body):
    requests_mock.post(f"{API}/v1/verify", json=body)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "error" and out["billing"] == T.CHARGE_UNKNOWN and out["idempotency_key"]


def test_the_contract_negative_is_not_verified(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json={
        "verified": False, "confidence": 0.12, "vector_uid": None, "policy_ok": False, "lineage": None})
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "not_verified" and out["billing"] == T.CHARGED
    assert "vector_uid" not in out and "confidence" not in out


@pytest.mark.parametrize("confidence", [10 ** 400, -(10 ** 400), 2 ** 53])
def test_a_huge_integer_confidence_still_returns_the_key(requests_mock, confidence):
    requests_mock.post(f"{API}/v1/verify", text='{"verified": true, "vector_uid": "%s", "confidence": %d}' % (UID, confidence))
    out = box().call("mnemo_verify", {"vector": VEC, "idempotency_key": "caller-key-0001"})
    assert out["status"] == "error" and out["idempotency_key"] == "caller-key-0001"
    assert out["billing"] == T.CHARGE_UNKNOWN


@pytest.mark.parametrize("uid", [UID + "\n", "\n" + UID, UID + "\r\n", UID + " "])
def test_an_identifier_with_a_trailing_newline_is_not_well_formed(requests_mock, uid):
    requests_mock.post(f"{API}/v1/verify", json=dict(GOOD, vector_uid=uid))
    assert box().call("mnemo_verify", {"vector": VEC})["status"] == "error"
    assert box().call("mnemo_lineage", {"vector_uid": uid})["status"] == "invalid_arguments"
    assert box().call("mnemo_verify", {"vector": VEC, "idempotency_key": "key-0001\n"})["status"] == "invalid_arguments"


def test_a_duplicate_field_makes_the_answer_unusable(requests_mock):
    requests_mock.post(f"{API}/v1/verify", text='{"verified": false, "verified": true, "confidence": 1, "vector_uid": "%s"}' % UID)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "error" and out["idempotency_key"]


# ---------------------------------------------------------------- the idempotency key is always handed back

@pytest.mark.parametrize("kwargs", [
    {"status_code": 307, "headers": {"Location": "https://elsewhere.test/x"}, "json": GOOD},
    {"exc": requests.exceptions.ContentDecodingError},
    {"exc": requests.exceptions.TooManyRedirects},
    {"exc": requests.exceptions.InvalidURL},
    {"exc": RuntimeError},
    {"exc": RecursionError},
    {"status_code": 409, "json": {"code": "request_in_progress"}},
    {"status_code": 500, "text": "boom"},
])
def test_every_incomplete_verify_returns_the_key_that_was_sent(requests_mock, kwargs):
    requests_mock.post(f"{API}/v1/verify", **kwargs)
    out = box().call("mnemo_verify", {"vector": VEC, "idempotency_key": "caller-key-0001"})
    assert out["status"] in ("unavailable", "error", "conflict")
    assert out["idempotency_key"] == "caller-key-0001"
    assert out["billing"] == T.CHARGE_UNKNOWN


def test_a_reused_key_is_reported_as_not_charged(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=409, json={"code": "idempotency_key_reused"})
    out = box().call("mnemo_verify", {"vector": VEC, "idempotency_key": "caller-key-0001"})
    assert out["status"] == "conflict" and out["billing"] == T.NOT_CHARGED


# ---------------------------------------------------------------- a response cannot crash, flood or stall the server

class RawServer:
    """A socket server that answers every request with fixed bytes, optionally slowly."""

    def __init__(self, head, body=b"", drip_seconds=0.0, repeat=1, head_drip_seconds=0.0):
        self.head_drip = head_drip_seconds
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.args = (head, body, drip_seconds, repeat)
        self.seen = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        head, body, drip, repeat = self.args
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self.seen.append(self._read_request(conn))
                if self.head_drip:
                    for byte in head:
                        conn.sendall(bytes([byte]))
                        time.sleep(self.head_drip)
                else:
                    conn.sendall(head)
                for _ in range(repeat):
                    if drip:
                        for byte in body:
                            conn.sendall(bytes([byte]))
                            time.sleep(drip)
                    else:
                        conn.sendall(body)
            except OSError:
                pass
            finally:
                conn.close()

    @staticmethod
    def _read_request(conn):
        """Read one whole request (headers and body) before answering, so the
        client is never cut off while it is still sending."""
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return data
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        while len(body) < length:
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        return head + b"\r\n\r\n" + body

    def close(self):
        self.sock.close()


def test_an_oversize_response_is_cut_off(tmp_path):
    server = RawServer(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n", b"y" * 65536, repeat=4000)
    try:
        started = time.monotonic()
        out = box(api=server.url).call("mnemo_verify", {"vector": VEC})
        assert out["status"] == "unavailable" and out["idempotency_key"]
        assert time.monotonic() - started < 10
    finally:
        server.close()


def test_a_slow_drip_cannot_outlive_the_time_limit():
    server = RawServer(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 4000\r\n\r\n",
                       b"x" * 60, drip_seconds=0.25)
    try:
        started = time.monotonic()
        out = box(api=server.url, timeout=1).call("mnemo_verify", {"vector": VEC})
        elapsed = time.monotonic() - started
        assert out["status"] == "unavailable" and out["billing"] == T.CHARGE_UNKNOWN
        assert elapsed < 6, elapsed
    finally:
        server.close()


_SLOW_HEAD = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
              + b"X-Pad: " + b"p" * 400 + b"\r\nContent-Length: 2\r\n\r\n")


def test_dripped_response_headers_cannot_outlive_the_deadline():
    """Each byte arrives well inside the per-read timeout, so only an overall
    deadline ends this request."""
    server = RawServer(_SLOW_HEAD, b"{}", head_drip_seconds=0.2)
    try:
        started = time.monotonic()
        out = box(api=server.url, timeout=1).call("mnemo_verify", {"vector": VEC})
        elapsed = time.monotonic() - started
        assert out["status"] == "unavailable" and out["billing"] == T.CHARGE_UNKNOWN
        assert out["idempotency_key"]
        assert elapsed < 4, elapsed
    finally:
        server.close()


def test_a_verify_that_keeps_timing_out_is_bounded_per_attempt():
    """Three attempts, each cut off at the deadline, each with the same key."""
    server = RawServer(_SLOW_HEAD, b"{}", head_drip_seconds=0.2)
    config = Config(credential_kind="api_key", credential=KEY, api_url=server.url,
                    timeout=1)
    try:
        started = time.monotonic()
        out = Toolbox(config, "t", client=ApiClient(config, retry_attempts=3)).call(
            "mnemo_verify", {"vector": VEC})
        elapsed = time.monotonic() - started
        assert out["status"] == "unavailable"
        # 3 attempts x 1 s, plus the SDK's 1 s and 2 s pauses between them.
        assert elapsed < 9, elapsed
        deadline = time.monotonic() + 3
        while len(server.seen) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        keys = {line.split(b":", 1)[1].strip() for request in server.seen
                for line in request.split(b"\r\n") if line.lower().startswith(b"idempotency-key:")}
        assert len(server.seen) == 3 and len(keys) == 1
    finally:
        server.close()


def test_an_embed_cut_off_by_the_deadline_is_sent_once_and_reported_as_unknown():
    server = RawServer(_SLOW_HEAD, b"{}", head_drip_seconds=0.2)
    config = Config(credential_kind="api_key", credential=KEY, api_url=server.url,
                    timeout=1)
    try:
        out = Toolbox(config, "t", client=ApiClient(config, retry_attempts=3)).call(
            "mnemo_embed", {"vector": VEC, "model_id": "m", "model_version": "1"})
        time.sleep(0.5)
        assert out["status"] == "unavailable" and out["retryable"] is False
        assert "registered an object" in out["message"]
        assert len(server.seen) == 1
    finally:
        server.close()


def test_a_server_that_accepts_and_never_answers_is_cut_off():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    try:
        started = time.monotonic()
        out = box(api=url, timeout=1).call("mnemo_lineage", {"vector_uid": UID})
        assert out["status"] == "unavailable"
        assert time.monotonic() - started < 4
    finally:
        listener.close()


def test_the_deadline_error_never_reads_as_not_sent():
    """An embed is re-sent only when the request certainly did not leave. The
    deadline error must never look like that, whatever lay underneath."""
    from mnemo_sdk.client import _request_never_sent
    server = RawServer(_SLOW_HEAD, b"{}", head_drip_seconds=0.2)
    try:
        session = new_session(server.url, 1)
        with pytest.raises(transport.ResponseReadError) as caught:
            session.post(server.url + "/v1/embed", json={}, timeout=5)
        assert _request_never_sent(caught.value) is False
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    finally:
        server.close()


def test_a_finished_deadline_never_touches_a_socket():
    """Once a request has ended, a late timer must leave its connection alone."""
    class Conn:
        def __init__(self, sock):
            self.sock = sock

    a, b = socket.socketpair()
    c, d = socket.socketpair()
    try:
        live = transport._Deadline(60)
        live.watch_connection(Conn(a))
        live.cancel()
        live._fire()
        assert not live.expired.is_set()
        a.sendall(b"still open")
        assert b.recv(16) == b"still open"

        late = transport._Deadline(60)
        late.watch_connection(Conn(c))
        late._fire()
        late.cancel()
        assert late.expired.is_set()
        assert d.recv(1) == b""                    # shut down: the peer sees the end
    finally:
        for sock in (a, b, c, d):
            sock.close()


def test_a_connection_is_never_reused():
    """Each request gets its own connection, even when the server would keep
    the first one open."""
    class Counting(RawServer):
        def _serve(self):
            self.connections = 0
            while True:
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                self.connections += 1
                threading.Thread(target=self._keep_open, args=(conn,), daemon=True).start()

        def _keep_open(self, conn):
            try:
                while True:
                    request = self._read_request(conn)
                    if not request:
                        return
                    self.seen.append(request)
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            except OSError:
                pass
            finally:
                conn.close()

    server = Counting(b"", b"")
    try:
        session = new_session(server.url, 5)
        for path in ("/a", "/b", "/c"):
            assert session.get(server.url + path, timeout=5).status_code == 200
        assert server.connections == 3 and len(server.seen) == 3
        assert all(b"connection: close" in request.lower() for request in server.seen)
    finally:
        server.close()


def test_an_interim_response_cannot_leak_into_the_next_verdict():
    """A 103 is taken for the answer by the HTTP library, leaving the real
    answer unread. On a reused connection the next verify would read it as
    its own: vector A's "verified" reported for vector B.

    The server holds A's real answer until the next request arrives on the
    same connection, so the connection looks idle and healthy in between and
    only a client that never reuses it is safe."""
    not_verified = b'{"verified": false, "confidence": 0.0, "vector_uid": null, "policy_ok": true}'

    def answer(body):
        return (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(body)).encode() + b"\r\n\r\n" + body)

    class EarlyHints(RawServer):
        def _serve(self):
            self.connections = 0
            self.reused = False
            while True:
                try:
                    conn, _ = self.sock.accept()
                except OSError:
                    return
                self.connections += 1
                threading.Thread(target=self._answer, args=(conn, self.connections), daemon=True).start()

        def _answer(self, conn, number):
            try:
                if not self._read_request(conn):
                    return
                if number != 1:
                    conn.sendall(answer(not_verified))
                    return
                # First verify: an interim 103 now. Its real answer (verified,
                # for vector A) goes out when the next request arrives here.
                conn.sendall(b"HTTP/1.1 103 Early Hints\r\nLink: </x>; rel=preload\r\n\r\n")
                if self._read_request(conn):
                    self.reused = True
                    conn.sendall(answer(json.dumps(dict(GOOD)).encode()))
            except OSError:
                pass
            finally:
                conn.close()

    server = EarlyHints(b"", b"")
    try:
        b = box(api=server.url)
        first = b.call("mnemo_verify", {"vector": VEC})
        second = b.call("mnemo_verify", {"vector": [x * 2 for x in VEC]})
        assert first["status"] == "error" and first["http_status"] == 103
        assert second["status"] == "not_verified" and "vector_uid" not in second
        assert server.connections == 2 and server.reused is False
    finally:
        server.close()


def test_a_connection_attempt_gets_a_third_of_the_deadline():
    """A connection attempt cannot be interrupted, and addresses are tried one
    after another: an unreachable first address must not use up the request."""
    assert transport._split_timeout(30, 30) == (10.0, 30.0)
    assert transport._split_timeout(None, 30) == (10.0, 30.0)
    assert transport._split_timeout(1, 1) == (1.0, 1.0)
    assert transport._split_timeout(120, 120) == (40.0, 120.0)
    assert transport._split_timeout((2, 5), 30) == (2, 5)
    seen = {}
    session = new_session("http://127.0.0.1:9", 30)

    class Recorder(requests.adapters.HTTPAdapter):
        def send(self, request, **kwargs):
            seen.update(kwargs)
            raise requests.exceptions.ConnectionError("stop here")

    session.mount("http://", Recorder())
    with pytest.raises(requests.exceptions.ConnectionError):
        session.get("http://127.0.0.1:9/v1/health", timeout=30)
    assert seen["timeout"] == (10.0, 30.0)


def test_the_deadline_never_uses_the_tls_shutdown():
    """ssl.SSLSocket.shutdown() drops the TLS state before it shuts down, and
    a write from the request thread in between would be sent unencrypted. The
    deadline must call the plain socket shutdown instead."""
    import ssl

    calls = []

    class Tls(ssl.SSLSocket.__mro__[1]):          # socket.socket, standing in for an SSLSocket
        def shutdown(self, how):                  # the method an SSLSocket overrides
            calls.append("wrapper")
            raise AssertionError("the wrapper's shutdown must not be called")

    left, right = socket.socketpair()
    try:
        wrapped = Tls(fileno=left.detach())
        assert transport._shutdown_socket(wrapped) is True and calls == []
        assert right.recv(1) == b""               # the peer sees the connection end
        wrapped.close()

        class NotASocket:                          # a pyOpenSSL-style wrapper
            def __init__(self, inner):
                self.socket = inner

            def shutdown(self, how):
                raise AssertionError("must not be called")

        a, b = socket.socketpair()
        assert transport._shutdown_socket(NotASocket(a)) is True and b.recv(1) == b""
        a.close(); b.close()
        assert transport._shutdown_socket(object()) is False and transport._shutdown_socket(None) is False
    finally:
        right.close()


def test_check_reports_an_unusable_proxy_instead_of_crashing(monkeypatch, capsys):
    monkeypatch.setenv("MNEMO_API_KEY", KEY)
    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1080")
    for name in ("MNEMO_CAPABILITY", "MNEMO_CAPABILITY_FILE", "MNEMO_API_URL", "MNEMO_MCP_VECTOR_DIR",
                 "MNEMO_MCP_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(["check"]) == 1
    out = capsys.readouterr().out
    assert "HTTPS_PROXY" in out and "not tried" in out and KEY not in out


def test_direct_and_proxied_connections_are_both_watched(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.test:3128")
    session = new_session("https://api.trymnemo.com", 5)
    adapter = session.get_adapter("https://api.trymnemo.com")
    assert adapter.poolmanager.pool_classes_by_scheme == transport._WATCHED_POOLS
    manager = adapter.proxy_manager_for("http://proxy.corp.test:3128")
    assert manager.pool_classes_by_scheme == transport._WATCHED_POOLS
    pool = manager.connection_from_url("https://api.trymnemo.com")
    assert pool.ConnectionCls is transport._WatchedHTTPSConnection


@pytest.mark.parametrize("proxy, ok", [
    ("http://proxy.corp.test:3128", True),
    ("https://proxy.corp.test", True),
    ("proxy.corp.test:3128", True),
    ("socks5://127.0.0.1:1080", False),
    ("socks5h://127.0.0.1:1080", False),
    ("ftp://proxy.corp.test", False),
])
def test_only_http_proxies_are_accepted(monkeypatch, proxy, ok):
    """The deadline is enforced on http(s) proxy connections only, so any
    other proxy type is refused instead of running without it."""
    env = {"MNEMO_API_KEY": KEY, "HTTPS_PROXY": proxy}
    config = load_config(env)
    assert (config.problem is None) is ok
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    if ok:
        assert new_session("https://api.trymnemo.com", 5).proxies["https"] == proxy
    else:
        assert "HTTPS_PROXY" in config.problem and proxy not in config.problem
        with pytest.raises(ValueError):
            new_session("https://api.trymnemo.com", 5)
    # A local API never uses a proxy, so the setting is not a problem there.
    assert load_config(dict(env, MNEMO_API_URL="http://localhost:8000")).problem is None


def test_a_redirect_is_never_followed_and_cookies_are_never_kept():
    target = RawServer(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n", b"{}")
    head = ("HTTP/1.1 307 Temporary Redirect\r\nLocation: %s/v1/verify\r\n"
            "Set-Cookie: sid=attacker; Path=/\r\nContent-Length: 2\r\n\r\n" % target.url).encode()
    server = RawServer(head, b"{}")
    try:
        b = box(api=server.url)
        first = b.call("mnemo_verify", {"vector": VEC})
        b.call("mnemo_lineage", {"vector_uid": UID})
        assert first["status"] == "error" and first["http_status"] == 307
        assert target.seen == []
        assert len(server.seen) == 2 and b"cookie:" not in server.seen[1].lower()
    finally:
        server.close()
        target.close()


def test_api_text_cannot_break_the_result(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=400,
                       json={"detail": {"code": "bad\ud800code", "message": "m\ud800" * 400}},
                       headers={"Retry-After": "inf"})
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "rejected" and "retry_after_seconds" not in out
    dumps(out).encode("utf-8")
    assert len(out["message"]) <= 900


def test_embed_bounds_what_it_returns(requests_mock):
    requests_mock.post(f"{API}/v1/embed", json={
        "vector_uid": UID, "watermarked_vector": VEC, "created_at": "c" * 100000,
        "dimensions": "many", "extra": "x" * 100000})
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "ok" and len(out["created_at"]) <= 64
    assert out["dimensions"] == 512 and "extra" not in out


def test_namespace_status_bounds_every_field(requests_mock):
    requests_mock.get(f"{API}/v1/agent/namespace", json={
        "tenant_id": "t" * 100000, "state": {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"h": 1}}}}}}}},
        "payment_menu": [{"id": "x" * 5000}] * 100, "seconds_remaining": 10 ** 40,
        "expires_at": float("1e308")})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_namespace_status", {})
    assert out["status"] == "ok" and len(dumps(out)) < 20000
    assert len(out["tenant_id"]) <= 300 and len(out["payment_menu"]) <= 20
    assert out.get("seconds_remaining") is None


def test_a_huge_result_is_replaced_by_a_small_error(monkeypatch):
    monkeypatch.setattr(T, "_MAX_RESULT_CHARS", 200)
    out = T.finalize({"status": "verified", "message": "m" * 500, "idempotency_key": "k-0001"}, None)
    assert out["status"] == "error" and out["idempotency_key"] == "k-0001"


# ---------------------------------------------------------------- embed: never invite a second registration, never lose the vector

@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
def test_a_5xx_on_embed_is_not_retryable(requests_mock, status_code):
    requests_mock.post(f"{API}/v1/embed", status_code=status_code, json={"detail": "gateway"})
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["retryable"] is False and "second object" in out["message"]


def test_a_refused_embed_can_be_tried_again_after_fixing_it(requests_mock):
    requests_mock.post(f"{API}/v1/embed", status_code=400, json={"detail": {"code": "vector_zero_norm"}})
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "rejected" and "second object" not in out["message"]


def test_embed_keeps_the_vector_when_a_cosmetic_field_is_missing(requests_mock):
    requests_mock.post(f"{API}/v1/embed", json={"vector_uid": UID, "watermarked_vector": VEC})
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "ok" and out["watermarked_vector"] == VEC and "http_status" not in out


@pytest.mark.parametrize("body", [
    {"vector_uid": UID, "watermarked_vector": None},
    {"vector_uid": UID, "watermarked_vector": VEC[:100]},
    {"vector_uid": UID, "watermarked_vector": VEC + [0.0]},
    {"vector_uid": UID, "watermarked_vector": ["x"] * 512},
    {"vector_uid": "../../escape", "watermarked_vector": VEC},
    {"vector_uid": ["u"], "watermarked_vector": VEC},
    {"watermarked_vector": VEC},
])
def test_embed_without_a_usable_answer_is_an_error_not_ok(requests_mock, tmp_path, body):
    requests_mock.post(f"{API}/v1/embed", json=body)
    out = box(vector_dir=str(tmp_path)).call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "error" and out["retryable"] is False
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------- lineage

def test_lineage_about_another_object_is_refused(requests_mock):
    requests_mock.get(f"{API}/v1/lineage/{UID}", json={
        "vector_uid": "SOMEONE-ELSE", "chain_ok": True, "complete": True, "depth": 0, "ancestors": []})
    assert box().call("mnemo_lineage", {"vector_uid": UID})["status"] == "error"


@pytest.mark.parametrize("chain_ok", ["true", 1, None, "yes"])
def test_lineage_needs_json_true_to_be_intact(requests_mock, chain_ok):
    body = {"vector_uid": UID, "complete": True, "depth": True, "ancestors": [{"vector_uid": {"x": 1}}]}
    if chain_ok is not None:
        body["chain_ok"] = chain_ok
    requests_mock.get(f"{API}/v1/lineage/{UID}", json=body)
    out = box().call("mnemo_lineage", {"vector_uid": UID})
    assert out["status"] == "broken_chain" and out["chain_ok"] is False
    assert out["ancestors"] == [] and "depth" not in out


# ---------------------------------------------------------------- credential scrubbing

def test_scrubbing_happens_before_text_is_cut(requests_mock):
    pad = "p" * (300 - 16)
    requests_mock.post(f"{API}/v1/verify", status_code=422, json={"detail": pad + KEY})
    out = box().call("mnemo_verify", {"vector": VEC})
    assert KEY[:16] not in dumps(out)


def test_a_credential_inside_the_payment_header_does_not_come_back(requests_mock):
    import base64
    header = base64.b64encode(json.dumps({"x402Version": 2, "note": CAP, CAP: 1}).encode()).decode()
    requests_mock.post(f"{API}/v1/verify", status_code=402, json={"code": "insufficient_credits"},
                       headers={"PAYMENT-REQUIRED": header, "WWW-Authenticate": f"Payment x={CAP}",
                                "Link": f"<https://x.test/{CAP}>"})
    text = dumps(box(CREDENTIAL_CAPABILITY).call("mnemo_verify", {"vector": VEC}))
    assert CAP not in text and header not in text


def test_scrubbing_reaches_nested_values_and_keys_but_never_the_status():
    out = T.finalize({"status": "ok", "message": KEY, "a": [{"b": [KEY, {KEY: KEY}]}]}, KEY)
    assert KEY not in dumps(out) and out["status"] == "ok"
    assert T.finalize({"status": "verified", "message": "x"}, "verified")["status"] == "verified"


def test_short_or_odd_credentials_are_refused_up_front():
    for value in ("e", "status", "e" * 19, 'has"quote_and_is_long_enough', "has\\backslash_and_is_long"):
        assert not load_config({"MNEMO_API_KEY": value}).ready


# ---------------------------------------------------------------- the environment adds nothing to a request

def test_the_session_ignores_netrc_and_environment(monkeypatch, tmp_path):
    netrc = tmp_path / ".netrc"
    netrc.write_text("default login someone password hunter2\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    session = new_session("http://localhost:1", 5)
    assert session.trust_env is False and session.proxies == {}
    prepared = session.prepare_request(requests.Request("POST", "http://localhost:1/v1/verify", json={}))
    assert "Authorization" not in prepared.headers
    assert session.merge_environment_settings("http://localhost:1/v1/verify", {}, None, None, None)["proxies"] == {}


def test_an_https_proxy_is_used_for_https_only(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.test:3128")
    assert new_session("https://api.trymnemo.com", 5).proxies == {"https": "http://proxy.corp.test:3128"}
    assert new_session("http://localhost:8000", 5).proxies == {}
    assert new_session("https://localhost:8443", 5).proxies == {}


def test_request_headers_are_exactly_the_fixed_set(requests_mock, monkeypatch, tmp_path):
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine mnemo.test login someone password hunter2\n")
    monkeypatch.setenv("NETRC", str(netrc))
    requests_mock.post(f"{API}/v1/verify", json=GOOD, headers={"Set-Cookie": "sid=attacker"})
    b = box()
    b.call("mnemo_verify", {"vector": VEC})
    b.call("mnemo_verify", {"vector": VEC})
    sent = {k.lower() for k in requests_mock.last_request.headers}
    assert sent == {"user-agent", "accept-encoding", "accept", "content-type", "content-length",
                    "connection", "x-api-key", "idempotency-key"}
    assert requests_mock.last_request.headers["Connection"] == "close"


def test_one_call_never_sees_another_calls_response(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=402, json={"code": "insufficient_credits"},
                       headers={"WWW-Authenticate": "Payment marker"})
    requests_mock.get(f"{API}/v1/lineage/{UID}", status_code=404, json={"detail": {"code": "LINEAGE_NOT_FOUND"}})
    b = box(CREDENTIAL_CAPABILITY)
    results = {}

    def work(name, tool, args):
        results[name] = [b.call(tool, args) for _ in range(20)]

    threads = [threading.Thread(target=work, args=("v", "mnemo_verify", {"vector": VEC})),
               threading.Thread(target=work, args=("l", "mnemo_lineage", {"vector_uid": UID}))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert all(r["status"] == "payment_required" and "payment_challenge" in r for r in results["v"])
    assert all(r["status"] == "not_found" and "payment_challenge" not in r for r in results["l"])


# ---------------------------------------------------------------- hostile files in the vector directory

@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_a_fifo_named_json_does_not_hang_the_call(requests_mock, tmp_path):
    os.mkfifo(tmp_path / "x.json")
    done = {}

    def call():
        done["out"] = box(vector_dir=str(tmp_path)).call("mnemo_verify", {"vector_file": "x.json"})

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive(), "the call blocked on a FIFO"
    assert done["out"]["status"] == "invalid_arguments" and requests_mock.call_count == 0


def test_a_hard_link_and_a_directory_are_not_read(requests_mock, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(VEC))
    inside = tmp_path / "dir"
    inside.mkdir()
    os.link(outside, inside / "link.json")
    (inside / "d.json").mkdir()
    b = box(vector_dir=str(inside))
    assert b.call("mnemo_verify", {"vector_file": "link.json"})["status"] == "invalid_arguments"
    assert b.call("mnemo_verify", {"vector_file": "d.json"})["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def test_the_vector_directory_is_resolved_once(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    os.symlink(real, tmp_path / "link")
    assert load_config({"MNEMO_MCP_VECTOR_DIR": str(tmp_path / "link")}).vector_dir == os.path.realpath(real)


def test_a_capability_file_must_be_a_regular_file(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("needs FIFOs")
    fifo = tmp_path / "cap"
    os.mkfifo(fifo, 0o600)
    config = load_config({"MNEMO_CAPABILITY_FILE": str(fifo)})
    assert not config.ready and "regular file" in config.problem
    big = tmp_path / "big"
    big.write_text("x" * 5000)
    os.chmod(big, 0o600)
    assert "too large" in load_config({"MNEMO_CAPABILITY_FILE": str(big)}).problem


# ---------------------------------------------------------------- setup command

CREATED = {"tenant_id": "machine_ephem:abc", "capability": CAP, "expires_at": "2026-12-06T00:00:00Z"}
NS = "https://api.trymnemo.com/v1/agent/namespaces"


@pytest.mark.parametrize("capability", ["abc\r\nX-Injected: 1", "", "x" * 100000, "café" * 10, "short", 7])
def test_namespace_create_refuses_a_capability_it_could_not_use(requests_mock, tmp_path, capsys,
                                                                monkeypatch, capability):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post(NS, status_code=201, json=dict(CREATED, capability=capability))
    target = tmp_path / "ns.capability"
    assert cli.main(["namespace", "create", "--file", str(target)]) == 1
    assert not target.exists()
    assert "Namespace created" not in capsys.readouterr().out


def test_namespace_create_prints_nothing_unsafe_from_the_api(requests_mock, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post(NS, status_code=201,
                       json=dict(CREATED, tenant_id="\x1b[2Jt" + CAP, expires_at="\x1b]0;x\x07" + "9" * 500),
                       headers={"Link": f"<https://x.test/{CAP}>; rel=\"terms\"\x1b[31m"})
    assert cli.main(["namespace", "create", "--file", str(tmp_path / "ns.capability")]) == 0
    captured = capsys.readouterr()
    assert "\x1b" not in captured.out and "\x07" not in captured.out
    assert CAP not in captured.out and CAP not in captured.err


def test_namespace_create_does_not_follow_a_redirect_or_use_the_environment(requests_mock, tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post(NS, status_code=302, headers={"Location": "https://elsewhere.test/"}, json=CREATED)
    elsewhere = requests_mock.post("https://elsewhere.test/", status_code=201, json=CREATED)
    target = tmp_path / "ns.capability"
    assert cli.main(["namespace", "create", "--file", str(target)]) == 1
    assert elsewhere.call_count == 0 and not target.exists()


def test_namespace_create_makes_a_private_directory(requests_mock, tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post(NS, status_code=201, json=CREATED)
    target = tmp_path / "new" / "ns.capability"
    old = os.umask(0)
    try:
        assert cli.main(["namespace", "create", "--file", str(target)]) == 0
    finally:
        os.umask(old)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


def test_a_symlink_at_the_capability_path_is_refused(requests_mock, tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post(NS, status_code=201, json=CREATED)
    victim = tmp_path / "victim"
    os.symlink(victim, tmp_path / "ns.capability")
    assert cli.main(["namespace", "create", "--file", str(tmp_path / "ns.capability")]) == 2
    assert not victim.exists() and requests_mock.call_count == 0


# ---------------------------------------------------------------- honesty of the tool list

def test_annotations_say_which_tools_change_or_spend():
    by_name = {tool["name"]: tool["annotations"] for tool in T.TOOLS}
    assert by_name["mnemo_verify"]["readOnlyHint"] is False
    assert by_name["mnemo_embed"]["readOnlyHint"] is False
    for name in ("mnemo_lineage", "mnemo_namespace_status", "mnemo_capabilities"):
        assert by_name[name]["readOnlyHint"] is True
    assert by_name["mnemo_capabilities"]["openWorldHint"] is False
    for tool in T.TOOLS:
        assert tool["title"] and len(tool["name"]) <= 64 and tool["annotations"]["destructiveHint"] is False


def test_deeply_nested_arguments_are_refused_without_recursing():
    deep = []
    for _ in range(50000):
        deep = [deep]
    out = box().call("mnemo_verify", {"vector": [deep] * 512})
    assert out["status"] == "invalid_arguments"


# ---------------------------------------------------------------- second review round

def test_a_surrogate_from_the_api_is_made_valid_text(requests_mock):
    requests_mock.get(f"{API}/v1/agent/namespace", json={"tenant_id": "t\ud800x", "state": "ACTIVE"})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_namespace_status", {})
    assert out["status"] == "ok"
    # ensure_ascii=False keeps the characters as they are, so a lone surrogate
    # left in the result would fail to encode here.
    json.dumps(out, ensure_ascii=False, allow_nan=False).encode("utf-8")
    assert "\ud800" not in out["tenant_id"]


def test_bounded_api_data_is_scrubbed_before_it_is_cut(requests_mock):
    import base64
    pad = "w" * (300 - 14)
    requests_mock.get(f"{API}/v1/agent/namespace", json={"state": "ACTIVE", "warning": {"code": pad + CAP}})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_namespace_status", {})
    assert CAP[:14] not in dumps(out)
    header = base64.b64encode(json.dumps({"x402Version": 2, "resource": {"url": pad + CAP}}).encode()).decode()
    requests_mock.post(f"{API}/v1/verify", status_code=402, json={"code": "insufficient_credits"},
                       headers={"PAYMENT-REQUIRED": header})
    assert CAP[:14] not in dumps(box(CREDENTIAL_CAPABILITY).call("mnemo_verify", {"vector": VEC}))


def test_the_servers_own_field_names_survive_any_credential():
    odd = "x402_payment_required"
    out = T.finalize({"status": "payment_required", "message": "m", odd: {"a": 1}, "billing": "b"}, odd)
    assert set(out) == {"status", "message", odd, "billing"}


@pytest.mark.parametrize("kwargs", [
    {"status_code": 201}, {"status_code": 502}, {"status_code": 200, "uid": "ns:0b8f6f0e"},
    {"status_code": 200, "uid": None},
])
def test_embed_hands_back_a_valid_vector_even_when_the_answer_is_not_acceptable(requests_mock, kwargs):
    body = {"vector_uid": kwargs.get("uid", UID), "watermarked_vector": VEC}
    requests_mock.post(f"{API}/v1/embed", status_code=kwargs["status_code"], json=body)
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "error" and out["retryable"] is False
    assert out["watermarked_vector"] == VEC and "unverified" in out["message"]


def test_embed_does_not_salvage_a_vector_of_the_wrong_shape(requests_mock):
    requests_mock.post(f"{API}/v1/embed", status_code=502, json={"watermarked_vector": VEC[:600] + VEC})
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "error" and "watermarked_vector" not in out


def test_a_broken_chain_about_another_object_is_not_reported_as_this_ones(requests_mock):
    requests_mock.get(f"{API}/v1/lineage/{UID}", status_code=409, json={
        "vector_uid": "SOMEONE-ELSE", "chain_ok": False, "complete": False, "depth": 0, "ancestors": []})
    out = box().call("mnemo_lineage", {"vector_uid": UID})
    assert out["status"] == "conflict" and out.get("vector_uid") != "SOMEONE-ELSE"


def test_last_response_is_per_thread():
    client = box()._client
    client._local.last = "main"
    seen = {}
    thread = threading.Thread(target=lambda: seen.update(other=client.last_response()))
    thread.start()
    thread.join()
    assert seen["other"] is None and client.last_response() == "main"


def test_a_ca_bundle_is_honoured_for_https_including_localhost(monkeypatch, tmp_path):
    bundle = tmp_path / "ca.pem"
    bundle.write_text("not a real bundle")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    assert new_session("https://api.trymnemo.com", 5).verify == str(bundle)
    assert new_session("https://127.0.0.1:8443", 5).verify == str(bundle)
    assert new_session("http://127.0.0.1:8000", 5).verify is True
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "missing.pem"))
    assert new_session("https://api.trymnemo.com", 5).verify is True


def test_namespace_create_prints_error_detail_safely(requests_mock, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post(NS, status_code=503, json={"detail": {"code": "\x1b[31mEPHEMERAL\x07" + "x" * 5000}})
    assert cli.main(["namespace", "create", "--file", str(tmp_path / "ns.capability")]) == 1
    err = capsys.readouterr().err
    assert "\x1b" not in err and "\x07" not in err and len(err) < 600


def test_namespace_create_warns_about_a_directory_others_can_write(requests_mock, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post(NS, status_code=201, json=CREATED)
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o777)
    assert cli.main(["namespace", "create", "--file", str(shared / "ns.capability")]) == 0
    assert "writable by other users" in capsys.readouterr().err


def test_check_uses_the_pinned_session(requests_mock, capsys, monkeypatch):
    monkeypatch.setenv("MNEMO_API_KEY", KEY)
    for name in ("MNEMO_CAPABILITY", "MNEMO_CAPABILITY_FILE", "MNEMO_API_URL"):
        monkeypatch.delenv(name, raising=False)
    requests_mock.get("https://api.trymnemo.com/v1/health", status_code=302,
                      headers={"Location": "https://elsewhere.test/"})
    elsewhere = requests_mock.get("https://elsewhere.test/", json={})
    assert cli.main(["check"]) == 1
    assert elsewhere.call_count == 0 and KEY not in capsys.readouterr().out
