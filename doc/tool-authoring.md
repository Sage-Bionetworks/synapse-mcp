# Authoring MCP tools for synapse-mcp

This repo exposes Synapse capabilities to LLMs through MCP tools. Every
tool is listed directly in `tools/list`, so the LLM picks a tool by
reading its name and description against all the others. Clients that
search tools on their side (e.g. Claude Code) rank on the same words, and
`tests/evals/test_tool_selection.py` checks them with BM25 keyword search.
Naming and description decisions directly determine whether the LLM
finds the right tool.

This doc explains the conventions the `@service_tool` decorator
enforces and why. Read it before adding or editing a tool.

## When to add a tool vs extend a service

- **Add a service method** when you need a new Synapse capability (new
  SDK call, new business logic). Service methods live under
  `src/synapse_mcp/services/*.py` and are decorated with
  `@error_boundary`.
- **Add a tool** when that capability needs to be exposed to the LLM.
  Tools live in `src/synapse_mcp/tools.py` and are decorated with
  `@service_tool`. Tool functions should be thin: validate inputs,
  delegate to a service method, return the result.

Do **not** put business logic in tool functions. Keep them as
delegation shims so the service layer stays the single source of
truth.

## Naming

Tool names must start with one of these approved verb prefixes:

| Prefix       | Operation | Example                  |
|--------------|-----------|--------------------------|
| `get_`       | read      | `get_entity`             |
| `list_`      | read      | `list_evaluations`       |
| `search_`    | read      | `search_synapse`         |
| `check_`     | read      | `check_user_certified`   |
| `validate_`  | read      | `validate_submission`    |
| `create_`    | write     | `create_entity`          |
| `update_`    | destructive | `update_entity` |
| `register_`  | write     | `register_json_schema`   |
| `submit_`    | write     | `submit_to_evaluation`   |
| `delete_`    | destructive | `delete_curation_task` |

Names are `snake_case`, imperative, and descriptive of the Synapse
object type (not the SDK method they wrap). The `@service_tool`
decorator raises `ValueError` at registration time if a name
doesn't start with one of these prefixes.

## The first sentence of `description`

`description` is the LLM-visible text. The first sentence must:

1. Lead with **user intent**, not API mechanics.
   - Good: `"Use this when the user wants to know what produced a
     Synapse entity — its data lineage."`
   - Bad: `"Returns the activity metadata for a Synapse entity."`
2. Name the **concrete Synapse object type** the tool operates on.
   The decorator validates this via the `synapse_object=` argument
   and raises if the first sentence doesn't contain that string
   (case-insensitive).

Recommended pattern:

```
Use this when <user intent>. <Synapse object> <one-line definition>.
```

Example:

```
Use this when the user wants the table of contents for a Synapse wiki
(list of pages in a wiki's hierarchy). A Synapse wiki is the
markdown documentation attached to a project, folder, or entity.
```

## ID parameters must show concrete examples

LLMs infer parameter shapes from descriptions. Always include a
concrete example for every ID parameter:

| Parameter type              | Example to include           |
|-----------------------------|------------------------------|
| Entity ID                   | `syn123456`                  |
| Team ID                     | `"3379097"` (numeric string) |
| Evaluation ID               | `"9600001"`                  |
| Submission ID               | `"9722233"`                  |
| User ID                     | `"1234567"`                  |
| JSON schema `$id`           | `"my.org-MySchema-1.0.0"`    |
| Organization name           | `"my.org"`                   |

Put the example either in the main description or in the parameter
description.

`delete_organization` and `update_organization_acl` are the one
exception to "organizations are addressed by name": each takes a
single `organization` parameter accepting either an id (all-digit)
or a name, routed by `str.isdigit()`, because their underlying SDK
calls (`delete_async`, `update_acl_async`) are already id-native.
This is tool-specific, not a general convention — don't add a shared
id-or-name helper for a second caller that doesn't exist yet. Every
other organization-taking tool (`create_organization`,
`register_json_schema`, `delete_json_schema`, ...) keeps
`organization_name` and stays name-only, because the JSON schema
`$id` is composed from the name and Synapse has no id→name lookup.

## `synonyms`

Synapse terminology rarely matches user language. Users say:

| Synapse term         | User language                                    |
|----------------------|--------------------------------------------------|
| annotations          | metadata, tags, properties, key-value pairs     |
| provenance           | lineage, history, inputs, outputs, derived from |
| evaluation           | challenge, queue, competition, leaderboard      |
| submission           | submit, entry, challenge entry                  |
| wiki                 | documentation, markdown, page, docs             |
| team                 | group, collaborators, members                   |
| activity             | provenance record, run, execution               |
| schema               | JSON schema, validation, data model             |
| access requirement   | ACT, controlled access, gate, permission        |
| Docker repository    | Synapse Docker repository (NOT container runtime) |
| entity               | project, folder, file, table, view, dataset     |

Pass these as `synonyms=("lineage", "history", ...)` to
`@service_tool`. The decorator appends a `Related terms:` line to
the description so BM25 indexes the aliases without polluting the
primary copy the LLM reads.

## `siblings`

Tools in the same service with high token overlap will rank close
together in BM25 results. The LLM needs explicit disambiguation to
pick correctly.

