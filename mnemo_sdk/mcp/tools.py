"""The Mnemo MCP tools: definitions, input checks and handlers.

This module does not import the MCP SDK. Each handler takes plain arguments
and returns a plain ``dict`` whose ``status`` field is the one value to act on.
``server.py`` binds these to the protocol.

Rules every handler keeps:

* The identity is the configured credential. No tool takes an account, tenant
  or namespace argument, and no argument becomes a request header.
* A request that could not be completed is never reported as
  ``not_verified``. "The API said no" and "the API could not answer" are
  different statuses.
* Nothing here pays, signs or funds. When the API asks for payment the tool
  returns the API's own payment challenge as data and stops.
* The credential never appears in a result or a log line.
"""

import base64
import binascii
import json
import math
import os
import re
import stat
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from mnemo_sdk.errors import MnemoAPIError, MnemoValidationError
from mnemo_sdk.mcp.config import (
    CREDENTIAL_API_KEY,
    CREDENTIAL_CAPABILITY,
    CREDENTIAL_NONE,
    ENV_API_KEY,
    ENV_CAPABILITY,
    ENV_CAPABILITY_FILE,
    ENV_VECTOR_DIR,
    Config,
)
from mnemo_sdk.mcp.transport import ApiClient

SERVER_NAME = "mnemo-protocol-mcp"
SERVER_TITLE = "Mnemo Protocol MCP"

MIN_DIMENSIONS = 512
MAX_DIMENSIONS = 4096
_MAX_MODEL_ID_CHARS = 256
_MAX_MODEL_VERSION_CHARS = 64
_MAX_IDEMPOTENCY_KEY_CHARS = 255
_MAX_VECTOR_FILE_BYTES = 1048576
_MAX_MESSAGE_CHARS = 900
_MAX_CHALLENGE_CHARS = 16384
_MAX_RESULT_CHARS = 2097152
_MAX_RETRY_AFTER_SECONDS = 86400.0

_VECTOR_UID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,127}$")
_FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,119}\.json$")
_IDEMPOTENCY_KEY_RE = re.compile(r"^[\x21-\x7E]{1,255}$")

DOCS_URL = "https://www.trymnemo.com/docs"
SIGNUP_URL = "https://www.trymnemo.com/login"
BILLING_URL = "https://www.trymnemo.com/platform/billing"
AGENT_PROTOCOL_URL = "https://www.trymnemo.com/agent-protocol.md"

# Statuses. A caller acts on ``verified`` and treats every other value as
# "do not rely on this vector".
VERIFIED = "verified"
NOT_VERIFIED = "not_verified"
MISMATCH = "mismatch"
OK = "ok"
PAYMENT_REQUIRED = "payment_required"
NOT_CONFIGURED = "not_configured"
NOT_APPLICABLE = "not_applicable"
INVALID_ARGUMENTS = "invalid_arguments"
UNAUTHORIZED = "unauthorized"
FORBIDDEN = "forbidden"
REJECTED = "rejected"
NOT_FOUND = "not_found"
CONFLICT = "conflict"
EXPIRED = "expired"
BROKEN_CHAIN = "broken_chain"
RATE_LIMITED = "rate_limited"
UNAVAILABLE = "unavailable"
ERROR = "error"

ALL_STATUSES = (
    VERIFIED, NOT_VERIFIED, MISMATCH, OK, PAYMENT_REQUIRED, NOT_CONFIGURED,
    NOT_APPLICABLE, INVALID_ARGUMENTS, UNAUTHORIZED, FORBIDDEN, REJECTED,
    NOT_FOUND, CONFLICT, EXPIRED, BROKEN_CHAIN, RATE_LIMITED, UNAVAILABLE, ERROR,
)

CHARGED = "one verification consumed"
NOT_CHARGED = "not charged"
CHARGE_UNKNOWN = (
    "unknown: the request may have reached the API; repeat the call with the "
    "same idempotency_key and it is not counted twice"
)


class ArgumentError(Exception):
    """A tool argument was refused before any request was made."""


# ----------------------------------------------------------------------
# Tool definitions
# ----------------------------------------------------------------------

_VECTOR_SCHEMA = {
    "type": "array",
    "minItems": MIN_DIMENSIONS,
    "maxItems": MAX_DIMENSIONS,
    "items": {"type": "number"},
    "description": (
        f"The embedding vector, {MIN_DIMENSIONS} to {MAX_DIMENSIONS} finite numbers "
        "(a model with fewer than 512 dimensions is not supported). "
        "Use vector_file instead when file access is enabled: a vector does not "
        "need to pass through the conversation."
    ),
}

_VECTOR_FILE_SCHEMA = {
    "type": "string",
    "maxLength": 125,
    "pattern": _FILE_NAME_RE.pattern,
    "description": (
        "Name of a .json file inside the directory the user configured in "
        f"{ENV_VECTOR_DIR} (a file name, not a path). The file holds a JSON array "
        "of numbers, or an object with a `watermarked_vector` or `vector` array, "
        "such as a file written by mnemo_embed. Available only when "
        "mnemo_capabilities reports vector_files.enabled."
    ),
}

_OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string", "enum": list(ALL_STATUSES)},
        "message": {"type": "string"},
    },
    "additionalProperties": True,
}

