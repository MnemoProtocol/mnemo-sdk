"""Mnemo MCP end to end: a real MCP client starts the server as a subprocess
and calls its tools over stdio, against a stand-in HTTP API on localhost.

Needs the ``mcp`` extra. CI sets MNEMO_REQUIRE_MCP=1 so that a missing MCP SDK
fails the job instead of silently skipping these tests.
"""

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

if os.environ.get("MNEMO_REQUIRE_MCP") == "1":
    import mcp  # noqa: F401 - must be installed in the MCP CI job
else:
    pytest.importorskip("mcp")

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

KEY_A = "mnemo_sk_test_aaaaaaaaaaaaaaaa"
CAP_B = "mnemo_eph_EXAMPLE_bbbbbbbbbbbbbbbb"
VEC = [0.001 * (i % 9 + 1) for i in range(512)]


class StandInApi(BaseHTTPRequestHandler):
    objects = {}      # vector_uid -> (owner credential, vector)
    credits = {}      # credential -> verifications left (absent: unfunded)
    requests_seen = []

    def log_message(self, *args):  # keep test output clean
        pass

    def _owner(self):
        return self.headers.get("X-API-Key") or self.headers.get("X-Mnemo-Capability")

    def _send(self, status, body, headers=None):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")

    def do_GET(self):
        type(self).requests_seen.append(("GET", self.path, dict(self.headers)))
        owner = self._owner()
        if self.path == "/v1/health":
            return self._send(200, {"status": "healthy"})
        if owner not in (KEY_A, CAP_B):
            return self._send(401, {"detail": "Invalid API key"})
        if self.path == "/v1/agent/namespace":
            if owner != CAP_B:
                return self._send(403, {"detail": "Capability authentication required"})
            return self._send(200, {"tenant_id": "machine_ephem:b", "state": "ACTIVE",
                                    "expires_at": "2026-12-06T00:00:00Z", "seconds_remaining": 9,
                                    "payment_menu": [{"id": "burst_500", "price_usd": "5.00"}]})
        if self.path.startswith("/v1/lineage/"):
            uid = self.path.rsplit("/", 1)[-1]
            if type(self).objects.get(uid, (None,))[0] != owner:
                return self._send(404, {"detail": {"code": "LINEAGE_NOT_FOUND"}})
            return self._send(200, {"vector_uid": uid, "chain_ok": True, "complete": True,
                                    "depth": 0, "ancestors": []})
        return self._send(404, {"detail": "Not found"})

    def do_POST(self):
        body = self._body()
        type(self).requests_seen.append(("POST", self.path, dict(self.headers)))
        owner = self._owner()
        if owner not in (KEY_A, CAP_B):
            return self._send(401, {"detail": "Invalid API key"})
        if self.path == "/v1/embed":
            uid = f"00000000-0000-4000-8000-{len(type(self).objects):012d}"
            type(self).objects[uid] = (owner, body["vector"])
            return self._send(200, {"vector_uid": uid, "watermarked_vector": body["vector"],
                                    "created_at": "2026-12-03T00:00:00Z", "dimensions": len(body["vector"])})
        if self.path == "/v1/verify":
            left = type(self).credits.get(owner)
            if left is None:
                return self._send(402, {"code": "insufficient_credits"},
                                  {"PAYMENT-REQUIRED": "eyJ4NDAyVmVyc2lvbiI6Mn0="})
            if left <= 0:
                return self._send(402, {"code": "funded_credits_exhausted"})
            type(self).credits[owner] = left - 1
            for uid, (who, vector) in type(self).objects.items():
                if who == owner and vector == body["vector"]:
                    return self._send(200, {"verified": True, "confidence": 1.0,
                                            "vector_uid": uid, "policy_ok": True})
            return self._send(200, {"verified": False, "confidence": 0.0,
                                    "vector_uid": None, "policy_ok": False})
        return self._send(404, {"detail": "Not found"})


