"""Tool-selection eval: rank Synapse MCP tools against natural-language queries.

The server lists every tool directly, so the LLM reads the whole catalog
and there is no server-side search at runtime. This eval still ranks the
catalog with FastMCP's BM25 index (no LLM in the loop) as a cheap check on
description quality: if a realistic query doesn't put the right tool in
the top 3 on keywords alone, its name, description, synonyms, or siblings
are probably unclear to a model too. Clients that search tools on their
side (e.g. Claude Code's tool search) also rank on these words.

Write queries carry the details a user would give (the new name, the
column type) so the same fixtures work for an LLM-in-the-loop run, where
an underspecified request makes the model ask instead of calling a tool.

Run with:
    uv run pytest tests/evals/test_tool_selection.py -v

The module-level summary fixture prints top-1 / top-3 / top-5 accuracy
at the end of the run.

Queries in this file cover both the read catalog and the write /
destructive tools (create_entity, delete_entity, submit_to_evaluation,
register_json_schema, etc.). Add a query here for every new tool.
"""

from __future__ import annotations

from typing import List, Tuple

import pytest

# Importing from synapse_mcp executes the package __init__, which imports
# .tools and triggers @service_tool registration; by the time the list
# below is evaluated every tool is live on the server singleton.
from synapse_mcp import mcp

# FastMCP's BM25 internals live behind underscore-prefixed names, so
# they can move or be renamed across minor versions. Isolate the import
# here and fail loudly with a clear message if the upstream API shifts
# — otherwise a version bump would produce a cryptic ImportError deep
# in the eval harness.
try:
    from fastmcp.server.transforms.search.bm25 import (
        _BM25Index,
        _extract_searchable_text,
    )
except ImportError as exc:  # pragma: no cover - version guard
    raise ImportError(
        "FastMCP BM25 internals moved. Update "
        "tests/evals/test_tool_selection.py to match the new path "
        "(see fastmcp.server.transforms.search)."
    ) from exc

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend():
    return "asyncio"


# Query → expected tool. Mix of Synapse jargon and user-language
# synonyms, ≥2 per service. Only read tools in the current catalog.
QUERY_FIXTURES: List[Tuple[str, str]] = [
    # entity
    ("what's the metadata for syn456", "get_entity"),
    ("give me the entity record for syn123456", "get_entity"),
    ("what files are in this project syn100", "get_entity_children"),
    ("list everything inside folder syn200", "get_entity_children"),
    ("who owns syn789 and what permissions do I have", "get_entity_permissions"),
    ("show me the sharing settings on syn333", "get_entity_acl"),
    ("audit all ACLs under this project syn500 recursively", "list_entity_acl"),
    ("resolve the Link entity syn900 to its target", "get_link"),
    # annotations
    ("tags on this file syn789", "get_entity_annotations"),
    ("what metadata key-value pairs are on syn555", "get_entity_annotations"),
    # activity / provenance
    ("what produced this file syn456", "get_entity_provenance"),
    ("show me the lineage of syn123", "get_entity_provenance"),
    ("data history for syn999", "get_entity_provenance"),
    ("look up activity 9660001", "get_entity_provenance"),
    # entity schema
    ("what JSON schema is bound to syn777", "get_entity_schema"),
    ("validation compliance summary for project syn444", "get_entity_schema_validation_statistics"),
    ("which files failing schema validation under syn444", "get_entity_schema_invalid_validations"),
    ("what annotation keys does the bound schema require on syn888", "get_entity_schema_derived_keys"),
    # search
    ("find all files with cancer_type=glioma", "search_synapse"),
    ("search for tables about brain tissue", "search_synapse"),
    # wiki
    ("show me the readme for this project syn100", "get_wiki_page"),
    ("what documentation pages are in syn200's wiki", "get_wiki_headers"),
    ("who edited wiki page 12345 on syn200", "get_wiki_history"),
    ("how are wiki sub-pages ordered on syn300", "get_wiki_order_hint"),
    # team
    ("who is on team 3379097", "get_team_members"),
    ("pending invites to the NF-OSI team", "get_team_open_invitations"),
    ("is user 1234567 a member of team 3379097", "get_team_membership_status"),
    ("look up team by name NF-OSI Curators", "get_team"),
    # user
    ("is user 1234567 certified", "check_user_certified"),
    ("profile for user jane.doe", "get_user_profile"),
    # evaluation (challenge queue)
    ("show me the DREAM challenge queue", "get_evaluation"),
    ("what evaluations are open in project syn100", "list_evaluations"),
    ("who can submit to challenge 9600001", "get_evaluation_acl"),
    ("can I submit to queue 9600001", "get_evaluation_permissions"),
    # submission
    ("my entries to evaluation 9600001", "list_my_submissions"),
    ("my challenge submission bundles for queue 9600001", "list_my_submission_bundles"),
    ("how many submissions to queue 9600001", "get_submission_count"),
    ("scoring status of submission 9722233", "get_submission_status"),
    ("all entries to challenge 9600001", "list_evaluation_submissions"),
    ("statuses for every submission in 9600001", "list_submission_statuses"),
    ("submission and status together for 9600001", "list_evaluation_submission_bundles"),
    ("look up submission 9722233", "get_submission"),
    # curation
    ("list curation tasks in project syn123", "list_curation_tasks"),
    ("details of curation task 42", "get_curation_task"),
    ("resources linked to curation task 42", "get_curation_task_resources"),
    # schema / organization
    ("find the ELITE JSON schema organization", "get_schema_organization"),
    ("list JSON schemas owned by org.sagebionetworks", "list_json_schemas"),
    ("raw schema document for myDataset-1.0.0", "get_json_schema_body"),
    ("versions of the myDataset JSON schema", "list_json_schema_versions"),
    ("schema metadata for myDataset-1.0.0", "get_json_schema"),
    ("who can publish under org.sagebionetworks namespace", "get_schema_organization_acl"),
    # form
    ("list my submissions to form group 42", "list_form_data"),
    # utility
    ("does syn999 exist", "check_synapse_id"),
    ("find the file with md5 9e107d9d372bb6826bd81d3542a419d6", "search_entities_by_md5"),
    ("what's the synapse id of the file named sample.csv in folder syn100", "search_entity_by_name"),
    # entity writes
    ("create a new folder inside syn100", "create_entity"),
    ("create a new synapse project entity called My Study", "create_entity"),
    ("create a record set entity from file handle 123 in syn100", "create_entity"),
    ("rename syn123 to RNA-seq cohort A", "update_entity"),
    ("set annotations assay=RNA-seq on syn456", "update_entity"),
    ("move syn123 into folder syn200", "update_entity"),
    ("delete entity syn999", "delete_entity"),
    ("share syn123 with user 3379097 giving them download access", "update_entity_acl"),
    ("stop syn123 having its own sharing and inherit from parent", "delete_entity_acl"),
    ("attach the JSON schema my.org-MySchema-1.0.0 to syn123", "update_entity_schema"),
    ("remove the bound schema from syn123", "delete_entity_schema"),
    ("add an INTEGER column named age to table syn123", "update_columns"),
    ("rename column dx to diagnosis in table syn123", "update_columns"),
    ("reorder the columns on view syn123", "update_columns"),
    ("set the provenance on syn123 to say it was derived from syn99", "update_entity"),
    ("point link syn123 at a different target entity", "update_entity"),
    # team writes
    ("create a new team called My Collaborators", "create_team"),
    ("delete team 3379097", "delete_team"),
    ("invite user jane.doe to team 3379097", "create_team_invitation"),
    # evaluation writes
    ("create a new challenge queue on project syn100", "create_evaluation"),
    ("rename evaluation queue 9600001 to DREAM Round 2", "update_evaluation"),
    ("delete the evaluation queue 9600001", "delete_evaluation"),
    ("grant user 3379097 permission to submit to queue 9600001", "update_evaluation_acl"),
    # submission writes
    ("submit my file syn123 to challenge 9600001", "submit_to_evaluation"),
    ("mark submission 9722233 as scored", "update_submission_status"),
    # schema / organization writes
    ("create a new JSON schema organization named my.org", "create_organization"),
    ("delete the schema organization my.org", "delete_organization"),
    ("let user 3379097 publish schemas under my.org", "update_organization_acl"),
    ("register a new JSON schema MySchema under my.org", "register_json_schema"),
    ("delete the JSON schema MySchema in my.org", "delete_json_schema"),
    # curation writes
    ("create a curation task on project syn123", "create_curation_task"),
    (
        "set up a metadata curation task from my biospecimen schema in folder syn123",
        "create_record_based_curation_task",
    ),
    (
        "make a blank spreadsheet template from my schema and assign it to a curator",
        "create_record_based_curation_task",
    ),
    ("delete curation task 42", "delete_curation_task"),
]