TOOLS: Tuple[Dict[str, Any], ...] = (
    {
        "name": "mnemo_verify",
        "title": "Verify a vector",
        "description": (
            "Check whether an embedding vector resolves to an object registered to "
            "the configured Mnemo account or namespace. SPENDS: each completed check "
            "consumes one verification (0.01 USD or one prepaid credit), whether the "
            "answer is verified or not_verified. Act only on status `verified`. "
            "`not_verified` means attribution to one of your own registered objects "
            "could not be shown; it is not proof that the vector belongs to someone "
            "else. Any other status means the check did not complete and nothing "
            "about the vector is known. This tool never pays: when payment is "
            "needed it returns status `payment_required` with the API's payment "
            "challenge."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "vector": _VECTOR_SCHEMA,
                "vector_file": _VECTOR_FILE_SCHEMA,
                "expected_vector_uid": {
                    "type": "string",
                    "maxLength": 128,
                    "pattern": _VECTOR_UID_RE.pattern,
                    "description": (
                        "Optional. The vector_uid you stored when the vector was "
                        "embedded. When given, the result is `verified` only if the "
                        "vector resolves to exactly this object; a different object "
                        "is reported as `mismatch`."
                    ),
                },
                "idempotency_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": _MAX_IDEMPOTENCY_KEY_CHARS,
                    "pattern": _IDEMPOTENCY_KEY_RE.pattern,
                    "description": (
                        "Optional. Pass the idempotency_key returned by an earlier "
                        "call that ended `unavailable`, `conflict` or `error` to "
                        "repeat that same check without it being counted twice. "
                        "Leave it out for a new check."
                    ),
                },
            },
        },
        "annotations": {
            "readOnlyHint": False, "destructiveHint": False,
            "idempotentHint": False, "openWorldHint": True,
        },
    },
    {
        "name": "mnemo_embed",
        "title": "Register and watermark a vector",
        "description": (
            "Register an embedding vector with Mnemo and get back its vector_uid and "
            "a watermarked copy of the vector. Store the watermarked copy and use it "
            "in place of the original: it is the vector that verifies. Store the "
            "vector_uid as well. Each call registers a NEW object, so a failed call "
            "is not repeated automatically; check the result before calling again. "
            "Does not record a parent or derivation."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["model_id"],
            "properties": {
                "vector": _VECTOR_SCHEMA,
                "vector_file": _VECTOR_FILE_SCHEMA,
                "model_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": _MAX_MODEL_ID_CHARS,
                    "description": (
                        "Label for the model that produced the vector, for example "
                        "`text-embedding-3-small`. Declared by you; Mnemo does not "
                        "run or attest the model."
                    ),
                },
                "model_version": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": _MAX_MODEL_VERSION_CHARS,
                    "description": "Optional label for the model version. Default `1.0`.",
                },
                "save_as": {
                    "type": "string",
                    "maxLength": 125,
                    "pattern": _FILE_NAME_RE.pattern,
                    "description": (
                        "Optional .json file name for the result inside the configured "
                        "vector directory. Never overwrites: an existing name is "
                        "refused before anything is registered. Default: "
                        "`<vector_uid>.json`. Only when file access is enabled."
                    ),
                },
                "include_vector": {
                    "type": "boolean",
                    "description": (
                        "Return the watermarked vector in the result as well as "
                        "saving it. Default false when file access is enabled; "
                        "without file access the vector is always returned."
                    ),
                },
            },
        },
        "annotations": {
            "readOnlyHint": False, "destructiveHint": False,
            "idempotentHint": False, "openWorldHint": True,
        },
    },
    {
        "name": "mnemo_lineage",
        "title": "Read an object's lineage",
        "description": (
            "Read the recorded derivation chain of one of your own registered "
            "objects, parent first. Free and read-only. An object that is unknown and "
            "an object that belongs to someone else are both reported as `not_found`. "
            "`broken_chain` means a recorded link failed re-verification and the "
            "chain must not be relied on."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["vector_uid"],
            "properties": {
                "vector_uid": {
                    "type": "string",
                    "maxLength": 128,
                    "pattern": _VECTOR_UID_RE.pattern,
                    "description": "The vector_uid returned by mnemo_embed.",
                },
            },
        },
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": True,
        },
    },
    {
        "name": "mnemo_namespace_status",
        "title": "Namespace status",
        "description": (
            "Read the state of the configured accountless namespace: when it "
            "expires, how much storage is used, and what can be bought for it now "
            "(payment_menu). Free and read-only. Only for a namespace capability; "
            "with an account API key it reports `not_applicable`."
        ),
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": True,
        },
    },
    {
        "name": "mnemo_capabilities",
        "title": "What this server can do",
        "description": (
            "Describe this Mnemo MCP server: which credential is configured (never "
            "its value), the tools, what each costs, the input limits, whether file "
            "access is enabled, and how to get a credential. Makes no request and "
            "costs nothing. Call it first."
        ),
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": False,
        },
    },
)

for _tool in TOOLS:
    _tool["outputSchema"] = _OUTPUT_SCHEMA

TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)


# ----------------------------------------------------------------------
# Input checks
# ----------------------------------------------------------------------

def _check_keys(arguments: Dict[str, Any], tool: Dict[str, Any]) -> None:
    schema = tool["inputSchema"]
    unknown = sorted(set(arguments) - set(schema["properties"]))
    if unknown:
        raise ArgumentError(f"unknown argument(s): {', '.join(str(k)[:40] for k in unknown[:5])}")
    for name in schema.get("required", ()):
        if name not in arguments:
            raise ArgumentError(f"`{name}` is required")


