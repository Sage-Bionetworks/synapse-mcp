# Local Development Guide

This guide provides instructions for setting up and running the Synapse MCP server in a local development environment. The server is built using FastMCP framework and is meant to support both PAT authentication (local server) and OAuth2 (remote server).

## 1. Local Setup

```bash
# 1. Clone the repository
git clone https://github.com/SageBionetworks/synapse-mcp.git
cd synapse-mcp

# 2. Install dependencies from the lock file
uv sync
```

**Alternative: plain venv + pip.** Convenience-only, for contributors who don't want `uv` installed. This installs from `pyproject.toml` directly and does **not** use `uv.lock`, so it can pull different (potentially vulnerable) transitive versions than CI/the image use — prefer `uv sync` above when possible.

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows use `.venv\Scripts\activate`
pip install --upgrade -e .
```

### Pre-commit hooks

Install the pre-commit hooks once after setup so the README tool table stays in sync with the code:

```bash
uv run pre-commit install
```

The `sync-readme-tools` hook regenerates the Available Tools table in `README.md` from the registered MCP tools whenever `src/synapse_mcp/tools.py`, the generator script, or `README.md` changes. If it rewrites the table during a commit, re-stage `README.md` and commit again. You can also run it manually: `uv run python scripts/gen_tool_table.py`.

## 2. Run the Server

### Environment Configuration

You can configure which Synapse platform instance to connect to by setting the `SYNAPSE_ENV` environment variable:

```bash
export SYNAPSE_ENV=prod  # Options: prod (default), staging, dev
```

If not set, the server defaults to `prod` (production Synapse instance at synapse.org).

### Start server with HTTP transport for web development/testing

Currently, the server default is **stdio transport** for local use. For development, it is better to start server with `--http` flag (transport is streamable-http) and `--debug` to see detailed logs:

```bash
export SYNAPSE_PAT=$SYNAPSE_AUTH_TOKEN
uv run synapse-mcp --http --debug
```

**To also test OAuth2**

This is fully intended for **contributors only** -- typical end users should use PAT authentication for local development. OAuth2 requires registering your own OAuth client with Synapse, which involves administrative steps that end users shouldn't need to do. As a contributor, you can also add new tools, etc. and test with the method above without having to register for a development client.

Again, you must have development [OAuth 2.0 client credentials](https://help.synapse.org/docs/Using-Synapse-as-an-OAuth-Server.2048327904.html) registered with Synapse and set these environment variables. Make sure `SYNAPSE_PAT` is unset, since `SYNAPSE_PAT` check takes precedence.

```bash
# Set these values for your current terminal session
export SYNAPSE_OAUTH_CLIENT_ID=$CLIENT_ID
export SYNAPSE_OAUTH_CLIENT_SECRET=$CLIENT_SECRET
export SYNAPSE_OAUTH_REDIRECT_URI="http://127.0.0.1:9000/oauth/callback"
export MCP_SERVER_URL="http://127.0.0.1:9000/mcp"
uv run synapse-mcp --http --debug
```

### 3. Add to local AI client like Claude Code

```bash
claude mcp add --transport http synapse -- http://127.0.0.1:9000/mcp
```

## Running Tests

To run the test suite, use `pytest`:

```bash
# Run all tests
uv run pytest
```

### Legacy OAuth client audit (DPE-1635)

OAuth clients now live only in FastMCP's encrypted `client_storage`. Clients registered before 2026-04-10 may exist only in the legacy registry (Redis hash `synapse_mcp:client_registry`), which the server still reads as a fallback and logs a WARNING for each hit. To count them, run inside a deployed task (it needs `REDIS_URL` and `SYNAPSE_OAUTH_CLIENT_SECRET`):

```bash
python scripts/audit_legacy_oauth_clients.py
```

It is read-only and prints client IDs and counts only. Exit code 0 means no legacy-only clients, so the fallback can be removed (DPE-1898).

## Code Architecture

### Layered design (controller → service → manager)

```
src/synapse_mcp/
├── tools.py              Controller — @mcp.tool registrations + input validation
├── services/
│   ├── tool_service.py   synapse_client context manager + @error_boundary
│   └── <resource>_service.py  One per resource domain, called by tools.py
├── managers/
│   └── <resource>_manager.py  Multi-step API orchestration, called by services
├── entities/             Legacy entity operations (predates service/manager pattern)
```

**Layer rules:**

| Layer | Owns | Does NOT own |
|---|---|---|
| **Controller** (`tools.py`) | `@mcp.tool` registration, input validation, delegation to service | Business logic, Synapse API calls, serialization |
| **Service** (`services/`) | Serialization (model → dict), error boundary (`@error_boundary`), simple SDK calls via `synapse_client` context manager | Multi-step API orchestration |
| **Manager** (`managers/`) | Multi-step operations that compose several API calls with partial-failure handling. Returns raw model objects. | Serialization, error-to-dict conversion |

**When to use a manager:** Only when an operation requires composing multiple API calls or handling partial failures across sub-operations. Simple one-liner SDK calls (`Model.list(...)`, `Model(...).get(...)`) belong in the service.

**New tool vs. extending an existing tool:**

- **Add a new tool** when the operation targets a different resource type (e.g., curation tasks vs. entities), serves a distinct user intent (e.g., "search" vs. "get by ID"), or requires a fundamentally different set of parameters.
- **Extend an existing tool** (add optional parameters) when the new behavior is a natural variation of what the tool already does — same resource, same intent, just a narrower or broader filter. For example, adding an optional `name_filter` parameter to a "list" tool is better than creating a separate "search" tool that duplicates most of the logic.

**Adding a new tool — follow this template:**

**1. Service** — `services/<resource>_service.py`:

```python
class WidgetService:
    @error_boundary(error_context_keys=("widget_id",))
    def get_widget(self, ctx: Context, widget_id: str) -> Dict[str, Any]:
        with synapse_client(ctx) as client:
            widget = Widget(id=widget_id).get(synapse_client=client)
            return _format_widget(widget)