async def _build_index() -> Tuple[_BM25Index, list]:
    tools = await mcp.list_tools()
    index = _BM25Index()
    docs = [_extract_searchable_text(t) for t in tools]
    index.build(docs)
    return index, tools


@pytest.fixture
async def bm25_index():
    return await _build_index()


def _rank_pos(index: _BM25Index, tools, query: str, target: str) -> int:
    """Return 1-based rank of target tool, or 0 if not found in top 50."""
    indices = index.query(query, top_k=50)
    for rank, i in enumerate(indices, start=1):
        if tools[i].name == target:
            return rank
    return 0


@pytest.mark.parametrize("query,expected", QUERY_FIXTURES, ids=[f"{e}::{q[:40]}" for q, e in QUERY_FIXTURES])
async def test_expected_tool_in_top_3(bm25_index, query, expected):
    index, tools = bm25_index
    rank = _rank_pos(index, tools, query, expected)
    assert 0 < rank <= 3, (
        f"{expected!r} ranked {rank or 'missing'} for query {query!r}; "
        f"top-3 was {[tools[i].name for i in index.query(query, 3)]}"
    )


async def test_selection_accuracy_summary(bm25_index, capsys):
    """Print aggregate top-1 / top-3 / top-5 accuracy. Does not gate the build."""
    index, tools = bm25_index
    top1 = top3 = top5 = 0
    failures = []
    for query, expected in QUERY_FIXTURES:
        rank = _rank_pos(index, tools, query, expected)
        if rank == 1:
            top1 += 1
        if 0 < rank <= 3:
            top3 += 1
        if 0 < rank <= 5:
            top5 += 1
        if not (0 < rank <= 3):
            failures.append((query, expected, rank, [tools[i].name for i in index.query(query, 5)]))

    n = len(QUERY_FIXTURES)
    print(f"\n=== Tool-selection eval ({n} queries) ===")
    print(f"top-1: {top1}/{n} ({100 * top1 / n:.1f}%)")
    print(f"top-3: {top3}/{n} ({100 * top3 / n:.1f}%)")
    print(f"top-5: {top5}/{n} ({100 * top5 / n:.1f}%)")
    if failures:
        print("\nQueries missing the expected tool from top-3:")
        for q, exp, rank, top5_names in failures:
            rank_str = f"rank {rank}" if rank else "missing"
            print(f"  - {q!r} -> {exp!r} ({rank_str}); top-5: {top5_names}")