def _check_string(arguments: Dict[str, Any], name: str, *, max_chars: int,
                  pattern: Optional["re.Pattern[str]"] = None) -> Optional[str]:
    if name not in arguments or arguments[name] is None:
        return None
    value = arguments[name]
    if not isinstance(value, str):
        raise ArgumentError(f"`{name}` must be a string")
    if not value or len(value) > max_chars:
        raise ArgumentError(f"`{name}` must be 1 to {max_chars} characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ArgumentError(f"`{name}` must not contain control characters")
    if pattern is not None and not pattern.fullmatch(value):
        raise ArgumentError(f"`{name}` is not in the accepted format")
    return value


def check_vector(values: Any) -> List[float]:
    """A list of ``MIN_DIMENSIONS``..``MAX_DIMENSIONS`` finite numbers."""
    if not isinstance(values, list):
        raise ArgumentError("the vector must be a JSON array of numbers")
    if not MIN_DIMENSIONS <= len(values) <= MAX_DIMENSIONS:
        raise ArgumentError(
            f"the vector has {len(values)} dimensions; {MIN_DIMENSIONS} to "
            f"{MAX_DIMENSIONS} are accepted"
        )
    out: List[float] = []
    for index, item in enumerate(values):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ArgumentError(f"vector[{index}] is not a number")
        try:
            number = float(item)
        except OverflowError:
            raise ArgumentError(f"vector[{index}] is out of range") from None
        if not math.isfinite(number):
            raise ArgumentError(f"vector[{index}] is not a finite number")
        out.append(number)
    return out


def _refuse_constant(token: str) -> None:
    raise ValueError(f"non-finite number {token}")


def _vector_path(config: Config, name: str) -> str:
    """Resolve ``name`` inside the configured directory, or refuse. Only a bare
    file name is accepted, so there is nothing to traverse."""
    if config.vector_dir is None:
        raise ArgumentError(
            f"file access is not enabled: the user has not set {ENV_VECTOR_DIR}. "
            "Pass the vector inline instead."
        )
    if not _FILE_NAME_RE.fullmatch(name) or os.path.basename(name) != name:
        raise ArgumentError("a vector file is a plain .json file name, not a path")
    return os.path.join(config.vector_dir, name)


def read_vector_file(config: Config, name: str) -> List[float]:
    path = _vector_path(config, name)
    # Non-blocking, so a FIFO or device with a .json name cannot hang the call;
    # then only a regular, singly linked file of bounded size is read.
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(path, flags)
    except OSError:
        raise ArgumentError(f"vector file `{name}` could not be opened") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ArgumentError(f"vector file `{name}` is not a regular file")
        if info.st_size > _MAX_VECTOR_FILE_BYTES:
            raise ArgumentError(
                f"vector file `{name}` is larger than {_MAX_VECTOR_FILE_BYTES} bytes")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_MAX_VECTOR_FILE_BYTES + 1)
    except OSError:
        raise ArgumentError(f"vector file `{name}` could not be read") from None
    finally:
        if fd != -1:
            os.close(fd)
    if len(raw) > _MAX_VECTOR_FILE_BYTES:
        raise ArgumentError(f"vector file `{name}` is larger than {_MAX_VECTOR_FILE_BYTES} bytes")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        raise ArgumentError(f"vector file `{name}` is not valid JSON") from None
    if isinstance(data, dict):
        for key in ("watermarked_vector", "vector"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    return check_vector(data)


def _one_vector(config: Config, arguments: Dict[str, Any]) -> List[float]:
    has_inline = arguments.get("vector") is not None
    has_file = arguments.get("vector_file") is not None
    if has_inline == has_file:
        raise ArgumentError("pass exactly one of `vector` and `vector_file`")
    if has_inline:
        return check_vector(arguments["vector"])
    name = _check_string(arguments, "vector_file", max_chars=125, pattern=_FILE_NAME_RE)
    return read_vector_file(config, name or "")


def _write_result_file(path: str, payload: Dict[str, Any]) -> None:
    """Create ``path`` (never replace it), readable by its owner only."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


# ----------------------------------------------------------------------
# Result helpers
# ----------------------------------------------------------------------

def _clip(text: Any, limit: int = _MAX_MESSAGE_CHARS) -> str:
    """Bound a string. Anything that is not a string becomes empty: values
    from the API are never rendered through ``str()``."""
    if not isinstance(text, str):
        return ""
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _result(status: str, message: str, **fields: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": status, "message": _clip(message)}
    out.update({key: value for key, value in fields.items() if value is not None})
    return out


def scrub(value: Any, secret: Optional[str]) -> Any:
    """Return ``value`` with every occurrence of the credential removed. The
    API does not echo credentials; this holds even if something upstream did."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, dict):
        return {scrub(k, secret): scrub(v, secret) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item, secret) for item in value]
    return value


def _api_text(client: ApiClient, value: Any, limit: int = 300) -> str:
    """Text that came from the API: scrubbed first, then bounded, so a
    credential cannot survive in part across the cut."""
    if not isinstance(value, str):
        return ""
    return _clip(scrub(value, client.secret), limit)


def _bounded(value: Any, depth: int = 0) -> Any:
    """A copy of API-supplied data limited in depth, width and string length."""
    if depth > 6:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < 2 ** 53 else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return _clip(value, 300)
    if isinstance(value, list):
        return [_bounded(item, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        return {_clip(key, 64): _bounded(item, depth + 1)
                for key, item in list(value.items())[:30] if isinstance(key, str)}
    return None


def _sanitize(value: Any, depth: int = 0) -> Any:
    """Make a result safe to serialise: finite numbers, valid text, bounded
    depth. A lone surrogate or a NaN from the API must not break the protocol."""
    if depth > 12:
        return None
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) < 2 ** 63 else None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {_sanitize(key, depth + 1): _sanitize(item, depth + 1)
                for key, item in value.items() if isinstance(key, str)}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth + 1) for item in value]
    return None


