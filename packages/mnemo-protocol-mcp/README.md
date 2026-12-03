# Mnemo Protocol MCP

<!-- mcp-name: io.github.MnemoProtocol/mnemo-protocol-mcp -->

A local [Model Context Protocol](https://modelcontextprotocol.io) server for the [Mnemo API](https://www.trymnemo.com). It lets an MCP client register embedding vectors with Mnemo and check whether a vector resolves to an object registered to your own account or namespace.

This package is the install name. It contains no code: it installs [`mnemo-protocol`](https://pypi.org/project/mnemo-protocol/) with its `mcp` extra, at the same version, and provides the command `mnemo-protocol-mcp`. `pip install "mnemo-protocol[mcp]"` gives the same server.

## Run it

Python 3.10 or newer.

```bash
uvx mnemo-protocol-mcp
```

or

```bash
pip install mnemo-protocol-mcp
mnemo-protocol-mcp
```

MCP client configuration:

```json
{
  "mcpServers": {
    "mnemo": {
      "command": "uvx",
      "args": ["mnemo-protocol-mcp"],
      "env": { "MNEMO_API_KEY": "<your API key>" }
    }
  }
}
```

Create an API key at https://www.trymnemo.com/login. A new account includes a free trial.

## What it does

- Runs on your machine over stdio. There is no hosted MCP endpoint.
- Five tools: `mnemo_verify`, `mnemo_embed`, `mnemo_lineage`, `mnemo_namespace_status`, `mnemo_capabilities`.
- Acts as one identity: the credential in its environment. No tool takes a credential, account, namespace or payment as an argument.
- Never pays, signs or funds. `mnemo_verify` is the only tool that spends: one verification per completed check.

Full documentation, settings and result statuses: https://github.com/MnemoProtocol/mnemo-sdk/blob/main/docs/mcp.md

Unrelated projects named `mnemo-mcp` exist on PyPI and npm. This server is `mnemo-protocol-mcp`.

## Licence

Mnemo SDK License 2.0, the same licence as `mnemo-protocol`. See `LICENSE`.
