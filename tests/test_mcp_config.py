"""Mnemo MCP configuration and command line: credentials come from the
environment only, are validated as header values, and are never printed."""

import json
import os
import stat

import pytest

from mnemo_sdk.mcp import cli
from mnemo_sdk.mcp.config import (
    CREDENTIAL_API_KEY, CREDENTIAL_CAPABILITY, CREDENTIAL_NONE, load_config,
)

KEY = "mnemo_sk_test_0000000000000000"
CAP = "mnemo_eph_EXAMPLE_capability_value"


def test_no_credential_is_not_a_problem_but_not_ready():
    config = load_config({})
    assert config.credential_kind == CREDENTIAL_NONE and not config.ready and config.problem is None
    assert config.api_url == "https://api.trymnemo.com"


def test_api_key_and_capability_modes():
    assert load_config({"MNEMO_API_KEY": f"  {KEY}\n"}).credential == KEY
    config = load_config({"MNEMO_CAPABILITY": CAP})
    assert config.credential_kind == CREDENTIAL_CAPABILITY and config.ready


def test_both_credentials_is_a_problem_and_neither_is_used():
    config = load_config({"MNEMO_API_KEY": KEY, "MNEMO_CAPABILITY": CAP})
    assert not config.ready and "not both" in config.problem and config.credential is None


@pytest.mark.parametrize("value", [
    KEY + "\r\nX-Injected: x", KEY + "\nInjected: 1", "has space_in_a_long_value", "tab\there_in_a_long_value",
    "nul\x00byte_in_a_long_value", "caf\u00e9_in_a_long_value_here", "x" * 513, "short", "e" * 19,
    "quote\"inside_a_long_value", "back\\slash_inside_long_value", "semi;colon_inside_long_value",
])
def test_a_credential_that_is_not_a_plain_header_value_is_refused(value):
    config = load_config({"MNEMO_API_KEY": value})
    assert not config.ready and config.credential is None and config.problem


def test_the_credential_is_not_in_repr():
    assert KEY not in repr(load_config({"MNEMO_API_KEY": KEY}))


@pytest.mark.parametrize("url", [
    "http://api.trymnemo.com", "ftp://x.test", "https://user:pw@x.test", "https://x.test/v1",
    "https://x.test?a=1", "https://x.test#f", "notaurl", "https://", "http://[::1", "http://[",
    "http://localhost:99999", "http://localhost:evil.com", "http://localhost.evil.com",
    "http://127.0.0.1@evil.com", "http://evil.com\\@localhost", "HTTP://EVIL.COM",
    "http://localhost:80.evil.com", "http://local host",
])
def test_unsafe_api_urls_are_refused(url):
    config = load_config({"MNEMO_API_KEY": KEY, "MNEMO_API_URL": url})
    assert not config.ready and "MNEMO_API_URL" in config.problem
    assert config.api_url == "https://api.trymnemo.com"


@pytest.mark.parametrize("url", ["https://staging.example.test/", "http://localhost:8000",
                                 "http://127.0.0.1:8000"])
def test_https_and_localhost_urls_are_accepted(url):
    assert load_config({"MNEMO_API_KEY": KEY, "MNEMO_API_URL": url}).ready


def test_capability_file_must_be_private(tmp_path):
    path = tmp_path / "cap"
    path.write_text(CAP + "\n")
    os.chmod(path, 0o644)
    config = load_config({"MNEMO_CAPABILITY_FILE": str(path)})
    assert not config.ready and "chmod 600" in config.problem
    os.chmod(path, 0o600)
    config = load_config({"MNEMO_CAPABILITY_FILE": str(path)})
    assert config.ready and config.credential == CAP


def test_capability_file_problems(tmp_path):
    assert not load_config({"MNEMO_CAPABILITY_FILE": str(tmp_path / "missing")}).ready
    assert not load_config({"MNEMO_CAPABILITY_FILE": str(tmp_path)}).ready
    path = tmp_path / "cap"
    path.write_text(CAP)
    os.chmod(path, 0o600)
    both = load_config({"MNEMO_CAPABILITY_FILE": str(path), "MNEMO_CAPABILITY": CAP})
    assert not both.ready and "only one" in both.problem


def test_vector_dir_and_timeout_bounds(tmp_path):
    assert load_config({"MNEMO_MCP_VECTOR_DIR": str(tmp_path)}).vector_dir == os.path.realpath(tmp_path)
    assert load_config({"MNEMO_MCP_VECTOR_DIR": str(tmp_path / "nope")}).problem
    for bad in ("0", "121", "abc", "-5"):
        assert load_config({"MNEMO_MCP_TIMEOUT": bad}).problem
    assert load_config({"MNEMO_MCP_TIMEOUT": "60"}).timeout == 60


# ---------------------------------------------------------------- command line