def finalize(result: Dict[str, Any], secret: Optional[str]) -> Dict[str, Any]:
    """Last step for every result: scrub, sanitise, bound. The adapter's own
    ``status`` is never rewritten by scrubbing."""
    status = result.get("status")
    key = result.get("idempotency_key")
    clean = _sanitize({name: scrub(value, secret) for name, value in result.items()}
                      if isinstance(result, dict) else None)
    if not isinstance(clean, dict) or status not in ALL_STATUSES:
        clean, status = {}, ERROR
    clean["status"] = status
    try:
        size = len(json.dumps(clean, allow_nan=False))
    except (ValueError, RecursionError, TypeError):
        size = _MAX_RESULT_CHARS + 1
    if size > _MAX_RESULT_CHARS:
        clean = _result(ERROR, "The answer could not be returned safely (too large or "
                               "malformed). Nothing about the vector is known.")
        if isinstance(key, str) and _IDEMPOTENCY_KEY_RE.fullmatch(key):
            clean["idempotency_key"] = key
            clean["billing"] = CHARGE_UNKNOWN
    return clean


def _decode_payment_required(header: str) -> Any:
    """The PAYMENT-REQUIRED header is base64 JSON. Return the decoded object,
    or None when it does not decode to an object."""
    text = header.strip()
    try:
        padded = text + "=" * (-len(text) % 4)
        decoded = json.loads(base64.b64decode(padded, validate=True).decode("utf-8"),
                             parse_constant=_refuse_constant)
    except (binascii.Error, ValueError, UnicodeDecodeError, RecursionError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _payment_fields(client: ApiClient) -> Dict[str, Any]:
    """What the API said about paying, as data. Nothing is paid here."""
    last = client.last_response()
    fields: Dict[str, Any] = {}
    if last is None:
        return fields
    challenge: Dict[str, Any] = {}
    if "PAYMENT-REQUIRED" in last.headers:
        decoded = _decode_payment_required(last.headers["PAYMENT-REQUIRED"])
        if decoded is not None:
            # The decoded object is what a payer needs; the raw header is not
            # repeated, so nothing rides along inside an encoding.
            challenge["x402_payment_required"] = _bounded(scrub(decoded, client.secret))
        else:
            challenge["x402_payment_required_undecoded"] = _api_text(
                client, last.headers["PAYMENT-REQUIRED"], _MAX_CHALLENGE_CHARS)
    if "WWW-Authenticate" in last.headers:
        challenge["www_authenticate"] = _api_text(
            client, last.headers["WWW-Authenticate"], _MAX_CHALLENGE_CHARS)
    if challenge:
        fields["payment_challenge"] = challenge
    if "Link" in last.headers:
        fields["links"] = _api_text(client, last.headers["Link"], 2000)
    if isinstance(last.body, dict):
        for key in ("terms_url", "terms_version", "privacy_url", "dpa_url"):
            if isinstance(last.body.get(key), str):
                fields[key] = _api_text(client, last.body[key], 300)
    return fields


# Payment refusals that buying one verification cannot fix.
_FUNDED_REFUSALS = {
    "funded_credits_exhausted": (
        "The namespace's prepaid verifications are used up. A payer with its own "
        "wallet buys another 500-verification bundle for it against the Mnemo API "
        "(POST /v1/agent/namespace/fund); this server cannot pay."
    ),
    "funded_window_ended": (
        "The namespace's funded window has ended. Its data is kept for a grace "
        "period; a payer with its own wallet buys a new bundle for it against the "
        "Mnemo API (POST /v1/agent/namespace/fund). This server cannot pay."
    ),
}


def _payment_message(client: ApiClient, has_challenge: bool, code: Optional[str]) -> str:
    if client.credential_kind == CREDENTIAL_API_KEY:
        return (
            "The account's free trial or plan has no verifications left. A person "
            f"with access to the account chooses a plan at {BILLING_URL}; this "
            "server cannot pay. Nothing was charged."
        )
    if code in _FUNDED_REFUSALS:
        return _FUNDED_REFUSALS[code] + " Nothing was charged."
    if has_challenge:
        return (
            "This namespace has no credit for this request, and this server holds no "
            "wallet and does not pay. Nothing was charged. Ways forward: (1) a payer "
            "with its own wallet buys a 500-verification bundle for the namespace "
            "against the Mnemo API (POST /v1/agent/namespace/fund, 5.00 USD), after "
            "which this tool verifies with no payment step; (2) the person who "
            f"installed this server switches it to an account API key ({SIGNUP_URL}), "
            "which includes a free trial. The API's payment challenge for a single "
            "0.01 USD verification is in payment_challenge, for a client that pays the "
            "Mnemo API directly."
        )
    return (
        "Payment is required and the API sent no payment challenge with this answer "
        "(for example, the namespace is too close to its expiry to be charged). "
        "Call mnemo_namespace_status to see its state and what can be bought. "
        "Nothing was charged."
    )


def _unauthorized_message(client: ApiClient) -> str:
    if client.credential_kind == CREDENTIAL_CAPABILITY:
        return (
            "The Mnemo API did not accept the namespace capability. The most likely "
            "cause is that the namespace has expired: an unfunded namespace lasts at "
            "most 72 hours and its data is then removed. The person who installed this "
            "server creates a new one (`mnemo-protocol-mcp namespace create`) or "
            f"switches to an account API key ({SIGNUP_URL})."
        )
    return (
        "The Mnemo API did not accept the API key: it is mistyped or revoked. The "
        f"person who installed this server sets a valid key in {ENV_API_KEY} "
        f"(created in the dashboard after signing in at {SIGNUP_URL})."
    )


def _api_error(client: ApiClient, exc: MnemoAPIError, *, verify: bool = False) -> Dict[str, Any]:
    """Map an API or network error to a result. Never to ``not_verified``."""
    status_code = exc.status_code if isinstance(exc.status_code, int) else 0
    code = _api_text(client, exc.server_code, 80) or None
    said = _api_text(client, exc.message, 300)
    common: Dict[str, Any] = {"http_status": status_code or None, "code": code}
    retry_after = exc.retry_after
    if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) \
            and math.isfinite(retry_after) and 0 <= retry_after <= _MAX_RETRY_AFTER_SECONDS:
        common["retry_after_seconds"] = round(float(retry_after), 1)
    if verify:
        common["idempotency_key"] = exc.idempotency_key

    if status_code == 0:
        return _result(
            UNAVAILABLE,
            "The Mnemo API could not be reached or did not answer in full: " + said,
            billing=CHARGE_UNKNOWN if verify else None,
            retryable=True if verify else bool(exc.retryable),
            **common,
        )
    if status_code == 402:
        fields = _payment_fields(client)
        return _result(
            PAYMENT_REQUIRED,
            _payment_message(client, "payment_challenge" in fields, code),
            billing=NOT_CHARGED, **common, **fields,
        )
    if status_code == 401:
        return _result(
            UNAUTHORIZED,
            _unauthorized_message(client),
            billing=NOT_CHARGED if verify else None, **common,
        )
    if status_code == 403:
        return _result(
            FORBIDDEN,
            "The configured credential may not do this: " + said,
            billing=NOT_CHARGED if verify else None, **common,
        )
    if status_code == 404:
        return _result(NOT_FOUND, said or "Not found.", **common)
    if status_code == 409:
        reused = code == "idempotency_key_reused"
        return _result(
            CONFLICT,
            ("That idempotency_key was already used for a different vector. Leave it "
             "out to make a new check." if reused else
             "The API refused the request as a conflict: " + said),
            billing=(NOT_CHARGED if reused else CHARGE_UNKNOWN) if verify else None,
            retryable=bool(exc.retryable), **common,
        )
    if status_code == 410:
        return _result(
            EXPIRED,
            "The namespace has expired: " + said,
            billing=NOT_CHARGED if verify else None, **common,
        )
    if status_code == 429:
        return _result(
            RATE_LIMITED, "The Mnemo API rate limit was reached; wait before calling again.",
            billing=NOT_CHARGED if verify else None, retryable=True, **common,
        )
    if status_code in (400, 413, 422):
        return _result(
            REJECTED, "The Mnemo API refused the request: " + said,
            billing=NOT_CHARGED if verify else None, **common,
        )
    if status_code == 503:
        not_charged = code == "verification_unavailable"
        return _result(
            UNAVAILABLE,
            "The Mnemo API could not complete the request right now: " + said,
            billing=(NOT_CHARGED if not_charged else CHARGE_UNKNOWN) if verify else None,
            retryable=True, **common,
        )
    return _result(
        ERROR,
        f"Unexpected answer from the Mnemo API (HTTP {status_code}): " + said,
        billing=CHARGE_UNKNOWN if verify else None,
        retryable=True if verify else bool(exc.retryable), **common,
    )


