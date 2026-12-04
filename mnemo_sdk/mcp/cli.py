"""Command line for Mnemo MCP.

``mnemo-protocol-mcp``                    serve over stdio (what an MCP client starts)
``mnemo-protocol-mcp check``              show the settings in use and reach the API
``mnemo-protocol-mcp namespace create``   create an accountless namespace and store its
                                 capability in a file only you can read

Only the first form speaks the protocol on stdout. The two helper commands are
for the person or script setting the server up; they are not tools and a
connected model cannot call them.
"""

import argparse
import datetime
import json
import os
import sys
from typing import List, Optional

import requests

from mnemo_sdk.mcp.config import (
    CREDENTIAL_NONE, ENV_API_KEY, ENV_API_URL, ENV_CAPABILITY_FILE, ENV_TIMEOUT,
    _clean_credential,
    load_config,
)
from mnemo_sdk.mcp.transport import new_session

_NAMESPACE_ROUTE = "/v1/agent/namespaces"
_HEALTH_ROUTE = "/v1/health"
_MIN_TTL_HOURS = 1
_MAX_TTL_HOURS = 72


def _shown(value, limit: int = 200, secret: str = "") -> str:
    """A string from the API, made safe to print: printable ASCII, bounded,
    and never the capability."""
    if not isinstance(value, str):
        return "?"
    if secret:
        value = value.replace(secret, "[not shown]")
    return "".join(ch if 0x20 <= ord(ch) <= 0x7E else "?" for ch in value[:limit])


def _version() -> str:
    from mnemo_sdk import __version__
    return __version__


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")


def _err(text: str) -> None:
    sys.stderr.write(text + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mnemo-protocol-mcp",
        description="Mnemo MCP: a local MCP server for the Mnemo API. "
                    "With no command it serves over stdio.",
    )
    parser.add_argument("--version", action="version", version=f"mnemo-protocol-mcp {_version()}")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="serve over stdio (the default)")
    commands.add_parser("check", help="show the settings in use and reach the API")
    namespace = commands.add_parser("namespace", help="accountless namespace setup")
    namespace_commands = namespace.add_subparsers(dest="namespace_command")
    create = namespace_commands.add_parser(
        "create", help="create a namespace and store its capability in a private file")
    create.add_argument("--ttl-hours", type=int, default=72,
                        help=f"lifetime in hours, {_MIN_TTL_HOURS} to {_MAX_TTL_HOURS} (default 72, the maximum)")
    create.add_argument("--file", default=None,
                        help="where to store the capability (default: a new file under "
                             "~/.config/mnemo-protocol-mcp/)")
    return parser


def _check() -> int:
    config = load_config()
    _out(f"mnemo-protocol-mcp {_version()}")
    _out(f"API:         {config.api_url}")
    if config.problem:
        _out(f"credential:  not usable: {config.problem}")
    elif config.credential_kind == CREDENTIAL_NONE:
        _out(f"credential:  none (set {ENV_API_KEY} or {ENV_CAPABILITY_FILE})")
    else:
        _out(f"credential:  {config.credential_kind} (value not shown)")
    _out(f"vector dir:  {config.vector_dir or 'off'}")
    if config.problem:
        _out("API reached: not tried (fix the settings above first)")
        return 1
    try:
        resp = new_session(config.api_url, config.timeout).get(
            config.api_url + _HEALTH_ROUTE, timeout=config.timeout)
        reachable = resp.status_code == 200
        _out(f"API reached: {'yes' if reachable else 'no (HTTP %d)' % resp.status_code}")
    except (requests.RequestException, ValueError) as exc:
        reachable = False
        _out(f"API reached: no ({type(exc).__name__})")
    return 0 if (config.ready and reachable) else 1


def _default_capability_path() -> str:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return os.path.join(os.path.expanduser("~"), ".config", "mnemo-protocol-mcp",
                        f"namespace-{stamp}.capability")


