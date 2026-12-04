"""Configuration for Mnemo MCP, read once from the environment.

The server never takes a credential as a tool argument. The API key or the
namespace capability comes from the environment of the process that starts
the server (the MCP client's ``env`` block), and is sent only to the Mnemo API.
"""

import os
import re
import stat
from dataclasses import dataclass, field
from typing import Mapping, Optional
from urllib.parse import urlsplit

from mnemo_sdk.types import DEFAULT_API_URL

ENV_API_KEY = "MNEMO_API_KEY"
ENV_CAPABILITY = "MNEMO_CAPABILITY"
ENV_CAPABILITY_FILE = "MNEMO_CAPABILITY_FILE"
ENV_API_URL = "MNEMO_API_URL"
ENV_VECTOR_DIR = "MNEMO_MCP_VECTOR_DIR"
ENV_TIMEOUT = "MNEMO_MCP_TIMEOUT"

CREDENTIAL_API_KEY = "api_key"
CREDENTIAL_CAPABILITY = "capability"
CREDENTIAL_NONE = "none"

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_CREDENTIAL_CHARS = 512
_MIN_CREDENTIAL_CHARS = 20
# API keys and capabilities are made of these characters. Nothing that needs
# escaping in a header, in JSON or in a URL is accepted.
_CREDENTIAL_RE = re.compile(r"^[A-Za-z0-9._~+/=\-]+$")
_MAX_CAPABILITY_FILE_BYTES = 4096
_DEFAULT_TIMEOUT = 30
_MIN_TIMEOUT = 1
_MAX_TIMEOUT = 120


@dataclass(frozen=True)
class Config:
    """Resolved settings. ``problem`` is set when the environment cannot be
    used as it is; the server still starts and every tool explains why."""

    credential_kind: str = CREDENTIAL_NONE
    credential: Optional[str] = field(default=None, repr=False)
    api_url: str = DEFAULT_API_URL
    vector_dir: Optional[str] = None
    timeout: int = _DEFAULT_TIMEOUT
    problem: Optional[str] = None

    @property
    def ready(self) -> bool:
        return self.problem is None and self.credential_kind != CREDENTIAL_NONE


def _clean_credential(raw: Optional[str], name: str):
    """Return (value, problem). A credential is one line of visible ASCII: it
    is sent as an HTTP header value, so anything else is refused."""
    if raw is None:
        return None, None
    value = raw.strip()
    if not value:
        return None, None
    if len(value) > _MAX_CREDENTIAL_CHARS:
        return None, f"{name} is longer than {_MAX_CREDENTIAL_CHARS} characters"
    if len(value) < _MIN_CREDENTIAL_CHARS:
        return None, f"{name} is too short to be a Mnemo credential"
    if not _CREDENTIAL_RE.match(value):
        return None, (f"{name} must be a single line of letters, digits and "
                      "the characters . _ ~ + / = -")
    return value, None


def _read_capability_file(path: str):
    """Return (value, problem). The file must be a regular file that only its
    owner can read; a capability is a bearer credential."""
    try:
        info = os.stat(path)
    except OSError:
        return None, f"{ENV_CAPABILITY_FILE} does not point to a readable file"
    if not stat.S_ISREG(info.st_mode):
        return None, f"{ENV_CAPABILITY_FILE} must point to a regular file"
    if os.name == "posix" and info.st_mode & 0o077:
        return None, (
            f"{ENV_CAPABILITY_FILE} is readable by other users; "
            "restrict it to its owner (chmod 600)"
        )
    if info.st_size > _MAX_CAPABILITY_FILE_BYTES:
        return None, f"{ENV_CAPABILITY_FILE} is too large to be a capability"
    try:
        with open(path, "r", encoding="ascii") as handle:
            raw = handle.read(_MAX_CAPABILITY_FILE_BYTES + 1)
    except (OSError, UnicodeDecodeError):
        return None, f"{ENV_CAPABILITY_FILE} could not be read as text"
    return _clean_credential(raw, ENV_CAPABILITY_FILE)


def proxy_problem(proxy: Optional[str]) -> Optional[str]:
    """Why this proxy setting cannot be used, or None. Only http(s) proxies
    are supported: the request deadline is enforced on their connections."""
    if not proxy:
        return None
    if "://" not in proxy:
        return None  # host:port, which is read as an http proxy
    try:
        scheme = urlsplit(proxy).scheme.lower()
    except ValueError:
        return "HTTPS_PROXY is not a valid URL"
    if scheme not in ("http", "https"):
        return "HTTPS_PROXY must be an http:// or https:// proxy URL; other proxy types are not supported"
    return None