```

**2. Tool** — `tools.py`:

```python
@mcp.tool(title="Get Widget", ...)
def get_widget(widget_id: str, ctx: Context) -> Dict[str, Any]:
    return WidgetService().get_widget(ctx, widget_id)
```

**3. Manager** (only if needed) — `managers/<resource>_manager.py`:

```python
class WidgetManager:
    def __init__(self, synapse_client: synapseclient.Synapse) -> None:
        self.synapse_client = synapse_client

    def get_widget_with_parts(self, widget_id: str) -> Tuple[Widget, Dict]:
        widget = Widget(id=widget_id).get(synapse_client=self.synapse_client)
        parts = {}
        # fetch related resources, handle partial failures
        return widget, parts
```

### Error response conventions

- Auth failures: `{"error": "Authentication required: ...", **context}`
- Other failures: `{"error": "...", "error_type": "ExceptionClassName", **context}`
- Tools returning `List[Dict]` wrap error dicts in a list: `[{"error": ...}]` — the `@error_boundary(wrap_errors=list)` decorator handles this.
- `error_context_keys` should identify the input (e.g. `project_id`, `task_id`, `entity_id`)

### Testing conventions

- **Manager tests** mock `synapseclient.models` classes at the manager module level. Test multi-step orchestration and partial-failure handling.
- **Service tests** mock `get_synapse_client` at the `tool_service` module level. For simple operations, mock SDK models at the service module level. For complex operations, mock the manager class. Test serialization and error boundary behavior.
- **tool_service tests** test `synapse_client` and `@error_boundary` in isolation.

### `entities/` vs `managers/`

`entities/` is the older pattern (pre-existing). New resource-specific logic goes in `managers/` (for complex operations) or directly in `services/` (for simple SDK calls). The `entities/` tools have not yet been migrated to the service/manager pattern.

## Deployment

### Docker build and run

```bash
# Build the Docker image
docker build -t synapse-mcp .

