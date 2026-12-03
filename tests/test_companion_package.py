"""The companion distribution ``mnemo-protocol-mcp`` (packages/mnemo-protocol-mcp).

It is an install name only: no code, one exact dependency on this SDK with its
``mcp`` extra, and the SDK's own command. These tests keep it that way and
keep its version in step. They read files from the repository checkout and
are skipped when the SDK is tested from an installed wheel.
"""

import pathlib
import re

import pytest

import mnemo_sdk

ROOT = pathlib.Path(__file__).resolve().parent.parent
COMPANION = ROOT / "packages" / "mnemo-protocol-mcp"

pytestmark = pytest.mark.skipif(
    not (COMPANION / "pyproject.toml").is_file(),
    reason="repository checkout only: the companion package is not part of the installed SDK",
)


def _pyproject(path):
    return (path / "pyproject.toml").read_text()


def _value(text, key):
    match = re.search(r'^%s\s*=\s*"([^"]+)"' % re.escape(key), text, re.M)
    assert match, key
    return match.group(1)


def test_same_version_and_exact_dependency():
    text = _pyproject(COMPANION)
    assert _value(text, "name") == "mnemo-protocol-mcp"
    assert _value(text, "version") == mnemo_sdk.__version__ == _value(_pyproject(ROOT), "version")
    # One dependency line, exactly this one.
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith("dependencies")]
    assert lines == ['dependencies = ["mnemo-protocol[mcp]==%s"]' % mnemo_sdk.__version__]


def test_same_command_as_the_sdk_and_no_other():
    scripts = re.search(r"^\[project\.scripts\]\n(.*?)(?:\n\[|\Z)", _pyproject(COMPANION), re.M | re.S).group(1)
    lines = [line.strip() for line in scripts.splitlines() if line.strip() and not line.startswith("#")]
    assert lines == ['mnemo-protocol-mcp = "mnemo_sdk.mcp:main"']
    assert 'mnemo-protocol-mcp = "mnemo_sdk.mcp:main"' in _pyproject(ROOT)


def test_it_holds_no_code():
    files = sorted(p.relative_to(COMPANION).as_posix() for p in COMPANION.rglob("*") if p.is_file())
    assert files == ["LICENSE", "README.md", "pyproject.toml"]
    assert "bypass-selection = true" in _pyproject(COMPANION)


def test_same_licence_as_the_sdk():
    assert (COMPANION / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
    assert _value(_pyproject(COMPANION), "license") == _value(_pyproject(ROOT), "license")
    assert "Private :: Do Not Upload" not in _pyproject(COMPANION)


def test_python_floor_is_the_mcp_sdk_floor():
    assert _value(_pyproject(COMPANION), "requires-python") == ">=3.10"
    assert "python_version >= '3.10'" in _pyproject(ROOT)