def https_proxy_from_env(api_url: str, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The proxy the session would use for this API URL, if any: the https
    proxy from the environment, for an https API that is not on this machine."""
    env = os.environ if environ is None else environ
    try:
        parts = urlsplit(api_url)
    except ValueError:
        return None
    if parts.scheme != "https" or (parts.hostname or "").lower() in _LOCAL_HOSTS:
        return None
    return env.get("HTTPS_PROXY") or env.get("https_proxy") or None


def _check_api_url(raw: Optional[str]):
    """Return (url, problem). The credential is only ever sent over https, or
    to this machine."""
    if raw is None or not raw.strip():
        return DEFAULT_API_URL, None
    url = raw.strip().rstrip("/")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port  # raises ValueError for a port that is not a valid number
    except ValueError:
        return DEFAULT_API_URL, f"{ENV_API_URL} is not a valid URL"
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in url) or "\\" in url:
        return DEFAULT_API_URL, f"{ENV_API_URL} is not a valid URL"
    if parts.scheme not in ("https", "http") or not host:
        return DEFAULT_API_URL, f"{ENV_API_URL} must be an https URL"
    if parts.username or parts.password or parts.query or parts.fragment:
        return DEFAULT_API_URL, f"{ENV_API_URL} must not carry credentials, a query or a fragment"
    if parts.path not in ("", "/"):
        return DEFAULT_API_URL, f"{ENV_API_URL} must not include a path"
    if parts.scheme == "http" and host not in _LOCAL_HOSTS:
        return DEFAULT_API_URL, f"{ENV_API_URL} must use https (http is accepted for localhost only)"
    return url, None


def _check_vector_dir(raw: Optional[str]):
    """Return (real path, problem). File access is off unless this is set."""
    if raw is None or not raw.strip():
        return None, None
    if os.name != "posix":
        # The private-file and no-symlink guarantees rest on POSIX semantics.
        return None, f"{ENV_VECTOR_DIR} is supported on macOS and Linux only"
    path = os.path.realpath(os.path.expanduser(raw.strip()))
    if not os.path.isdir(path):
        return None, f"{ENV_VECTOR_DIR} is not an existing directory"
    return path, None


def _check_timeout(raw: Optional[str]):
    if raw is None or not raw.strip():
        return _DEFAULT_TIMEOUT, None
    try:
        value = int(raw.strip())
    except ValueError:
        return _DEFAULT_TIMEOUT, f"{ENV_TIMEOUT} must be a whole number of seconds"
    if not _MIN_TIMEOUT <= value <= _MAX_TIMEOUT:
        return _DEFAULT_TIMEOUT, f"{ENV_TIMEOUT} must be between {_MIN_TIMEOUT} and {_MAX_TIMEOUT}"
    return value, None


def load_config(environ: Optional[Mapping[str, str]] = None) -> Config:
    """Build a ``Config`` from the environment. Never raises: a setting that
    cannot be used becomes ``Config.problem``."""
    env = os.environ if environ is None else environ
    problems = []

    api_key, problem = _clean_credential(env.get(ENV_API_KEY), ENV_API_KEY)
    if problem:
        problems.append(problem)

    capability, problem = _clean_credential(env.get(ENV_CAPABILITY), ENV_CAPABILITY)
    if problem:
        problems.append(problem)

    capability_file = (env.get(ENV_CAPABILITY_FILE) or "").strip()
    if capability_file:
        if capability is not None:
            problems.append(f"set only one of {ENV_CAPABILITY} and {ENV_CAPABILITY_FILE}")
        else:
            capability, problem = _read_capability_file(os.path.expanduser(capability_file))
            if problem:
                problems.append(problem)

    if api_key is not None and capability is not None:
        problems.append(
            f"set either {ENV_API_KEY} or a namespace capability, not both: "
            "the server acts as exactly one identity"
        )

    api_url, problem = _check_api_url(env.get(ENV_API_URL))
    if problem:
        problems.append(problem)
    vector_dir, problem = _check_vector_dir(env.get(ENV_VECTOR_DIR))
    if problem:
        problems.append(problem)
    timeout, problem = _check_timeout(env.get(ENV_TIMEOUT))
    if problem:
        problems.append(problem)
    problem = proxy_problem(https_proxy_from_env(api_url, env))
    if problem:
        problems.append(problem)

    if problems:
        return Config(api_url=api_url, vector_dir=vector_dir, timeout=timeout,
                      problem="; ".join(problems))
    if api_key is not None:
        return Config(CREDENTIAL_API_KEY, api_key, api_url, vector_dir, timeout)
    if capability is not None:
        return Config(CREDENTIAL_CAPABILITY, capability, api_url, vector_dir, timeout)
    return Config(api_url=api_url, vector_dir=vector_dir, timeout=timeout)
