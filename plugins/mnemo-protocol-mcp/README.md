# Mnemo Protocol MCP for Claude Code

This plugin adds the Mnemo Protocol MCP server to Claude Code. The server runs on your machine (`uvx mnemo-protocol-mcp`, Python 3.10 or newer, [uv](https://docs.astral.sh/uv/) required) and is a client of the Mnemo API.

## Install

```
/plugin marketplace add MnemoProtocol/mnemo-sdk
/plugin install mnemo-protocol-mcp@mnemo-protocol
```

Installed this way, inside a session, Claude Code asks for your Mnemo API key. It keeps the key in the macOS Keychain, or in its own credentials file on systems without one.

Installed from a shell (`claude plugin install mnemo-protocol-mcp@mnemo-protocol`), nothing asks for the key. Open `/plugin` in a session and configure the plugin there. Until a key is set, the server does not start and no Mnemo tool appears.

## What it does

Five tools: `mnemo_verify`, `mnemo_embed`, `mnemo_lineage`, `mnemo_namespace_status`, `mnemo_capabilities`. Mnemo Verify checks whether a vector resolves to an object registered to your own account or namespace. It is provenance, not similarity search.

The server never pays, signs or funds. Full documentation, including the accountless namespace path: [docs/mcp.md](https://github.com/MnemoProtocol/mnemo-sdk/blob/main/docs/mcp.md).

The plugin pins the server to the version in its `.mcp.json`. It moves with each release of this repository.