Pass sibling tool names via `siblings=("get_wiki_history", ...)`.
The decorator appends a `Distinct from:` line so the LLM sees which
tools are close cousins.

Rule of thumb: list every other tool in the same service whose
description discusses the same primary object (wiki page vs wiki
history vs wiki order hint).

## Tags and operation

`operation` drives the default MCP annotations (`readOnlyHint`,
`destructiveHint`, etc.) and informational tags attached to each
tool:

- `read` → tags `{service, "read", "readonly"}`
- `write` → tags `{service, "write", "mutation"}`
- `destructive` → tags `{service, "destructive", "mutation"}`
- `admin` → tags `{service, "admin"}`

When in doubt, prefer the narrower operation — `destructive` over
`write`, `admin` over `destructive` — so the MCP annotations
correctly signal the effect of the call to clients.

`update_` tools are `destructive`, not `write`: an update overwrites or
removes existing state (it can clear a field, drop a column, or revoke
access), and `destructiveHint` is what tells clients to confirm first.
`write` is for additive calls — `create_`, `register_`, `submit_`.
`tests/test_tool_schemas.py` fails if a tool's annotations don't match its
verb.

### How operation decides who can call a tool

Every tool is listed directly; there is no search or call proxy. The
`mutation` alias tag that `operation="write"` and
`operation="destructive"` attach is what `write_scope_middleware()`
(`src/synapse_mcp/auth_middleware.py`) keys on: in OAuth mode, a token
without Synapse's `modify` scope doesn't see those tools in `tools/list`
and can't call them. Getting `operation` right is therefore what decides
whether a tool needs `modify` at all — a write tool mislabelled `read`
would be callable by a `view`-only sign-in.

### File content is never uploaded

No tool uploads or downloads file bytes. A File **entity** can be
created (via `create_entity` with `entity_type="file"`) only from an
`external_url` (external link) or an existing `data_file_handle_id`, and
its metadata/annotations updated or the entity deleted — but local file
content is never sent. There is deliberately no wiki-write tool: the SDK
wiki store path always writes the markdown to a temp file on disk, which
this server does not do.

The one exception is `create_record_based_curation_task`: a RecordSet
must be backed by a CSV, so the server builds a header-only template
(the column names of a registered JSON schema's properties) in memory
and uploads it to the folder's storage location; nothing touches local
disk. The content is generated server-side from the schema; no
caller-supplied bytes are ever uploaded.

The four MCP-spec annotation hints `@service_tool` knows how to set
are:

| Key                | Meaning                                                                 |
|--------------------|-------------------------------------------------------------------------|
| `readOnlyHint`     | Tool does not modify any state when invoked.                            |
| `idempotentHint`   | Repeated invocations with the same args have no additional effect.      |
| `destructiveHint`  | Tool deletes or otherwise irrevocably modifies state.                   |
| `openWorldHint`    | Tool reaches an external service whose state is outside the model's control. |

The default sets above cover every Synapse tool we ship today. If a
specific tool needs to override one hint (e.g. an upsert that's
idempotent under `write`, or a tool that only touches local state and
should set `openWorldHint=False`), pass an `annotations=` dict to
`@service_tool` and it wins over the operation default.

## Canonical example

```python
from .app import mcp
from .services import service_tool
from .services import ActivityService
from .utils import validate_synapse_id


@service_tool(
    mcp,
    service="activity",
    operation="read",
    synapse_object="Synapse entity",
    title="Get Entity Provenance",
    description=(
        "Use this when the user wants to know what produced a "
        "Synapse entity — its data lineage, inputs, outputs, and "
        "the activity that generated it. Works on any Synapse "
        "entity (project, folder, file, table, view, dataset). "
        "Entity ID example: syn123456. Optionally scope to a "
        "specific version."
    ),
    synonyms=(
        "lineage",
        "history",
        "inputs",
        "outputs",
        "derived from",
        "provenance record",
    ),
    siblings=("get_activity", "get_entity"),
)
async def get_entity_provenance(
    entity_id: str,
    ctx: Context,
    version: Optional[int] = None,
) -> Dict[str, Any]:
    """Return activity metadata for a Synapse entity."""
    if not validate_synapse_id(entity_id):
        return {"error": f"Invalid Synapse ID: {entity_id}"}
    return await ActivityService.get_provenance(
        ctx, entity_id=entity_id, version=version
    )
```

What this gives you:

- `tags={"activity", "read", "readonly"}` (no `mutation`, so no `modify`
  scope needed).
- Default read-only annotations (`readOnlyHint=True`,
  `idempotentHint=True`, `destructiveHint=False`).
- A description the LLM sees as:

  ```
  Use this when the user wants to know what produced a Synapse entity
  — its data lineage, inputs, outputs, and the activity that
  generated it. Works on any Synapse entity (project, folder, file,
  table, view, dataset). Entity ID example: syn123456. Optionally
  scope to a specific version.

  Related terms: lineage, history, inputs, outputs, derived from,
  provenance record

  Distinct from: get_activity, get_entity
  ```

- Automatic exception handling: any exception inside
  `get_entity_provenance` is converted to
  `{"error": ..., "error_type": ..., "status_code": ...}` before
  MCP serialization.