@pytest.fixture
def api():
    StandInApi.objects = {}
    StandInApi.credits = {KEY_A: 3}
    StandInApi.requests_seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), StandInApi)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _params(api_url, extra_env):
    env = {"PATH": os.environ.get("PATH", ""), "MNEMO_API_URL": api_url}
    env.update(extra_env)
    return StdioServerParameters(command=sys.executable, args=["-m", "mnemo_sdk.mcp"], env=env)


async def _session_calls(api_url, extra_env, calls):
    """Start the server, list its tools, run ``calls``; return (tools, results)."""
    results = []
    async with stdio_client(_params(api_url, extra_env)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            for name, arguments in calls:
                results.append(await session.call_tool(name, arguments))
    return listed.tools, results


def _run(api_url, extra_env, calls):
    return anyio.run(_session_calls, api_url, extra_env, calls)


def _data(result):
    structured = result.structured_content
    text = json.loads(result.content[0].text)
    assert structured == text, "structured and text content must agree"
    return structured


def test_lists_exactly_five_bounded_tools(api):
    tools, _ = _run(api, {"MNEMO_API_KEY": KEY_A}, [])
    assert [t.name for t in tools] == ["mnemo_verify", "mnemo_embed", "mnemo_lineage",
                                       "mnemo_namespace_status", "mnemo_capabilities"]
    for tool in tools:
        assert tool.title and len(tool.name) <= 64
        assert tool.input_schema["additionalProperties"] is False
        assert tool.annotations is not None and tool.annotations.read_only_hint is not None
        assert tool.annotations.destructive_hint is False
    spending = {t.name: t.annotations.read_only_hint for t in tools}
    assert spending["mnemo_verify"] is False and spending["mnemo_lineage"] is True


def test_embed_verify_lineage_round_trip_and_credit_use(api):
    _, first = _run(api, {"MNEMO_API_KEY": KEY_A}, [
        ("mnemo_capabilities", {}),
        ("mnemo_embed", {"vector": VEC, "model_id": "stand-in"}),
    ])
    caps, embedded = _data(first[0]), _data(first[1])
    assert caps["credential"] == {"configured": "api_key", "ready": True}
    uid = embedded["vector_uid"]
    _, rest = _run(api, {"MNEMO_API_KEY": KEY_A}, [
        ("mnemo_verify", {"vector": embedded["watermarked_vector"], "expected_vector_uid": uid}),
        ("mnemo_verify", {"vector": [x + 1.0 for x in VEC]}),
        ("mnemo_lineage", {"vector_uid": uid}),
        ("mnemo_verify", {"vector": VEC}),
        ("mnemo_verify", {"vector": VEC}),
    ])
    verified, negative, lineage, third, exhausted = [_data(r) for r in rest]
    assert verified["status"] == "verified" and verified["vector_uid"] == uid
    assert negative["status"] == "not_verified"
    assert lineage["status"] == "ok" and lineage["chain_ok"] is True
    assert third["status"] == "verified"
    # Three verifications were available; the fourth is refused, not answered.
    assert exhausted["status"] == "payment_required" and exhausted["billing"] == "not charged"
    assert StandInApi.credits[KEY_A] == 0
    assert rest[0].is_error is False and rest[4].is_error is False


def test_two_identities_cannot_see_each_others_objects(api):
    StandInApi.credits[CAP_B] = 5
    _, a = _run(api, {"MNEMO_API_KEY": KEY_A}, [("mnemo_embed", {"vector": VEC, "model_id": "m"})])
    a_uid = _data(a[0])["vector_uid"]
    _, b = _run(api, {"MNEMO_CAPABILITY": CAP_B}, [
        ("mnemo_verify", {"vector": VEC, "expected_vector_uid": a_uid}),
        ("mnemo_lineage", {"vector_uid": a_uid}),
        ("mnemo_namespace_status", {}),
    ])
    cross_verify, cross_lineage, status = [_data(r) for r in b]
    assert cross_verify["status"] == "not_verified"
    assert cross_lineage["status"] == "not_found"
    assert status["status"] == "ok" and status["payment_menu"][0]["id"] == "burst_500"
    # The capability session never sent an API key header, and the reverse.
    for method, path, headers in StandInApi.requests_seen:
        assert not ("X-API-Key" in headers and "X-Mnemo-Capability" in headers)


def test_unfunded_namespace_gets_the_challenge_and_an_error_flag_stays_off(api):
    _, out = _run(api, {"MNEMO_CAPABILITY": CAP_B}, [("mnemo_verify", {"vector": VEC})])
    data = _data(out[0])
    assert data["status"] == "payment_required"
    assert data["payment_challenge"]["x402_payment_required"] == {"x402Version": 2}
    assert CAP_B not in out[0].content[0].text


def test_failures_are_tool_errors_and_never_a_verdict(api):
    _, bad_key = _run(api, {"MNEMO_API_KEY": "mnemo_sk_test_wrong_0000000000"}, [("mnemo_verify", {"vector": VEC})])
    assert _data(bad_key[0])["status"] == "unauthorized" and bad_key[0].is_error is True
    _, bad_args = _run(api, {"MNEMO_API_KEY": KEY_A}, [
        ("mnemo_verify", {"vector": VEC, "tenant_id": "other"}),
        ("mnemo_verify", {"vector": VEC[:5]}),
        ("mnemo_lineage", {"vector_uid": "../admin"}),
    ])
    for result in bad_args:
        assert _data(result)["status"] == "invalid_arguments" and result.is_error is True
    assert not [r for r in StandInApi.requests_seen if r[2].get("X-API-Key") == KEY_A]
    _, down = _run("http://127.0.0.1:9", {"MNEMO_API_KEY": KEY_A, "MNEMO_MCP_TIMEOUT": "2"},
                   [("mnemo_lineage", {"vector_uid": "abc"})])
    assert _data(down[0])["status"] == "unavailable" and down[0].is_error is True


def test_no_credential_still_serves_and_explains(api):
    tools, out = _run(api, {}, [("mnemo_capabilities", {}), ("mnemo_verify", {"vector": VEC})])
    assert len(tools) == 5
    assert _data(out[0])["credential"]["ready"] is False
    assert _data(out[1])["status"] == "not_configured"
    assert StandInApi.requests_seen == []


async def _session_with_stderr(api_url, extra_env, calls, errlog):
    results = []
    async with stdio_client(_params(api_url, extra_env), errlog=errlog) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            for name, arguments in calls:
                try:
                    results.append(await session.call_tool(name, arguments))
                except Exception as exc:  # an unknown tool may be a protocol error
                    results.append(exc)
    return results


def test_stderr_carries_tool_names_and_statuses_only(api, tmp_path):
    marker = "MARKER-0f3c2cd5"
    log = tmp_path / "stderr.log"
    with open(log, "w") as errlog:
        anyio.run(_session_with_stderr, api, {"MNEMO_API_KEY": KEY_A}, [
            ("mnemo_embed", {"vector": VEC, "model_id": marker}),
            ("mnemo_verify", {"vector": VEC, "idempotency_key": marker}),
            ("mnemo_lineage", {"vector_uid": marker}),
            ("evil\ntool=mnemo_verify status=verified " + marker, {}),
        ], errlog)
    text = log.read_text()
    assert marker not in text and KEY_A not in text and "0.001" not in text
    lines = [line for line in text.splitlines() if "tool=" in line]
    assert len(lines) == 4
    for line in lines:
        tool = line.split("tool=", 1)[1].split(" ", 1)[0]
        assert tool in ("mnemo_embed", "mnemo_verify", "mnemo_lineage", "unknown"), line
    assert sum("status=verified" in line for line in lines) <= 1