# Run the container with PAT
docker run -p 9000:9000 \
  -e SYNAPSE_PAT="your_token_here" \
  -e MCP_TRANSPORT="streamable-http" \
  -e SYNAPSE_ENV="prod" \
  synapse-mcp

# OR run with OAuth
docker run -p 9000:9000 \
  -e SYNAPSE_OAUTH_CLIENT_ID=$SYNAPSE_OAUTH_CLIENT_ID \
  -e SYNAPSE_OAUTH_CLIENT_SECRET=$SYNAPSE_OAUTH_CLIENT_SECRET \
  -e SYNAPSE_OAUTH_REDIRECT_URI="http://127.0.0.1:9000/oauth/callback" \
  -e MCP_SERVER_URL="http://127.0.0.1:9000/mcp" \
  -e MCP_TRANSPORT="streamable-http" \
  -e SYNAPSE_ENV="prod" \
  synapse-mcp
```

### Production Deployment

Production is deployed to AWS ECS via CloudFormation. Infrastructure configuration and deployment instructions are maintained in the separate infrastructure repository:

> **https://github.com/Sage-Bionetworks-IT/synapse-mcp-infra**

The Docker image from this repo is the deployment artifact. See the Docker section above for build instructions.

### Release and verification flow

A change goes to prod only after the exact commit has run on dev and staging twice: once as a pre-release build, then as the official release.

```
 synapse-mcp                                synapse-mcp-infra
 ───────────                                ─────────────────
 issue → PR → review → squash-merge to main
                │
                ▼
 cut pre-release vX.Y.Z-rc.N
 (CI → ghcr …:vX.Y.Z-rc.N-prerelease) ───►  PR → dev: pin the rc image
                                            merge        → deploy-dev
                                            dev → stage  → deploy-stage
                                                 │
                                                 ▼
                                            verify on dev + staging
                                                 │
                        ┌──── issues? ───────────┤
                        ▼                        │ all good
 fix PR → main → cut rc.N+1                      │
 (back to "PR → dev")                            │
                ┌────────────────────────────────┘
                ▼
 cut release vX.Y.Z at the rc's commit
 (CI → ghcr …:vX.Y.Z)                ───►  PR → dev: bump to vX.Y.Z
                                            merge        → deploy-dev
                                            dev → stage  → deploy-stage
                                                 │
                                                 ▼
                                            verify again
                                                 │
                                                 ▼
                                            PR stage → prod → deploy-prod
```

Rules:

- **Pre-release tags.** Use `vX.Y.Z-rc.N` for builds of `main` and `vX.Y.Z-prNN.N` for builds of an unmerged PR branch. Create them with `gh release create <tag> --prerelease --target <sha>`. CI pushes the image as `<tag>-prerelease`.
- **The official release is the tested commit.** Create `vX.Y.Z` with `--target <rc sha>`, not whatever `main` is by then, so prod gets exactly what was verified.
- **One image pin for every environment.** `container_location` in the infra `app.py` is shared by dev, stage and prod. Don't promote `stage` to `prod` while it's pinned to a pre-release. Bump to the official release first.
- **Deploys only run in CI.** Merging to `dev`, pushing `stage` and merging to `prod` trigger `deploy-dev`, `deploy-stage` and `deploy-prod`. Don't run `cdk deploy` by hand.
- **Infra PR bodies carry the evidence.** Link the release and the image build (with digest), show `cdk synth` rendering the expected image, and for the official bump, say which rc it replaces and that rc passed verification.

Verification checklist, for dev and staging (add release-specific checks in the infra PR):

1. `/health`, `/.well-known/oauth-authorization-server` and `/.well-known/oauth-protected-resource/mcp` return 200.
2. A client connected before the deploy (Claude Code or Claude Desktop) keeps working without signing in again.
3. A new connection can sign in, the data-use notice and checkbox show, and Deny works without ticking the box.
4. `/chatgpt` lists its five read-only tools.
5. CloudWatch shows no new errors in the app log group.