def _not_configured(config: Config) -> Dict[str, Any]:
    if config.problem:
        return _result(
            NOT_CONFIGURED,
            "This server's settings cannot be used: " + config.problem
            + ". The person who installed the server fixes its environment and restarts it.",
        )
    return _result(
        NOT_CONFIGURED,
        "No Mnemo credential is configured, so no request was made. The person who "
        f"installed this server sets {ENV_API_KEY} (an account API key with a free "
        f"trial, created after signing in at {SIGNUP_URL}) or {ENV_CAPABILITY_FILE} "
        f"(an accountless namespace capability; see {AGENT_PROTOCOL_URL}) in the "
        "server's environment and restarts it. A credential is never passed as a "
        "tool argument.",
        get_started=_get_started(),
    )


def _get_started() -> Dict[str, Any]:
    return {
        "recommended": "account_api_key",
        "account_api_key": {
            "who": "a person, in a browser (about two minutes)",
            "includes": "a free trial: up to 10,000 verifications in the first 30 days",
            "steps": [
                f"Sign in at {SIGNUP_URL} (Google, GitHub or an emailed link).",
                "Click \"Create my first API key\" and copy the key; it is shown once.",
                f"Set {ENV_API_KEY} in this server's environment and restart it.",
            ],
        },
        "accountless_namespace": {
            "who": "no account; needs a payer with a crypto wallet to verify",
            "limits": "an unfunded namespace and its data last at most 72 hours; "
                      "there is no free verification",
            "steps": [
                "Run `mnemo-protocol-mcp namespace create` once on this machine. It "
                "creates a namespace, stores its capability in a file only you can "
                "read, and prints the setting to add.",
                f"Set {ENV_CAPABILITY_FILE} to that file in this server's environment "
                "and restart it.",
                "Embedding, lineage and status are free. To verify, a payer with its "
                "own wallet first buys a 500-verification bundle for the namespace "
                "against the Mnemo API (5.00 USD); this server does not pay.",
            ],
            "reference": AGENT_PROTOCOL_URL,
        },
        "no_wallet_and_no_person": "There is no path: verifying needs either an "
                                   "account API key or a funded namespace.",
    }


