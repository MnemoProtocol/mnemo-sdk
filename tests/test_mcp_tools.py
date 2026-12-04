"""Mnemo MCP tools: behaviour, input bounds and the security properties the
adapter must keep. Pure Python; no MCP SDK and no network (requests-mock)."""

import base64
import json
import os
import stat

import pytest
import requests

from mnemo_sdk.mcp import tools as T
from mnemo_sdk.mcp.config import (
    CREDENTIAL_API_KEY, CREDENTIAL_CAPABILITY, Config, load_config,
)
from mnemo_sdk.mcp.tools import Toolbox
from mnemo_sdk.mcp.transport import ApiClient

API = "https://mnemo.test"
KEY = "mnemo_sk_test_0000000000000000"
CAP = "mnemo_eph_EXAMPLE_capability_value"
UID = "0b8f6f0e-7a51-4c1e-9d55-2f6a7f1f9a10"
OTHER_UID = "5d0c9a44-1c2b-4c55-8f0e-0a1b2c3d4e5f"
VEC = [0.001 * (i % 7 + 1) for i in range(512)]


def box(kind=CREDENTIAL_API_KEY, vector_dir=None):
    credential = KEY if kind == CREDENTIAL_API_KEY else CAP
    config = Config(kind, credential, API, vector_dir, 5)
    return Toolbox(config, "0.0.0-test", client=ApiClient(config, retry_attempts=1))


def verified_body(uid=UID):
    return {"verified": True, "confidence": 1.0, "vector_uid": uid, "policy_ok": True,
            "signals": {"method": "both"}, "lineage": None}


NEGATIVE = {"verified": False, "confidence": 0.0, "vector_uid": None, "policy_ok": False}


# ---------------------------------------------------------------- verify

