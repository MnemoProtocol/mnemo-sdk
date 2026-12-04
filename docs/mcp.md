# Mnemo Protocol MCP

A local [Model Context Protocol](https://modelcontextprotocol.io) server for the Mnemo API. It lets an MCP client (Claude Code, Claude Desktop, Cursor, VS Code, Codex, and agent frameworks with a stdio MCP client) register embedding vectors with Mnemo and check whether a vector resolves to an object registered to your own account or namespace.

- It runs on your machine over stdio. There is no hosted MCP endpoint.
- It is a client of the public Mnemo API (`https://api.trymnemo.com`) through this SDK. It contains no algorithm code.
- It acts as one identity: the credential you put in its environment.
- It never pays, signs or funds.

The PyPI and npm packages named `mnemo-mcp` are unrelated projects. This server is `mnemo-protocol-mcp` on PyPI. That package holds no code: it installs `mnemo-protocol` with its `mcp` extra, at the same version, and provides the command `mnemo-protocol-mcp`.

## Quick start (API key)

This is the fastest path. A new account includes a free trial: up to 10,000 verifications in the first 30 days.

1. Sign in at https://www.trymnemo.com/login and click **Create my first API key**. The key is shown once.
2. Install (Python 3.10 or newer). With `uv` you can skip this step: `uvx mnemo-protocol-mcp` installs and runs it.

   ```bash
   pip install mnemo-protocol-mcp
   ```

   `pip install "mnemo-protocol[mcp]"` installs the same server.

3. Check the setup. This prints which kind of credential is set, never its value:

   ```bash
   MNEMO_API_KEY=<your API key> mnemo-protocol-mcp check
   ```

4. Add the server to your MCP client.

   Claude Code:

   ```bash
   claude mcp add mnemo --env MNEMO_API_KEY=<your API key> -- uvx mnemo-protocol-mcp
   ```

   Or as a Claude Code plugin, which asks for the key and keeps it in your system's credential store:

   ```
   /plugin marketplace add MnemoProtocol/mnemo-sdk
   /plugin install mnemo-protocol-mcp@mnemo-protocol
   ```

   Clients configured with JSON (Claude Desktop, Cursor, VS Code and others):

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

   Without `uv`, use `"command": "mnemo-protocol-mcp"` with no `args` after `pip install`.

5. In the client, ask it to call `mnemo_capabilities`. It reports the tools, their cost and whether the credential is set.

## Tools

| Tool | What it does | Cost |
|---|---|---|
| `mnemo_verify` | Checks whether a vector resolves to an object registered to your account or namespace | One verification per completed check (0.01 USD or one plan/prepaid verification), whether the answer is `verified` or `not_verified` |
| `mnemo_embed` | Registers a vector; returns its `vector_uid` and a watermarked copy to store in place of the original | Per plan with an API key; free with a namespace capability |
| `mnemo_lineage` | Reads the recorded derivation chain of one of your own objects | Free |
| `mnemo_namespace_status` | State of an accountless namespace: expiry, storage used, what can be bought for it | Free |
| `mnemo_capabilities` | Describes the server: credential kind (never its value), tools, costs, limits, how to get a credential | Free; makes no request |

Vectors are 512 to 4096 finite numbers. A model with fewer than 512 dimensions is not supported.

`mnemo_embed` does not record a parent or derivation. To record lineage, call the HTTP API directly.

## Results

Every result is a JSON object with one `status`. **Act only on `verified`.**

| Status | Meaning | Charged? |
|---|---|---|
| `verified` | The vector resolved to an object registered to you. Compare `vector_uid` with the one you stored, or pass `expected_vector_uid` and let the tool compare | Yes |
| `not_verified` | The check completed and attribution to one of your objects could not be shown. This is not proof that the vector belongs to someone else | Yes |
| `mismatch` | The vector resolved to one of your objects, but not the `expected_vector_uid` you passed | Yes |
| `payment_required` | The account or namespace has no verification left. The API's payment challenge, if any, is returned as data | No |
| `unavailable`, `rate_limited`, `conflict`, `error` | The check did not complete. Nothing is known about the vector. Repeat with the returned `idempotency_key` and it is not counted twice | No, or unknown as stated in `billing` |
| `unauthorized`, `forbidden`, `expired`, `not_configured` | The credential is missing, wrong or expired | No |
| `invalid_arguments`, `rejected` | The input was refused, by the server or by the API | No |
| `ok`, `not_found`, `broken_chain`, `not_applicable` | Results of the free tools | No |

A check that did not complete is never reported as `not_verified`.

## Spending

`mnemo_verify` is the only tool that spends. It is marked as such in its description and annotations so that a client can ask before calling it.

The server holds no wallet and never pays. When the API answers `402`:

- With an API key: the trial or plan is used up. A person chooses a plan at https://www.trymnemo.com/platform/billing.
- With a namespace capability: the namespace has no credit. The result carries the API's payment challenge. A payer with its own wallet either buys a 500-verification bundle for the namespace against the Mnemo API (`POST /v1/agent/namespace/fund`, 5.00 USD), after which `mnemo_verify` works with no payment step, or pays for single verifications by calling the Mnemo API directly. See https://www.trymnemo.com/agent-protocol.md.

## Keeping vectors out of the conversation

A vector is hundreds to thousands of numbers. Set `MNEMO_MCP_VECTOR_DIR` to a directory and the tools can work with files instead:

- `vector_file`: the name of a `.json` file in that directory (a JSON array, or an object with a `watermarked_vector` or `vector` array).
- `mnemo_embed` saves its result there as `<vector_uid>.json`, or under `save_as`, readable by you only. It never overwrites a file.

Only plain file names inside that one directory are accepted, and only regular files are read. File access is off unless the variable is set.

Use a dedicated, otherwise empty directory. Any `.json` file in it that holds an array of 512 or more numbers can be sent to the Mnemo API as a vector, and new `.json` files can be created in it. File access is supported on macOS and Linux only.

## Without an account (namespace capability)

An accountless namespace needs no sign-up, but it has no free verification and it is short-lived: unfunded, the namespace and its data are removed after at most 72 hours.

```bash
mnemo-protocol-mcp namespace create
```

This creates a namespace, stores its capability in a new file that only you can read, and prints the setting to add to the server's environment:

```
MNEMO_CAPABILITY_FILE=/home/you/.config/mnemo-protocol-mcp/namespace-<time>.capability
```

The capability is a bearer credential. The command never prints it, and no tool returns it. On macOS and Linux the file is created readable by you only; on Windows, protect it yourself. Embedding, lineage and status are then free; verifying needs a funded namespace (see [Spending](#spending)).

If you have neither a person to create an API key nor a payer with a wallet, there is no way to verify.

## Settings

| Variable | Meaning |
|---|---|
| `MNEMO_API_KEY` | Account API key |
| `MNEMO_CAPABILITY_FILE` | Path to a file holding a namespace capability (owner-readable only; the permission check applies on macOS and Linux) |
| `MNEMO_CAPABILITY` | The capability itself, instead of a file |
| `MNEMO_MCP_VECTOR_DIR` | Directory for vector files. Unset: file access is off |
| `MNEMO_MCP_TIMEOUT` | Time limit for each request to the API, in seconds, 1 to 120. Default 30. See [What the server will not do](#what-the-server-will-not-do) for exactly what it covers |
| `MNEMO_API_URL` | API base URL. Must be `https`, or `http` on localhost. Default `https://api.trymnemo.com` |

Set exactly one credential. With none, the server still starts and each tool explains how to set one.

## What the server will not do

- Take a credential, account, tenant, namespace, payment or request header as a tool argument. The one value a caller can set on a request is `idempotency_key` for a verify: 1 to 255 visible ASCII characters with no spaces, sent as the `Idempotency-Key`.
- Act as any identity other than the configured credential.
- Pay, sign a payment, or fund a namespace.
- Follow a redirect, send the credential anywhere but the configured API, or reuse a connection: each request gets its own, so nothing left over from one answer can be read as the next.
- Add anything from your environment to a request: no `.netrc` credentials, no cookies. An `HTTPS_PROXY` and a CA bundle (`REQUESTS_CA_BUNDLE` or `SSL_CERT_FILE`) are honoured for https; no proxy is used for a localhost API. The proxy must be an `http://` or `https://` proxy; with any other type (SOCKS, for example) every tool answers `not_configured`.
- Treat anything but a well-formed answer as a verdict. Only an HTTP 200 whose `verified` field is the JSON value `true` or `false` is one.
- Wait or read without limit. Each request to the API has one time limit, `MNEMO_MCP_TIMEOUT`, counted from its start. Once the connection is open (the TLS handshake, sending, the response headers and the body), the request is cut off the moment the limit passes, however slowly the other side answers. A connection attempt that is still in progress is not cut off; it ends at its own limit, a third of the setting for each address tried. A response body is also cut off at 1 MiB. A tool call makes at most three attempts and waits at most 60 seconds at a time when the API asks it to slow down, so with the default setting and a reachable API a call ends within about three and a half minutes. A verify uses the same `Idempotency-Key` on every attempt. An embed is repeated only when the API certainly did not receive it (a rate-limit answer, or a connection that was never opened), never after it may have been registered.
- Print or return the credential. The server's log on stderr records the tool name and status of each call, never arguments or results.
- Report a failed or incomplete check as a verdict.

## Troubleshooting

| Symptom | Cause |
|---|---|
| The command says it needs the MCP SDK | `mnemo-protocol` was installed without the extra, or on Python 3.9. Use `pip install mnemo-protocol-mcp` on Python 3.10 or newer |
| Every tool answers `not_configured` | No credential in the server's environment, or both kinds set. Run `mnemo-protocol-mcp check` with the same environment |
| `unauthorized` with a capability | The namespace has most likely expired. Create a new one or switch to an API key |
| `rejected` with `vector_dimension_unsupported` | The vector has fewer than 512 or more than 4096 dimensions |
| `rate_limited` | A free-tier API key allows 30 requests per minute; a namespace allows 120 |
| `mnemo-protocol-mcp: command not found` after uninstalling one of the two packages | `mnemo-protocol-mcp` and `mnemo-protocol` both provide the command, and removing either removes it. Reinstall the one you keep, or run `python -m mnemo_sdk.mcp` |
| `uvx mnemo-mcp` runs something else | That is a different project. The command is `uvx mnemo-protocol-mcp` |
| `not_configured` mentioning `HTTPS_PROXY` | The proxy in the environment is not an http or https proxy. Unset it for the server, or use one that is |