# ----------------------------------------------------------------------
# Handlers
# ----------------------------------------------------------------------

def capabilities(config: Config, version: str) -> Dict[str, Any]:
    """Static description. No request, no secret."""
    kind = config.credential_kind if config.problem is None else CREDENTIAL_NONE
    out = _result(
        OK,
        "Mnemo MCP is a client of the public Mnemo API. It verifies whether a vector "
        "resolves to an object registered to your own account or namespace.",
        server={"name": SERVER_NAME, "title": SERVER_TITLE, "version": version},
        credential=dict(
            {"configured": kind, "ready": config.ready},
            **({"problem": config.problem} if config.problem else {}),
        ),
        api_url=config.api_url,
        tools=[
            {"name": "mnemo_verify",
             "cost": "one verification (0.01 USD or one prepaid credit) per completed check, "
                     "whether the answer is verified or not_verified",
             "spends": True},
            {"name": "mnemo_embed",
             "cost": "free with a namespace capability; per plan with an account API key",
             "spends": False},
            {"name": "mnemo_lineage", "cost": "free", "spends": False},
            {"name": "mnemo_namespace_status", "cost": "free", "spends": False},
            {"name": "mnemo_capabilities", "cost": "free, makes no request", "spends": False},
        ],
        limits={
            "vector_dimensions": {"min": MIN_DIMENSIONS, "max": MAX_DIMENSIONS},
            "vector_file_bytes": _MAX_VECTOR_FILE_BYTES,
            "model_id_chars": _MAX_MODEL_ID_CHARS,
        },
        vector_files={
            "enabled": config.vector_dir is not None,
            "how": (
                "Files are read from and written to one directory, by file name."
                if config.vector_dir is not None else
                f"Off. The user enables it by setting {ENV_VECTOR_DIR} to a directory."
            ),
        },
        results={
            "act_on": VERIFIED,
            "statuses": list(ALL_STATUSES),
            "rule": "Only `verified` means the vector resolved to your registered "
                    "object. `not_verified` is a completed check that could not show "
                    "attribution. Every other status means the check did not complete.",
        },
        not_provided=[
            "payment or wallet: this server never pays, signs or funds",
            "creating or funding a namespace as a tool",
            "recording a parent or derivation on embed",
            "acting as any identity other than the configured credential",
        ],
        documentation={"docs": DOCS_URL, "agent_protocol": AGENT_PROTOCOL_URL},
    )
    if not config.ready:
        out["get_started"] = _get_started()
    return out


def _valid_uid(value: Any) -> bool:
    return isinstance(value, str) and _VECTOR_UID_RE.fullmatch(value) is not None


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) < 2 ** 53
    return isinstance(value, float) and math.isfinite(value)


def verify(config: Config, client: ApiClient, arguments: Dict[str, Any]) -> Dict[str, Any]:
    vector = _one_vector(config, arguments)
    expected = _check_string(arguments, "expected_vector_uid", max_chars=128, pattern=_VECTOR_UID_RE)
    key = _check_string(arguments, "idempotency_key", max_chars=_MAX_IDEMPOTENCY_KEY_CHARS,
                        pattern=_IDEMPOTENCY_KEY_RE)
    if key is None:
        # Chosen here, before the request, so the same key is handed back for a
        # repeat on every path, including when no answer arrives.
        key = str(uuid.uuid4())

    def unknown(status: str, message: str) -> Dict[str, Any]:
        return _result(status, message + " Nothing about the vector is known.",
                       billing=CHARGE_UNKNOWN, idempotency_key=key, retryable=True)

    try:
        data = client.post_verify(vector, key)
    except MnemoAPIError as exc:
        exc.idempotency_key = key
        return _api_error(client, exc, verify=True)
    except Exception as exc:  # noqa: BLE001 - every path must hand the key back
        return unknown(UNAVAILABLE, f"The request to the Mnemo API failed ({type(exc).__name__}).")

    try:
        return _verdict(data, expected, key, unknown)
    except Exception as exc:  # noqa: BLE001 - every path must hand the key back
        return unknown(ERROR, f"The answer could not be read ({type(exc).__name__}).")


def _verdict(data: Dict[str, Any], expected: Optional[str], key: str,
             unknown: Callable[[str, str], Dict[str, Any]]) -> Dict[str, Any]:
    """Turn a 200 answer into a result. A verdict is taken only from a
    well-formed answer: `verified` must be the JSON value true or false, with
    the companions the public contract requires. A string, a number, a missing
    field or a contradictory body is not a verdict."""
    malformed = "The Mnemo API answered, but not with a well-formed verdict."
    verdict = data.get("verified")
    uid = data.get("vector_uid")
    confidence = data.get("confidence")
    if not _is_number(confidence):
        return unknown(ERROR, malformed)
    if verdict is False:
        if uid is not None:
            return unknown(ERROR, malformed)
        return _result(
            NOT_VERIFIED,
            "The check completed. Attribution to one of your registered objects could "
            "not be shown. This is not proof that the vector belongs to someone else.",
            billing=CHARGED, idempotency_key=key, expected_vector_uid=expected,
        )
    if verdict is not True or not _valid_uid(uid):
        return unknown(ERROR, malformed)
    if expected is not None and uid != expected:
        return _result(
            MISMATCH,
            "The vector resolved to one of your registered objects, but not to the "
            "one you expected. Do not treat it as the expected object.",
            resolved_vector_uid=uid, expected_vector_uid=expected,
            billing=CHARGED, idempotency_key=key,
        )
    policy_ok = data.get("policy_ok")
    return _result(
        VERIFIED,
        "The vector resolved to an object registered to your account or namespace."
        + ("" if expected is not None else
           " Compare vector_uid with the one you stored for this vector."),
        vector_uid=uid,
        expected_vector_uid=expected,
        expected_match=True if expected is not None else None,
        confidence=float(confidence),
        policy_ok=policy_ok if isinstance(policy_ok, bool) else None,
        billing=CHARGED, idempotency_key=key,
    )