def test_verify_true_is_verified_and_charged(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "verified"
    assert out["vector_uid"] == UID
    assert out["billing"] == T.CHARGED
    assert "signals" not in out


def test_verify_false_is_not_verified_and_charged(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json=NEGATIVE)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "not_verified"
    assert out["billing"] == T.CHARGED
    assert "vector_uid" not in out


def test_verify_expected_uid_match_and_mismatch(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    ok = box().call("mnemo_verify", {"vector": VEC, "expected_vector_uid": UID})
    assert ok["status"] == "verified" and ok["expected_match"] is True
    bad = box().call("mnemo_verify", {"vector": VEC, "expected_vector_uid": OTHER_UID})
    assert bad["status"] == "mismatch"
    assert bad["resolved_vector_uid"] == UID and bad["expected_vector_uid"] == OTHER_UID
    assert "vector_uid" not in bad


def test_verify_request_is_exactly_the_vector(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json=NEGATIVE)
    box().call("mnemo_verify", {"vector": VEC, "expected_vector_uid": UID})
    assert requests_mock.last_request.json() == {"vector": VEC}


@pytest.mark.parametrize("status_code,body,expected,billing", [
    (503, {"code": "verification_unavailable"}, "unavailable", T.NOT_CHARGED),
    (503, {"detail": "down"}, "unavailable", T.CHARGE_UNKNOWN),
    (500, {"detail": "boom"}, "error", T.CHARGE_UNKNOWN),
    (502, {}, "error", T.CHARGE_UNKNOWN),
    (401, {"detail": "Invalid API key"}, "unauthorized", T.NOT_CHARGED),
    (403, {"detail": "nope"}, "forbidden", T.NOT_CHARGED),
    (400, {"detail": {"code": "vector_zero_norm", "message": "zero"}}, "rejected", T.NOT_CHARGED),
    (413, {"detail": {"code": "REQUEST_BODY_TOO_LARGE"}}, "rejected", T.NOT_CHARGED),
    (422, {"detail": [{"loc": ["body", "vector"]}]}, "rejected", T.NOT_CHARGED),
    (410, {"detail": {"code": "EPHEMERAL_NAMESPACE_EXPIRED"}}, "expired", T.NOT_CHARGED),
    (429, {"detail": "slow down"}, "rate_limited", T.NOT_CHARGED),
])
def test_an_incomplete_check_is_never_not_verified(requests_mock, status_code, body, expected, billing):
    requests_mock.post(f"{API}/v1/verify", status_code=status_code, json=body)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == expected
    assert out["status"] not in ("verified", "not_verified")
    assert out["billing"] == billing
    assert out["idempotency_key"]


def test_409_in_progress_is_a_retryable_conflict(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=409, json={"code": "request_in_progress"})
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "conflict" and out["retryable"] is True


@pytest.mark.parametrize("exc", [requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout,
                                 requests.exceptions.ConnectionError])
def test_network_failure_is_unavailable(requests_mock, exc):
    requests_mock.post(f"{API}/v1/verify", exc=exc)
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "unavailable" and out["retryable"] is True
    assert out["billing"] == T.CHARGE_UNKNOWN


def test_redirect_is_not_followed(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=307,
                       headers={"Location": "https://elsewhere.test/v1/verify"})
    elsewhere = requests_mock.post("https://elsewhere.test/v1/verify", json=verified_body())
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] in ("unavailable", "error")
    assert elsewhere.call_count == 0


@pytest.mark.parametrize("body", [
    {"verified": True, "confidence": 1.0, "vector_uid": None, "policy_ok": True},
    {"verified": True, "vector_uid": UID},
    [1, 2, 3],
])
def test_a_malformed_success_is_an_error_not_a_verdict(requests_mock, body):
    requests_mock.post(f"{API}/v1/verify", json=body)
    assert box().call("mnemo_verify", {"vector": VEC})["status"] == "error"


def test_non_json_success_is_an_error(requests_mock):
    requests_mock.post(f"{API}/v1/verify", text="<html>ok</html>")
    assert box().call("mnemo_verify", {"vector": VEC})["status"] == "error"


def test_idempotency_key_is_sent_returned_and_reusable(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=503, json={"code": "verification_unavailable"})
    first = box().call("mnemo_verify", {"vector": VEC})
    sent = requests_mock.last_request.headers["Idempotency-Key"]
    assert first["idempotency_key"] == sent
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    second = box().call("mnemo_verify", {"vector": VEC, "idempotency_key": sent})
    assert requests_mock.last_request.headers["Idempotency-Key"] == sent
    assert second["idempotency_key"] == sent


def test_two_new_checks_never_share_a_key(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json=NEGATIVE)
    b = box()
    assert b.call("mnemo_verify", {"vector": VEC})["idempotency_key"] != \
        b.call("mnemo_verify", {"vector": VEC})["idempotency_key"]


# ---------------------------------------------------------------- payment

def test_402_with_capability_returns_the_challenge_and_pays_nothing(requests_mock):
    challenge = {"x402Version": 2, "accepts": [{"scheme": "exact", "network": "eip155:8453",
                                                "amount": "10000", "payTo": "0xabc"}]}
    header = base64.b64encode(json.dumps(challenge).encode()).decode()
    requests_mock.post(
        f"{API}/v1/verify", status_code=402,
        json={"code": "insufficient_credits", "terms_url": "https://www.trymnemo.com/terms"},
        headers={"PAYMENT-REQUIRED": header, "WWW-Authenticate": 'Payment id="x", method="tempo"'})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "payment_required"
    assert out["billing"] == T.NOT_CHARGED
    assert out["payment_challenge"]["x402_payment_required"] == challenge
    # The raw header is not repeated: nothing rides along inside an encoding.
    assert header not in json.dumps(out)
    assert "tempo" in out["payment_challenge"]["www_authenticate"]
    assert out["terms_url"].endswith("/terms")
    assert requests_mock.call_count == 1  # one request; no retry, no payment


def test_402_with_api_key_points_to_the_account(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=402, json={"code": "insufficient_credits"})
    out = box().call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "payment_required" and "payment_challenge" not in out
    assert "platform/billing" in out["message"] and "cannot pay" in out["message"]


@pytest.mark.parametrize("code", ["funded_credits_exhausted", "funded_window_ended"])
def test_a_funded_refusal_says_what_ended(requests_mock, code):
    requests_mock.post(f"{API}/v1/verify", status_code=402, json={"code": code})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "payment_required" and out["code"] == code
    assert out["billing"] == T.NOT_CHARGED and "bundle" in out["message"]


def test_an_expired_capability_says_so(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=401,
                       json={"detail": "Invalid or expired capability"})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "unauthorized" and "72 hours" in out["message"]


def test_undecodable_payment_header_is_passed_as_text(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=402, json={"code": "insufficient_credits"},
                       headers={"PAYMENT-REQUIRED": "not base64 !!"})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_verify", {"vector": VEC})
    assert out["payment_challenge"]["x402_payment_required_undecoded"] == "not base64 !!"
    assert "x402_payment_required" not in out["payment_challenge"]


@pytest.mark.parametrize("argument", ["payment", "payment_signature", "PAYMENT-SIGNATURE",
                                      "authorization", "wallet"])
def test_no_tool_accepts_a_payment_argument(requests_mock, argument):
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    out = box().call("mnemo_verify", {"vector": VEC, argument: "x"})
    assert out["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


# ---------------------------------------------------------------- identity and headers

EXPECTED_HEADERS = {"user-agent", "accept-encoding", "accept", "connection", "content-type",
                    "content-length", "idempotency-key"}


def test_api_key_request_headers_are_a_fixed_set(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json=NEGATIVE)
    box().call("mnemo_verify", {"vector": VEC})
    headers = {k.lower(): v for k, v in requests_mock.last_request.headers.items()}
    assert headers["x-api-key"] == KEY
    assert set(headers) - EXPECTED_HEADERS == {"x-api-key"}


def test_capability_request_never_sends_an_api_key_header(requests_mock):
    requests_mock.post(f"{API}/v1/verify", json=NEGATIVE)
    box(CREDENTIAL_CAPABILITY).call("mnemo_verify", {"vector": VEC})
    headers = {k.lower(): v for k, v in requests_mock.last_request.headers.items()}
    assert headers["x-mnemo-capability"] == CAP
    assert set(headers) - EXPECTED_HEADERS == {"x-mnemo-capability"}


@pytest.mark.parametrize("argument", [
    "tenant_id", "tenant", "namespace", "namespace_id", "account", "account_id", "api_key",
    "capability", "credential", "X-Custom-Header", "x_custom_header", "headers", "api_url",
    "request_id", "subject", "subject_proof", "parent", "authorization",
])
@pytest.mark.parametrize("tool", ["mnemo_verify", "mnemo_embed", "mnemo_lineage",
                                  "mnemo_namespace_status", "mnemo_capabilities"])
def test_no_tool_takes_an_identity_header_or_parent_argument(requests_mock, tool, argument):
    requests_mock.post(requests_mock_any(), json={})
    out = box().call(tool, {argument: "admin"})
    assert out["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def requests_mock_any():
    import re
    return re.compile(".*")


def test_schemas_are_closed_and_bounded():
    forbidden = {"tenant_id", "tenant", "namespace", "account", "api_key", "capability",
                 "payment", "parent", "request_id", "headers", "subject", "subject_proof"}
    for tool in T.TOOLS:
        schema = tool["inputSchema"]
        assert schema["additionalProperties"] is False, tool["name"]
        assert not forbidden & set(schema["properties"]), tool["name"]
        for name, prop in schema["properties"].items():
            if prop["type"] == "string":
                assert "maxLength" in prop, (tool["name"], name)
            if prop["type"] == "array":
                assert prop["minItems"] == 512 and prop["maxItems"] == 4096
    assert T.TOOL_NAMES == ("mnemo_verify", "mnemo_embed", "mnemo_lineage",
                            "mnemo_namespace_status", "mnemo_capabilities")


def test_schemas_are_valid_json_schema_and_agree_with_the_checks():
    jsonschema = pytest.importorskip("jsonschema")
    for tool in T.TOOLS:
        jsonschema.Draft202012Validator.check_schema(tool["inputSchema"])
        jsonschema.Draft202012Validator.check_schema(tool["outputSchema"])
    verify_schema = next(t for t in T.TOOLS if t["name"] == "mnemo_verify")["inputSchema"]
    validator = jsonschema.Draft202012Validator(verify_schema)
    assert validator.is_valid({"vector": VEC, "expected_vector_uid": UID})
    assert not validator.is_valid({"vector": VEC[:10]})
    assert not validator.is_valid({"vector": VEC, "tenant_id": "x"})
    assert not validator.is_valid({"vector": VEC, "expected_vector_uid": "../admin"})


def test_a_credential_echoed_by_the_api_is_scrubbed(requests_mock):
    requests_mock.post(f"{API}/v1/verify", status_code=400,
                       json={"detail": f"bad key {KEY} in request"})
    out = box().call("mnemo_verify", {"vector": VEC})
    assert KEY not in json.dumps(out)
    assert "[redacted]" in out["message"]


def test_capabilities_makes_no_request_and_shows_no_secret(requests_mock):
    out = box().call("mnemo_capabilities", {})
    assert requests_mock.call_count == 0
    assert out["status"] == "ok" and out["credential"]["configured"] == "api_key"
    assert KEY not in json.dumps(out)
    spends = {t["name"]: t["spends"] for t in out["tools"]}
    assert spends == {"mnemo_verify": True, "mnemo_embed": False, "mnemo_lineage": False,
                      "mnemo_namespace_status": False, "mnemo_capabilities": False}


def test_without_a_credential_every_tool_explains_and_nothing_is_sent(requests_mock):
    b = Toolbox(load_config({}), "0.0.0-test")
    for tool, args in (("mnemo_verify", {"vector": VEC}), ("mnemo_embed", {"vector": VEC, "model_id": "m"}),
                       ("mnemo_lineage", {"vector_uid": UID}), ("mnemo_namespace_status", {})):
        out = b.call(tool, args)
        assert out["status"] == "not_configured"
        assert "MNEMO_API_KEY" in out["message"]
    caps = b.call("mnemo_capabilities", {})
    assert caps["credential"]["ready"] is False and "get_started" in caps
    assert requests_mock.call_count == 0


def test_a_settings_problem_is_reported_not_guessed(requests_mock):
    b = Toolbox(load_config({"MNEMO_API_KEY": KEY, "MNEMO_CAPABILITY": CAP}), "0.0.0-test")
    out = b.call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "not_configured" and "not both" in out["message"]
    assert KEY not in json.dumps(out) and CAP not in json.dumps(out)
    assert requests_mock.call_count == 0


# ---------------------------------------------------------------- arguments

@pytest.mark.parametrize("arguments", [
    {},
    {"vector": VEC, "vector_file": "a.json"},
    {"vector": VEC[:511]},
    {"vector": VEC + [0.0] * 3585},
    {"vector": "0.1,0.2"},
    {"vector": [True] * 512},
    {"vector": ["0.1"] * 512},
    {"vector": [[0.1]] * 512},
    {"vector": [float("nan")] * 512},
    {"vector": [float("inf")] * 512},
    {"vector": [None] * 512},
    {"vector": {"0": 1}},
    {"vector": VEC, "expected_vector_uid": "../../admin"},
    {"vector": VEC, "expected_vector_uid": "a" * 129},
    {"vector": VEC, "expected_vector_uid": 7},
    {"vector": VEC, "idempotency_key": "has space"},
    {"vector": VEC, "idempotency_key": "x" * 256},
    {"vector": VEC, "idempotency_key": "line\nbreak"},
    {"vector": VEC, "idempotency_key": ""},
])
def test_bad_verify_arguments_are_refused_before_any_request(requests_mock, arguments):
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    out = box().call("mnemo_verify", arguments)
    assert out["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


@pytest.mark.parametrize("arguments", ["a string", ["a", "list"], 7, True])
def test_arguments_must_be_an_object(requests_mock, arguments):
    assert box().call("mnemo_verify", arguments)["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def test_unknown_tool_and_deep_nesting_do_not_raise(requests_mock):
    assert box().call("mnemo_admin", {})["status"] == "invalid_arguments"
    deep = []
    for _ in range(5000):
        deep = [deep]
    assert box().call("mnemo_verify", {"vector": deep})["status"] == "invalid_arguments"
    assert box().call("mnemo_verify", {"vector": VEC, "x" * 100000: 1})["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def test_a_handler_failure_is_an_error_result_not_an_exception(monkeypatch):
    b = box()

    def boom(*args, **kwargs):
        raise RuntimeError(f"internal detail {KEY}")

    monkeypatch.setitem(T.HANDLERS, "mnemo_verify", boom)
    out = b.call("mnemo_verify", {"vector": VEC})
    assert out["status"] == "error" and KEY not in json.dumps(out)
    assert "internal detail" not in out["message"]


# ---------------------------------------------------------------- embed

EMBED_BODY = {"vector_uid": UID, "watermarked_vector": VEC, "created_at": "2026-12-03T00:00:00Z",
              "dimensions": 512}


def test_embed_sends_no_parent_subject_or_request_id(requests_mock):
    requests_mock.post(f"{API}/v1/embed", json=EMBED_BODY)
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "text-embedding-3-small"})
    assert out["status"] == "ok" and out["vector_uid"] == UID
    assert out["watermarked_vector"] == VEC
    assert requests_mock.last_request.json() == {
        "vector": VEC, "model_id": "text-embedding-3-small", "model_version": "1.0"}


@pytest.mark.parametrize("arguments", [
    {"vector": VEC},
    {"vector": VEC, "model_id": ""},
    {"vector": VEC, "model_id": "m" * 257},
    {"vector": VEC, "model_id": "m", "model_version": "v" * 65},
    {"vector": VEC, "model_id": "m", "include_vector": "yes"},
    {"vector": VEC, "model_id": "m", "save_as": "out.json"},  # file access is off
    {"vector": VEC, "model_id": "bad\x00id"},
])
def test_bad_embed_arguments_are_refused_before_any_request(requests_mock, arguments):
    requests_mock.post(f"{API}/v1/embed", json=EMBED_BODY)
    assert box().call("mnemo_embed", arguments)["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def test_embed_with_unknown_outcome_is_sent_once_and_says_so(requests_mock):
    requests_mock.post(f"{API}/v1/embed", exc=requests.exceptions.ReadTimeout)
    config = Config(CREDENTIAL_API_KEY, KEY, API, None, 5)
    b = Toolbox(config, "t", client=ApiClient(config, retry_attempts=3))
    out = b.call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert requests_mock.call_count == 1
    assert out["status"] == "unavailable" and out["retryable"] is False
    assert "second object" in out["message"]


def test_embed_402_for_an_ended_trial_is_payment_required(requests_mock):
    requests_mock.post(f"{API}/v1/embed", status_code=402, json={"code": "insufficient_credits"},
                       headers={"Link": '<https://www.trymnemo.com/pricing>; rel="payment"'})
    out = box().call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "payment_required" and "pricing" in out["links"]


# ---------------------------------------------------------------- vector files

def test_embed_saves_privately_and_verify_reads_it_back(requests_mock, tmp_path):
    requests_mock.post(f"{API}/v1/embed", json=EMBED_BODY)
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    b = box(vector_dir=str(tmp_path))
    (tmp_path / "in.json").write_text(json.dumps(VEC))
    out = b.call("mnemo_embed", {"vector_file": "in.json", "model_id": "m"})
    assert out["status"] == "ok" and out["saved_to"] == f"{UID}.json"
    assert "watermarked_vector" not in out
    saved = tmp_path / f"{UID}.json"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert json.loads(saved.read_text())["watermarked_vector"] == VEC
    again = b.call("mnemo_verify", {"vector_file": f"{UID}.json", "expected_vector_uid": UID})
    assert again["status"] == "verified"
    assert requests_mock.last_request.json() == {"vector": VEC}


def test_embed_never_overwrites_and_refuses_before_registering(requests_mock, tmp_path):
    requests_mock.post(f"{API}/v1/embed", json=EMBED_BODY)
    (tmp_path / "keep.json").write_text("precious")
    out = box(vector_dir=str(tmp_path)).call(
        "mnemo_embed", {"vector": VEC, "model_id": "m", "save_as": "keep.json"})
    assert out["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0
    assert (tmp_path / "keep.json").read_text() == "precious"


def test_embed_returns_the_vector_when_saving_fails(requests_mock, tmp_path):
    requests_mock.post(f"{API}/v1/embed", json=EMBED_BODY)
    b = box(vector_dir=str(tmp_path))
    (tmp_path / f"{UID}.json").write_text("taken")
    out = b.call("mnemo_embed", {"vector": VEC, "model_id": "m"})
    assert out["status"] == "ok" and out["watermarked_vector"] == VEC
    assert "saved_to" not in out and "could not be saved" in out["message"]
    assert (tmp_path / f"{UID}.json").read_text() == "taken"


@pytest.mark.parametrize("name", [
    "../secret.json", "/etc/passwd", "sub/dir.json", "..json", ".hidden.json", "a.txt",
    "a.json/..", "a\\b.json", "con\x00.json", "x" * 200 + ".json", "~/x.json", "a b.json",
])
def test_file_names_cannot_leave_the_directory(requests_mock, tmp_path, name):
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    out = box(vector_dir=str(tmp_path)).call("mnemo_verify", {"vector_file": name})
    assert out["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def test_symlinks_are_not_followed(requests_mock, tmp_path):
    requests_mock.post(f"{API}/v1/verify", json=verified_body())
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "real.json").write_text(json.dumps(VEC))
    inside = tmp_path / "inside"
    inside.mkdir()
    os.symlink(outside / "real.json", inside / "link.json")
    out = box(vector_dir=str(inside)).call("mnemo_verify", {"vector_file": "link.json"})
    assert out["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


@pytest.mark.parametrize("content", [
    "not json", "[1, 2, NaN]", "[" + "1," * 10 + "1]", '{"vector": "x"}', '{"other": [1]}',
    "[" * 100000,
])
def test_bad_vector_files_are_refused(requests_mock, tmp_path, content):
    (tmp_path / "v.json").write_text(content)
    out = box(vector_dir=str(tmp_path)).call("mnemo_verify", {"vector_file": "v.json"})
    assert out["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def test_oversize_vector_file_is_refused(requests_mock, tmp_path):
    (tmp_path / "big.json").write_text("[" + "0.1," * 400000 + "0.1]")
    out = box(vector_dir=str(tmp_path)).call("mnemo_verify", {"vector_file": "big.json"})
    assert out["status"] == "invalid_arguments" and "larger" in out["message"]


def test_file_access_is_off_by_default(requests_mock):
    out = box().call("mnemo_verify", {"vector_file": "v.json"})
    assert out["status"] == "invalid_arguments" and "MNEMO_MCP_VECTOR_DIR" in out["message"]


# ---------------------------------------------------------------- lineage and namespace

def test_lineage_ok_and_encoded(requests_mock):
    requests_mock.get(f"{API}/v1/lineage/{UID}", json={
        "vector_uid": UID, "chain_ok": True, "complete": True, "depth": 1,
        "ancestors": [{"vector_uid": OTHER_UID, "relation": "chunk"}]})
    out = box().call("mnemo_lineage", {"vector_uid": UID})
    assert out["status"] == "ok" and out["chain_ok"] is True
    assert out["ancestors"] == [{"vector_uid": OTHER_UID, "relation": "chunk"}]


def test_lineage_not_found_covers_unknown_and_foreign(requests_mock):
    requests_mock.get(f"{API}/v1/lineage/{UID}", status_code=404,
                      json={"detail": {"code": "LINEAGE_NOT_FOUND"}})
    out = box().call("mnemo_lineage", {"vector_uid": UID})
    assert out["status"] == "not_found" and out["code"] == "LINEAGE_NOT_FOUND"


@pytest.mark.parametrize("status_code", [409, 200])
def test_a_chain_the_api_does_not_confirm_is_broken(requests_mock, status_code):
    requests_mock.get(f"{API}/v1/lineage/{UID}", status_code=status_code, json={
        "vector_uid": UID, "chain_ok": False, "complete": False, "depth": 0, "ancestors": [],
        "error": {"code": "HASH_MISMATCH", "message": "link failed"}})
    out = box().call("mnemo_lineage", {"vector_uid": UID})
    assert out["status"] == "broken_chain" and out["chain_ok"] is False
    assert out["chain_error"]["code"] == "HASH_MISMATCH"


@pytest.mark.parametrize("uid", ["../admin/config", "a/b", "a?x=1", "a#b", "%2e%2e", "", "a" * 129,
                                 " lead", "é", "a\nb"])
def test_lineage_identifier_cannot_change_the_path(requests_mock, uid):
    requests_mock.get(requests_mock_any(), json={})
    assert box().call("mnemo_lineage", {"vector_uid": uid})["status"] == "invalid_arguments"
    assert requests_mock.call_count == 0


def test_namespace_status_with_api_key_makes_no_request(requests_mock):
    out = box().call("mnemo_namespace_status", {})
    assert out["status"] == "not_applicable" and requests_mock.call_count == 0


def test_namespace_status_passes_the_payment_menu_as_data(requests_mock):
    menu = [{"id": "burst_500", "price_usd": "5.00", "credits": 500,
             "route": "POST /v1/agent/namespace/fund", "rails": []}]
    requests_mock.get(f"{API}/v1/agent/namespace", json={
        "tenant_id": "eph_x", "state": "ACTIVE", "expires_at": "2026-12-04T00:00:00Z",
        "seconds_remaining": 100, "payment_menu": menu, "status": "shadow", "new_field": 1,
        "billing": "from-api", "idempotency_key": "from-api", "verified": True})
    out = box(CREDENTIAL_CAPABILITY).call("mnemo_namespace_status", {})
    assert out["status"] == "ok" and out["payment_menu"] == menu
    # Only the fields of the public contract are returned; the API cannot add
    # one, least of all one that reads like this server's own.
    assert "new_field" not in out and out["message"].startswith("Namespace status")
    assert requests_mock.call_count == 1 and requests_mock.last_request.method == "GET"


# ---------------------------------------------------------------- two tenants

class FakeApi:
    """A stand-in API that keys everything by the credential it is sent."""

    def __init__(self, requests_mock):
        self.objects = {}
        self.seen = []
        requests_mock.post(f"{API}/v1/embed", json=self.embed)
        requests_mock.post(f"{API}/v1/verify", json=self.verify)
        import re
        requests_mock.get(re.compile(f"{API}/v1/lineage/.*"), json=self.lineage)

    def who(self, request):
        key = request.headers.get("X-API-Key")
        cap = request.headers.get("X-Mnemo-Capability")
        assert bool(key) != bool(cap), "exactly one credential per request"
        self.seen.append(key or cap)
        return key or cap

    def embed(self, request, context):
        owner = self.who(request)
        uid = f"00000000-0000-4000-8000-{len(self.objects):012d}"
        self.objects[uid] = (owner, request.json()["vector"])
        return {"vector_uid": uid, "watermarked_vector": request.json()["vector"],
                "created_at": "now", "dimensions": 512}

    def verify(self, request, context):
        owner = self.who(request)
        for uid, (who, vector) in self.objects.items():
            if who == owner and vector == request.json()["vector"]:
                return verified_body(uid)
        return NEGATIVE

    def lineage(self, request, context):
        owner = self.who(request)
        uid = request.path.rsplit("/", 1)[-1]
        if self.objects.get(uid, (None,))[0] != owner:
            context.status_code = 404
            return {"detail": {"code": "LINEAGE_NOT_FOUND"}}
        return {"vector_uid": uid, "chain_ok": True, "complete": True, "depth": 0, "ancestors": []}


def test_two_tenants_are_isolated(requests_mock):
    api = FakeApi(requests_mock)
    alice, bob = box(CREDENTIAL_API_KEY), box(CREDENTIAL_CAPABILITY)
    a_vec = VEC
    b_vec = [x + 0.5 for x in VEC]
    a_uid = alice.call("mnemo_embed", {"vector": a_vec, "model_id": "m"})["vector_uid"]
    b_uid = bob.call("mnemo_embed", {"vector": b_vec, "model_id": "m"})["vector_uid"]

    assert alice.call("mnemo_verify", {"vector": a_vec, "expected_vector_uid": a_uid})["status"] == "verified"
    assert bob.call("mnemo_verify", {"vector": b_vec, "expected_vector_uid": b_uid})["status"] == "verified"
    # Each tenant holding the other's vector, and even its identifier, gets nothing.
    assert bob.call("mnemo_verify", {"vector": a_vec})["status"] == "not_verified"
    assert bob.call("mnemo_verify", {"vector": a_vec, "expected_vector_uid": a_uid})["status"] == "not_verified"
    assert alice.call("mnemo_verify", {"vector": b_vec})["status"] == "not_verified"
    assert bob.call("mnemo_lineage", {"vector_uid": a_uid})["status"] == "not_found"
    assert alice.call("mnemo_lineage", {"vector_uid": b_uid})["status"] == "not_found"
    assert alice.call("mnemo_lineage", {"vector_uid": a_uid})["status"] == "ok"
    # Every request carried its own tenant's credential and nothing else.
    assert set(api.seen) == {KEY, CAP}
    assert KEY not in json.dumps(bob.call("mnemo_capabilities", {}))
