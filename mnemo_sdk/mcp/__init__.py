"""Mnemo MCP: a local Model Context Protocol server for the Mnemo API.

Install with ``pip install "mnemo-protocol[mcp]"`` and start with ``mnemo-protocol-mcp``.
The server is a client of the public Mnemo API and holds one credential, taken
from its environment. It never pays and contains no algorithm code.
"""

from mnemo_sdk.mcp.config import Config, load_config
from mnemo_sdk.mcp.tools import TOOL_NAMES, TOOLS, Toolbox

__all__ = ["Config", "load_config", "TOOLS", "TOOL_NAMES", "Toolbox", "main"]


def main(argv=None) -> int:
    """Console entry point (``mnemo-protocol-mcp``)."""
    from mnemo_sdk.mcp.cli import main as _main

    return _main(argv)