_MAYBE_REGISTERED = (
    "The request may have reached the API and registered an object, but no usable "
    "answer arrived. It was not repeated, because a repeat would register a second "
    "object. "
)


def embed(config: Config, client: ApiClient, arguments: Dict[str, Any]) -> Dict[str, Any]:
    vector = _one_vector(config, arguments)
    model_id = _check_string(arguments, "model_id", max_chars=_MAX_MODEL_ID_CHARS)
    model_version = _check_string(arguments, "model_version", max_chars=_MAX_MODEL_VERSION_CHARS)
    save_as = _check_string(arguments, "save_as", max_chars=125, pattern=_FILE_NAME_RE)
    include_vector = arguments.get("include_vector")
    if include_vector is not None and not isinstance(include_vector, bool):
        raise ArgumentError("`include_vector` must be true or false")
    if model_id is None:
        raise ArgumentError("`model_id` is required")

    target: Optional[str] = None
    if save_as is not None:
        target = _vector_path(config, save_as)
        # Refused before anything is registered: an embed cannot be undone.
        if os.path.lexists(target):
            raise ArgumentError(f"`{save_as}` already exists; choose another name")

    try:
        data = client.post_embed(vector, model_id, model_version or "1.0")
    except MnemoAPIError as exc:
        out = _api_error(client, exc)
        code = exc.status_code if isinstance(exc.status_code, int) else 0
        never_sent = code == 0 and exc.retryable is True
        refused = code == 429 or 400 <= code < 500
        if not never_sent and not refused:
            # A network failure after sending, a 5xx or an unexpected status:
            # the object may exist.
            out["message"] = _clip(_MAYBE_REGISTERED + out["message"])
            out["retryable"] = False
            _salvage(client, vector, out)
        return out
    except Exception as exc:  # noqa: BLE001
        return _result(ERROR, _MAYBE_REGISTERED + f"({type(exc).__name__})", retryable=False)

    uid = data.get("vector_uid")
    try:
        watermarked = check_vector(data.get("watermarked_vector"))
    except ArgumentError:
        watermarked = None
    if not _valid_uid(uid) or watermarked is None or len(watermarked) != len(vector):
        out = _result(
            ERROR,
            "The Mnemo API answered, but without a usable vector_uid and watermarked "
            "vector. An object may have been registered. The call was not repeated.",
            vector_uid=uid if _valid_uid(uid) else None, retryable=False,
        )
        _salvage(client, vector, out)
        return out
    created_at = data.get("created_at")
    created_at = _clip(created_at, 64) if isinstance(created_at, str) else None

    record = {
        "vector_uid": uid,
        "watermarked_vector": watermarked,
        "created_at": created_at,
        "dimensions": len(watermarked),
        "model_id": model_id,
    }
    saved_to: Optional[str] = None
    save_problem: Optional[str] = None
    if config.vector_dir is not None:
        name = save_as or f"{uid}.json"
        try:
            path = target or _vector_path(config, name)
            _write_result_file(path, record)
            saved_to = name
        except (OSError, ArgumentError) as exc:
            save_problem = f"the result could not be saved as `{name}` ({type(exc).__name__})"

    inline = saved_to is None or include_vector is True
    message = "Registered. Store vector_uid, and use the watermarked vector in place of the original."
    if save_problem:
        message = (
            "Registered, but " + save_problem + ". The watermarked vector is in this "
            "result instead: store it now, it cannot be fetched again."
        )
    return _result(
        OK, message,
        vector_uid=uid,
        created_at=created_at,
        dimensions=len(watermarked),
        saved_to=saved_to,
        watermarked_vector=watermarked if inline else None,
    )


def _salvage(client: ApiClient, sent: List[float], out: Dict[str, Any]) -> None:
    """An embed cannot be repeated, so when an answer is not acceptable but does
    carry a valid watermarked vector of the right length, hand that vector back
    with the error instead of losing the only copy."""
    last = client.last_response()
    body = last.body if last is not None else None
    if not isinstance(body, dict):
        return
    try:
        watermarked = check_vector(body.get("watermarked_vector"))
    except ArgumentError:
        return
    if len(watermarked) != len(sent):
        return
    out["watermarked_vector"] = watermarked
    out["message"] = _clip(
        out["message"] + " The answer did carry a watermarked vector, returned here "
        "unverified: keep it, and confirm with mnemo_verify before relying on it.", 700)