def _namespace_create(ttl_hours: int, file_arg: Optional[str]) -> int:
    if not _MIN_TTL_HOURS <= ttl_hours <= _MAX_TTL_HOURS:
        _err(f"--ttl-hours must be between {_MIN_TTL_HOURS} and {_MAX_TTL_HOURS}")
        return 2
    config = load_config({ENV_API_URL: os.environ.get(ENV_API_URL, ""),
                          ENV_TIMEOUT: os.environ.get(ENV_TIMEOUT, "")})
    if config.problem:
        _err(config.problem)
        return 2

    path = os.path.abspath(os.path.expanduser(file_arg)) if file_arg else _default_capability_path()
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if os.name == "posix" and os.stat(directory).st_mode & 0o022:
            _err(f"warning: {directory} is writable by other users")
        # Reserve the file first: the capability is returned once, so there
        # must be somewhere to put it before the namespace exists.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        _err(f"{path} already exists; choose another --file")
        return 2
    except OSError as exc:
        _err(f"cannot create {path} ({type(exc).__name__})")
        return 2

    created = False
    try:
        try:
            resp = new_session(config.api_url, config.timeout).post(
                config.api_url + _NAMESPACE_ROUTE,
                data=json.dumps({"ttl_seconds": ttl_hours * 3600, "agent_id": "mnemo-protocol-mcp"}),
                timeout=config.timeout,
            )
        except requests.RequestException as exc:
            _err(f"the Mnemo API could not be reached ({type(exc).__name__}); nothing was created")
            return 1
        try:
            body = resp.json()
        except ValueError:
            body = None
        capability = None
        if resp.status_code == 201 and isinstance(body, dict) \
                and isinstance(body.get("capability"), str):
            # The same check the server applies when it loads the file: a value
            # that could not be used later is not stored as if it could.
            capability, _problem = _clean_credential(body["capability"], "capability")
            if capability is None:
                _err("the Mnemo API created a namespace but returned a capability this "
                     "program cannot use; nothing was stored, and that namespace will "
                     "expire unused")
                return 1
        if capability is None:
            detail = ""
            if isinstance(body, dict):
                raw = body.get("detail")
                if isinstance(raw, dict):
                    detail = str(raw.get("code") or raw.get("message") or "")
                elif isinstance(raw, str):
                    detail = raw
            _err(f"the Mnemo API did not create a namespace (HTTP {resp.status_code}"
                 + (f": {_shown(detail)}" if detail else "") + ")")
            if resp.status_code == 429:
                _err("Namespace creation is limited per source address per hour; try later.")
            return 1
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            fd = -1
            handle.write(capability + "\n")
        created = True
    finally:
        if fd != -1:
            os.close(fd)
        if not created:
            try:
                os.unlink(path)
            except OSError:
                pass

    _out("Namespace created.")
    _out(f"  namespace:   {_shown(body.get('tenant_id'), 80, capability)}")
    _out(f"  expires at:  {_shown(body.get('expires_at'), 40, capability)}  (fixed; activity does not extend it)")
    _out(f"  capability:  stored in {path}  (readable by you only; not shown)")
    link = resp.headers.get("Link")
    if link:
        _out(f"  terms:       {_shown(link, 300, capability)}")
    _out("")
    _out("Add this to the server's environment in your MCP client and restart it:")
    _out(f"  {ENV_CAPABILITY_FILE}={path}")
    _out("")
    _out("Embedding, lineage and status are free. There is no free verification: a payer")
    _out("with its own wallet buys a 500-verification bundle for the namespace against")
    _out("the Mnemo API (5.00 USD), which also keeps it for 14 days. This server does not")
    _out("pay. Unfunded, the namespace and its data are removed at the expiry above.")
    _out("An account API key has a free trial instead: https://www.trymnemo.com/login")
    _out("The capability is a bearer credential: anyone holding the file can use the")
    _out("namespace until it expires.")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.command in (None, "serve"):
        from mnemo_sdk.mcp.server import run_stdio
        return run_stdio()
    if args.command == "check":
        return _check()
    if args.command == "namespace":
        if args.namespace_command == "create":
            return _namespace_create(args.ttl_hours, args.file)
        _err("usage: mnemo-protocol-mcp namespace create [--ttl-hours N] [--file PATH]")
        return 2
    return 2
