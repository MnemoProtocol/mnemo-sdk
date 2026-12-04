"""Binds the Mnemo MCP tools to the Model Context Protocol over stdio.

This is the only module that imports the official ``mcp`` package, which the
``mcp`` extra installs: ``pip install "mnemo-protocol[mcp]"``.
"""

import json
import logging
import sys
from typing import Any, Dict, Optional

from mnemo_sdk.mcp.config import Config, load_config
from mnemo_sdk.mcp.tools import (
    BROKEN_CHAIN, MISMATCH, NOT_APPLICABLE, NOT_FOUND, NOT_VERIFIED, OK,
    PAYMENT_REQUIRED, SERVER_NAME, SERVER_TITLE, TOOL_NAMES, TOOLS, VERIFIED, Toolbox,
)

logger = logging.getLogger("mnemo_mcp")

INSTRUCTIONS = (
    "Mnemo MCP checks whether an embedding vector resolves to an object registered "
    "to the user's own Mnemo account or namespace. Call mnemo_capabilities first. "
    "mnemo_verify spends one verification per completed check. Act only on status "
    "`verified`; `not_verified` is a completed check that could not show "
    "attribution; any other status means the check did not complete. This server "
    "never pays and never takes a credential as an argument."
)

# Results that are answers. Every other status is reported as a tool error.
_ANSWER_STATUSES = frozenset({
    VERIFIED, NOT_VERIFIED, MISMATCH, OK, PAYMENT_REQUIRED, NOT_FOUND,
    NOT_APPLICABLE, BROKEN_CHAIN,
})


def _package_version() -> str:
    from mnemo_sdk import __version__
    return __version__


def build_server(config: Optional[Config] = None, toolbox: Optional[Toolbox] = None):
    """Create the MCP ``Server``. Imports ``mcp`` here so that the rest of the
    package works without the extra installed."""
    import anyio
    from mcp import types
    from mcp.server import Server

    version = _package_version()
    if toolbox is None:
        toolbox = Toolbox(config if config is not None else load_config(), version)

    tools = [
        types.Tool(
            name=tool["name"],
            title=tool["title"],
            description=tool["description"],
            input_schema=tool["inputSchema"],
            output_schema=tool["outputSchema"],
            annotations=types.ToolAnnotations(
                title=tool["title"],
                read_only_hint=tool["annotations"]["readOnlyHint"],
                destructive_hint=tool["annotations"]["destructiveHint"],
                idempotent_hint=tool["annotations"]["idempotentHint"],
                open_world_hint=tool["annotations"]["openWorldHint"],
            ),
        )
        for tool in TOOLS
    ]

    async def on_list_tools(ctx: Any, params: Any) -> Any:
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx: Any, params: Any) -> Any:
        name = params.name
        arguments: Optional[Dict[str, Any]] = params.arguments
        # The SDK client is blocking; keep the protocol loop responsive.
        result = await anyio.to_thread.run_sync(toolbox.call, name, arguments)
        status = result.get("status")
        # Log a known tool name and the outcome only. Never arguments, never
        # results, and never a caller-chosen string.
        logger.info("tool=%s status=%s", name if name in TOOL_NAMES else "unknown", status)
        try:
            text = json.dumps(result, separators=(",", ":"), allow_nan=False)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=text)],
                structured_content=result,
                is_error=status not in _ANSWER_STATUSES,
            )
        except Exception:  # noqa: BLE001 - always answer the call
            fallback = {"status": "error",
                        "message": "The answer could not be returned safely. "
                                   "Nothing about the vector is known."}
            key = result.get("idempotency_key") if isinstance(result, dict) else None
            if isinstance(key, str) and key.isascii() and key.isprintable() and len(key) <= 255:
                fallback["idempotency_key"] = key
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(fallback))],
                structured_content=fallback,
                is_error=True,
            )

    return Server(
        SERVER_NAME,
        version=version,
        title=SERVER_TITLE,
        instructions=INSTRUCTIONS,
        website_url="https://www.trymnemo.com",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


async def _serve(config: Config) -> None:
    from mcp.server.stdio import stdio_server

    server = build_server(config)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def run_stdio(config: Optional[Config] = None) -> int:
    """Serve over stdio until the client disconnects. stdout carries the
    protocol; everything else goes to stderr."""
    try:
        import anyio
        import mcp  # noqa: F401
    except ImportError:
        sys.stderr.write(
            "Mnemo Protocol MCP needs the official MCP SDK, which needs Python 3.10 or newer.\n"
            'Install it with:  pip install "mnemo-protocol[mcp]"\n'
        )
        return 2

    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s mnemo-protocol-mcp %(levelname)s %(message)s")
    # Only this server's own lines (tool name and status) belong on stderr.
    for noisy in ("urllib3", "requests", "mcp", "httpx", "anyio"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    resolved = config if config is not None else load_config()
    if resolved.problem:
        logger.warning("settings problem: %s", resolved.problem)
    elif not resolved.ready:
        logger.warning("no credential configured; tools will explain how to set one")
    else:
        logger.info("ready (credential: %s)", resolved.credential_kind)
    try:
        anyio.run(_serve, resolved)
    except KeyboardInterrupt:
        return 130
    return 0
