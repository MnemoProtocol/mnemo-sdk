# Releasing mnemo-protocol

PyPI `mnemo-protocol` and its companion `mnemo-protocol-mcp` are released only
from this repository, together, at the same version. A PyPI upload cannot be
deleted, so every release passes through checks and an explicit human approval.

`mnemo-protocol-mcp` (`packages/mnemo-protocol-mcp`) is the install name of
the MCP server. It holds no code: it depends on `mnemo-protocol[mcp]` at
exactly its own version and provides the same command.

## Steps

1. Merge the change to `main` by pull request with **CI gate** green.
2. In the release PR, set the version in `pyproject.toml`,
   `mnemo_sdk/__init__.py`, `packages/mnemo-protocol-mcp/pyproject.toml`
   (its `version` and its `mnemo-protocol[mcp]==<version>` dependency) and
   `server.json` (both `version` fields) and the Claude Code plugin
   (`plugins/mnemo-protocol-mcp/.claude-plugin/plugin.json` `version`, and the
   `mnemo-protocol-mcp==<version>` argument in its `.mcp.json`), and add a
   `## <version> (<date>)` entry to `CHANGELOG.md`. CI and the release guard fail if they disagree.
3. Create a GitHub Release with tag `v<version>` on a commit that is on
   `main`. It must not be a draft or a prerelease.
4. `publish.yml` runs:
   - **release guard**: the tag, versions and changelog agree, and the commit is on `main`;
   - **CI** on the tagged commit;
   - **build**: one sdist and one wheel of each package, `twine check --strict`;
   - **publish-mcp**: waits in the `pypi` environment for approval, then
     uploads `mnemo-protocol-mcp`;
   - **publish**: runs only after that upload succeeded, waits for its own
     approval, then uploads `mnemo-protocol`. Approve it straight away: until
     it finishes, `mnemo-protocol-mcp` cannot resolve its dependency.
5. Review each pending deployment in the Actions run and approve it. Only then
   does the upload run, using OIDC trusted publishing with attestations.
6. Check the result from a clean machine: `uvx mnemo-protocol-mcp --version`
   prints the new version.
7. Publish the new version to the MCP registry (below).

`mnemo-protocol-mcp` goes first on purpose. The documentation tells users to
run `uvx mnemo-protocol-mcp` with their API key, so the name must belong to
Mnemo before `mnemo-protocol`'s description carries that instruction to PyPI.
If `publish-mcp` fails, fix the cause and re-run the job: files that were
already uploaded are skipped. If `publish` fails after `publish-mcp`
succeeded, installing `mnemo-protocol-mcp` fails cleanly until `publish` is
re-run and succeeds. Do not create a second release for the same version.

If anything is wrong after the upload, yank the version on PyPI and release
a new patch version. A version number can never be reused.

## Repository and PyPI settings (owner, one-time)

These cannot be set from a pull request.

- **Environment `pypi`** (Settings → Environments → `pypi`):
  - Required reviewers: the owner.
  - Deployment branches and tags: *Selected branches and tags*, add the tag
    rule `v*`.
- **Branch protection for `main`** (Settings → Branches, or a ruleset):
  - Require a pull request before merging.
  - Require the status check `CI gate`.
  - Block force pushes and deletion.
- **Tag ruleset** (optional): restrict creation of `v*` tags to admins.
- **PyPI** (pypi.org → `mnemo-protocol` → Publishing): the only trusted
  publisher is owner `MnemoProtocol`, repository `mnemo-sdk`, workflow
  `publish.yml`, environment `pypi`. Remove any other publisher, including
  pending ones.
- **PyPI, `mnemo-protocol-mcp`**: the same single trusted publisher. Before
  the first release the project does not exist, so add it as a *pending*
  publisher (pypi.org → your account → Publishing → Add a new pending
  publisher) with PyPI project name `mnemo-protocol-mcp`, owner
  `MnemoProtocol`, repository `mnemo-sdk`, workflow `publish.yml`, environment
  `pypi`. A pending publisher does not reserve the name: until the first
  upload, anyone can still register it, and whoever does receives the API
  key of every user who follows the documentation. So for the first release:
  set up the pending publisher before the pull request that documents
  `mnemo-protocol-mcp` becomes public, check the name is still free
  (https://pypi.org/project/mnemo-protocol-mcp/ answers 404) immediately
  before merging, and create the release right after the merge. To close
  the window completely, upload a placeholder version of
  `mnemo-protocol-mcp` (no code, no dependency) from the owner's PyPI account
  before the pull request is opened, and yank that placeholder on PyPI once
  the first real version is up, so that no installer can fall back to it.

## MCP registry

`server.json` describes the server for the official MCP registry
(registry.modelcontextprotocol.io). The registry stores metadata only and
checks ownership twice: the name `io.github.MnemoProtocol/...` requires a
publisher who can prove membership of the GitHub organization, and the PyPI
description of `mnemo-protocol-mcp` must contain the line
`mcp-name: io.github.MnemoProtocol/mnemo-protocol-mcp` (it is in
`packages/mnemo-protocol-mcp/README.md`).

Publish only after `mnemo-protocol-mcp` is on PyPI at the version in
`server.json`: run the workflow "Publish to the MCP Registry"
(`publish-mcp-registry.yml`, Actions → Run workflow) with the release tag,
for example `v3.2.0`. It checks that the tag, `server.json` and PyPI agree,
verifies the signature of the registry's `mcp-publisher` tool, logs in with
this repository's GitHub Actions identity (no token or secret) and
publishes. The registry's browser login cannot publish to an organization
name, which is why this is a workflow. A registry entry cannot be deleted,
only marked deprecated or deleted in its status.