def lineage(config: Config, client: ApiClient, arguments: Dict[str, Any]) -> Dict[str, Any]:
    vector_uid = _check_string(arguments, "vector_uid", max_chars=128, pattern=_VECTOR_UID_RE)
    if vector_uid is None:
        raise ArgumentError("`vector_uid` is required")

    try:
        data = client.lineage(vector_uid)
    except MnemoAPIError as exc:
        last = client.last_response()
        if exc.status_code == 409 and last is not None and isinstance(last.body, dict) \
                and last.body.get("chain_ok") is False \
                and last.body.get("vector_uid") == vector_uid:
            return _result(
                BROKEN_CHAIN,
                "A recorded link failed re-verification. Do not rely on this chain.",
                **_lineage_fields(client, last.body),
            )
        if exc.status_code == 404:
            return _result(
                NOT_FOUND,
                "No lineage for this vector_uid in your account or namespace: it is "
                "unknown, it is not yours, or lineage is not enabled.",
                http_status=404, code=_api_text(client, exc.server_code, 80) or None,
            )
        return _api_error(client, exc)

    if data.get("vector_uid") != vector_uid:
        return _result(ERROR, "The Mnemo API answered about a different object than the "
                              "one asked for. Do not rely on this answer.")
    if data.get("chain_ok") is not True:
        # A 200 that does not say the chain is intact is not treated as intact.
        return _result(
            BROKEN_CHAIN,
            "The API did not confirm this chain. Do not rely on it.",
            **_lineage_fields(client, data),
        )
    truncated = data.get("truncated") is True
    return _result(
        OK,
        "Every recorded link re-verified."
        + (" The read stopped at the depth limit before the root." if truncated else ""),
        **_lineage_fields(client, data),
    )


def _lineage_fields(client: ApiClient, data: Dict[str, Any]) -> Dict[str, Any]:
    ancestors = []
    raw = data.get("ancestors")
    if isinstance(raw, list):
        for item in raw[:256]:
            if isinstance(item, dict) and _valid_uid(item.get("vector_uid")):
                ancestors.append({
                    "vector_uid": item["vector_uid"],
                    "relation": _api_text(client, item.get("relation"), 64),
                })
    depth = data.get("depth")
    uid = data.get("vector_uid")
    fields: Dict[str, Any] = {
        "vector_uid": uid if _valid_uid(uid) else None,
        "chain_ok": data.get("chain_ok") is True,
        "complete": data.get("complete") is True,
        "depth": depth if isinstance(depth, int) and not isinstance(depth, bool)
        and 0 <= depth <= 100000 else None,
        "ancestors": ancestors,
    }
    if data.get("truncated") is True:
        fields["truncated"] = True
    error = data.get("error")
    if isinstance(error, dict):
        fields["chain_error"] = {
            "code": _api_text(client, error.get("code"), 80),
            "message": _api_text(client, error.get("message"), 300),
        }
    return fields


# The fields of the public NamespaceStatus contract. Only these are returned,
# each bounded; the API cannot add a field that reads like one of this server's own.
_NAMESPACE_FIELDS = (
    "tenant_id", "storage_class", "durable", "state", "expires_at", "seconds_remaining",
    "objects_used", "objects_limit", "bytes_used", "bytes_limit", "upgrade_available",
    "warning", "funded_until", "retained_until", "retained_seconds_remaining", "payment_menu",
)


def namespace_status(config: Config, client: ApiClient, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if client.credential_kind != CREDENTIAL_CAPABILITY:
        return _result(
            NOT_APPLICABLE,
            "This server is configured with an account API key. Namespace status "
            "exists only for an accountless namespace capability. Account usage and "
            "billing are in the Mnemo dashboard.",
        )
    try:
        data = client.namespace_status()
    except MnemoAPIError as exc:
        return _api_error(client, exc)
    fields = {key: _bounded(scrub(data[key], client.secret))
              for key in _NAMESPACE_FIELDS if key in data}
    return _result(
        OK,
        "Namespace status as reported by the Mnemo API. payment_menu lists what can "
        "be bought for this namespace now; this server does not buy it.",
        **fields,
    )


HANDLERS: Dict[str, Callable[[Config, ApiClient, Dict[str, Any]], Dict[str, Any]]] = {
    "mnemo_verify": verify,
    "mnemo_embed": embed,
    "mnemo_lineage": lineage,
    "mnemo_namespace_status": namespace_status,
}


class Toolbox:
    """Dispatches one tool call. Holds the configuration and, once a credential
    is configured, the one API client."""

    def __init__(self, config: Config, version: str,
                 client: Optional[ApiClient] = None) -> None:
        self.config = config
        self.version = version
        self._client = client
        if self._client is None and config.ready:
            self._client = ApiClient(config)

    def call(self, name: str, arguments: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Run tool ``name``. Always returns a serialisable result dict; never raises."""
        secret = self.config.credential
        try:
            result = self._call(name, arguments)
        except ArgumentError as exc:
            result = _result(INVALID_ARGUMENTS, str(exc))
        except MnemoValidationError as exc:
            result = _result(INVALID_ARGUMENTS, exc.message)
        except Exception as exc:  # noqa: BLE001 - the protocol loop must survive
            result = _result(
                ERROR,
                f"Mnemo MCP failed while handling the call ({type(exc).__name__}). "
                "Nothing about the vector is known.",
            )
        try:
            return finalize(result, secret)
        except Exception:  # noqa: BLE001
            return {"status": ERROR, "message": "The answer could not be returned safely."}

    def _call(self, name: str, arguments: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if name not in TOOL_NAMES:
            return _result(INVALID_ARGUMENTS, "unknown tool")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ArgumentError("arguments must be an object")
        tool = next(tool for tool in TOOLS if tool["name"] == name)
        _check_keys(arguments, tool)
        if name == "mnemo_capabilities":
            return capabilities(self.config, self.version)
        if self._client is None:
            return _not_configured(self.config)
        return HANDLERS[name](self.config, self._client, arguments)