CREATED = {"tenant_id": "machine_ephem:abc", "capability": CAP, "storage_class": "ephemeral",
           "durable": False, "state": "ACTIVE", "expires_at": "2026-12-06T00:00:00Z",
           "ttl_seconds": 259200}


def test_namespace_create_stores_the_capability_privately_and_never_prints_it(
        requests_mock, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post("https://api.trymnemo.com/v1/agent/namespaces", status_code=201, json=CREATED)
    target = tmp_path / "ns.capability"
    assert cli.main(["namespace", "create", "--file", str(target)]) == 0
    captured = capsys.readouterr()
    assert CAP not in captured.out and CAP not in captured.err
    assert target.read_text().strip() == CAP
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert f"MNEMO_CAPABILITY_FILE={target}" in captured.out
    sent = requests_mock.last_request
    assert json.loads(sent.body) == {"ttl_seconds": 259200, "agent_id": "mnemo-protocol-mcp"}
    assert "X-API-Key" not in sent.headers and "X-Mnemo-Capability" not in sent.headers
    assert load_config({"MNEMO_CAPABILITY_FILE": str(target)}).ready


@pytest.mark.parametrize("status_code,body", [
    (429, {"detail": "limit"}), (503, {"detail": {"code": "EPHEMERAL_CAPACITY_EXHAUSTED"}}),
    (404, {"detail": "not enabled"}), (201, {"tenant_id": "x"}), (201, "text"),
])
def test_namespace_create_failure_leaves_no_file(requests_mock, tmp_path, capsys, monkeypatch,
                                                 status_code, body):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    requests_mock.post("https://api.trymnemo.com/v1/agent/namespaces", status_code=status_code, json=body)
    target = tmp_path / "ns.capability"
    assert cli.main(["namespace", "create", "--file", str(target)]) == 1
    assert not target.exists()


def test_namespace_create_never_overwrites(requests_mock, tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMO_API_URL", raising=False)
    target = tmp_path / "ns.capability"
    target.write_text("existing")
    assert cli.main(["namespace", "create", "--file", str(target)]) == 2
    assert target.read_text() == "existing" and requests_mock.call_count == 0


def test_namespace_create_bounds_the_lifetime(requests_mock, tmp_path):
    assert cli.main(["namespace", "create", "--ttl-hours", "73", "--file", str(tmp_path / "a")]) == 2
    assert cli.main(["namespace", "create", "--ttl-hours", "0", "--file", str(tmp_path / "b")]) == 2
    assert requests_mock.call_count == 0


def test_check_shows_the_kind_and_never_the_value(requests_mock, capsys, monkeypatch):
    monkeypatch.setenv("MNEMO_API_KEY", KEY)
    for name in ("MNEMO_CAPABILITY", "MNEMO_CAPABILITY_FILE", "MNEMO_API_URL",
                 "MNEMO_MCP_VECTOR_DIR", "MNEMO_MCP_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    health = requests_mock.get("https://api.trymnemo.com/v1/health", json={"status": "healthy"})
    assert cli.main(["check"]) == 0
    out = capsys.readouterr().out
    assert "api_key" in out and KEY not in out
    assert "X-API-Key" not in health.last_request.headers


# ---------------------------------------------------------------- release metadata

def test_registry_metadata_matches_the_package_version():
    import pathlib
    import mnemo_sdk
    root = pathlib.Path(__file__).resolve().parent.parent
    path = root / "server.json"
    if not path.is_file():
        pytest.skip("server.json not present (installed package)")
    data = json.loads(path.read_text())
    package = data["packages"][0]
    assert data["version"] == mnemo_sdk.__version__ == package["version"]
    # A registry client runs `uvx <identifier>`: the identifier must be the
    # package that provides the command, with nothing else to add.
    assert package["identifier"] == "mnemo-protocol-mcp" and package["runtimeHint"] == "uvx"
    assert "runtimeArguments" not in package and "packageArguments" not in package
    assert package["transport"] == {"type": "stdio"} and package["registryType"] == "pypi"
    assert len(data["description"]) <= 100
    # The ownership marker the MCP registry looks for in the PyPI description
    # of the package it names.
    companion = root / "packages" / "mnemo-protocol-mcp" / "README.md"
    assert f"mcp-name: {data['name']}" in companion.read_text()
    secrets = [v for v in package["environmentVariables"] if v["name"] == "MNEMO_API_KEY"]
    assert secrets and secrets[0]["isSecret"] is True


def test_context7_rules_fit_the_length_limit():
    """Every rule stays within 255 characters, like the rules already here."""
    import pathlib
    path = pathlib.Path(__file__).resolve().parent.parent / "context7.json"
    if not path.is_file():
        pytest.skip("context7.json not present (installed package)")
    rules = json.loads(path.read_text())["rules"]
    assert rules and all(len(rule) <= 255 for rule in rules)
    assert any("mnemo-protocol-mcp" in rule for rule in rules)
