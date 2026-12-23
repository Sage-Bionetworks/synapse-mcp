"""Catalog-wide guards on the tool list every client (and app reviewer) sees.

* Every ``mutation``-tagged tool (write + destructive) argument has a
  description, so a new write tool can't ship with a bare ``inputSchema``
  property. Scoped to ``mutation`` on purpose — the read catalog has the same
  gap and is out of scope here (see CLAUDE.md / the architecture ADR for DPE's
  PR-47 review-feedback ticket).
* Annotations match the verb: clients decide when to ask the user for
  confirmation from ``readOnlyHint`` / ``destructiveHint``.
"""

import re

import pytest

from synapse_mcp import mcp

pytestmark = pytest.mark.anyio("asyncio")

ID_PARAM_RE = re.compile(r"(^|_)(id|ids)$")


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_every_mutation_tool_argument_has_a_description():
    tools = await mcp.list_tools()

    missing = []
    for tool in tools:
        if "mutation" not in tool.tags:
            continue
        properties = (tool.parameters or {}).get("properties", {})
        for name, schema in properties.items():
            if not schema.get("description"):
                missing.append(f"{tool.name}.{name}")

    assert not missing, f"Parameters missing a description: {missing}"


async def test_every_mutation_tool_id_argument_has_a_concrete_example():
    # CLAUDE.md requires a concrete example on every ID-accepting parameter.
    # Scoped to ``mutation`` for the same reason as the test above — the read
    # catalog has the same gap and is a recorded out-of-scope follow-up.
    tools = await mcp.list_tools()

    missing = []
    for tool in tools:
        if "mutation" not in tool.tags:
            continue
        properties = (tool.parameters or {}).get("properties", {})
        for name, schema in properties.items():
            if not ID_PARAM_RE.search(name):
                continue
            description = schema.get("description") or ""
            if not any(char.isdigit() for char in description):
                missing.append(f"{tool.name}.{name}")

    assert not missing, f"ID parameters missing a concrete example: {missing}"


READ_PREFIXES = ("get_", "list_", "search_", "check_", "validate_")
# Additive writes: they create something new and never overwrite or remove.
ADDITIVE_PREFIXES = ("create_", "register_", "submit_")
# Overwrite or remove existing state (an update can clear fields, drop
# columns, or revoke access), so clients should confirm before running them.
DESTRUCTIVE_PREFIXES = ("update_", "delete_")


async def test_every_tool_annotation_matches_its_verb():
    tools = await mcp.list_tools()

    wrong = []
    for tool in tools:
        hints = tool.annotations
        if tool.name.startswith(READ_PREFIXES):
            expected = (True, False, set())
        elif tool.name.startswith(ADDITIVE_PREFIXES):
            expected = (False, False, {"mutation"})
        elif tool.name.startswith(DESTRUCTIVE_PREFIXES):
            expected = (False, True, {"mutation"})
        else:  # pragma: no cover - the decorator rejects other prefixes
            wrong.append(f"{tool.name}: unknown verb prefix")
            continue
        read_only, destructive, tags = expected
        actual = (
            hints.readOnlyHint,
            hints.destructiveHint,
            {"mutation"} & set(tool.tags),
        )
        if actual != expected:
            wrong.append(f"{tool.name}: got {actual}, expected {expected}")

    assert not wrong, f"Tool annotations don't match the verb: {wrong}"
