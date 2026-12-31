"""Tests for search_synapse tool via SearchService."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from synapse_mcp.connection_auth import ConnectionAuthError
from synapse_mcp.services.search_service import (
    DEFAULT_RETURN_FIELDS,
    SearchService,
)

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend():
    return "asyncio"


TS = "synapse_mcp.services.tool_service"


class TestSearchService:
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_search_params_when_searching_then_builds_correct_payload(
        self, mock_get_client
    ):
        # GIVEN a Synapse client that captures the search request
        captured = {}

        class FakeClient:
            async def rest_post_async(self, path, body):
                captured["path"] = path
                captured["body"] = json.loads(body)
                return {
                    "found": 1,
                    "start": 0,
                    "hits": [
                        {"id": "syn999", "name": "Cancer Study", "node_type": "project"}
                    ],
                    "facets": [],
                }

        mock_get_client.return_value = FakeClient()

        # WHEN we search with various filters
        result = await SearchService().search(
            MagicMock(),
            query_term="Cancer",
            name="Cancer",
            entity_type="Project",
            parent_id="syn123",
            limit=5,
            offset=2,
        )

        # THEN the payload is built correctly
        assert captured["path"] == "/search"
        payload = captured["body"]
        assert payload["queryTerm"] == ["Cancer"]
        assert payload["start"] == 2
        assert payload["size"] == 5
        assert payload["returnFields"] == ["name", "description", "node_type"]
        assert {"key": "node_type", "value": "project"} in payload["booleanQuery"]
        assert {"key": "parent_id", "value": "syn123"} in payload["booleanQuery"]
        assert not [c for c in payload["booleanQuery"] if c["key"] == "path"]
        assert result["hits"][0]["id"] == "syn999"

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_no_parent_id_when_searching_then_payload_is_unchanged(
        self, mock_get_client
    ):
        # GIVEN a Synapse client that captures the search request
        captured = {}

        class FakeClient:
            async def rest_post_async(self, path, body):
                captured["body"] = json.loads(body)
                return {"found": 0, "start": 0, "hits": [], "facets": []}

        mock_get_client.return_value = FakeClient()

        # WHEN we run a keyword search with a type filter and no parent_id
        await SearchService.search(
            MagicMock(), query_term="glioma", entity_type="file", limit=3
        )

        # THEN the request is exactly what it was before the parent_id fix
        assert captured["body"] == {
            "queryTerm": ["glioma"],
            "start": 0,
            "size": 3,
            "returnFields": ["name", "description", "node_type"],
            "booleanQuery": [{"key": "node_type", "value": "file"}],
        }

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_keyword_only_when_searching_then_no_boolean_query(
        self, mock_get_client
    ):
        # GIVEN a Synapse client that captures the search request
        captured = {}

        class FakeClient:
            async def rest_post_async(self, path, body):
                captured["body"] = json.loads(body)
                return {"found": 0, "start": 0, "hits": [], "facets": []}

        mock_get_client.return_value = FakeClient()

        # WHEN we search for a number as a keyword
        await SearchService.search(MagicMock(), query_term="4505")

        # THEN it is sent as free text with no filter
        assert captured["body"]["queryTerm"] == ["4505"]
        assert "booleanQuery" not in captured["body"]

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_invalid_return_fields_when_searching_then_retries_without_fields(
        self, mock_get_client
    ):
        # GIVEN a client that rejects return fields on first call
        class FakeClient:
            def __init__(self):
                self.calls = 0

            async def rest_post_async(self, path, body):
                self.calls += 1
                if self.calls == 1:
                    raise Exception(
                        "Invalid field name 'id' in return parameter"
                    )
                return {"found": 0, "start": 0, "hits": [], "facets": []}

        mock_get_client.return_value = FakeClient()

        # WHEN we search
        result = await SearchService().search(MagicMock())

        # THEN the result includes warnings about dropped fields
        assert result["original_query"]["returnFields"] == DEFAULT_RETURN_FIELDS
        assert result["dropped_return_fields"] == DEFAULT_RETURN_FIELDS
        assert result["warnings"]

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_expired_auth_when_searching_then_returns_error_dict(
        self, mock_get_client
    ):
        # GIVEN expired credentials
        mock_get_client.side_effect = ConnectionAuthError("missing context")

        # WHEN we search
        result = await SearchService().search(MagicMock())

        # THEN an auth error is returned
        assert "error" in result
        assert "Authentication required" in result["error"]


    @pytest.mark.parametrize(
        "kwargs, found, expect_warning",
        [
            ({"query_term": "gene_info", "parent_id": "syn123"}, 0, True),
            ({"query_term": "gene_info.json", "parent_id": "syn123"}, 2, False),
            ({"query_term": "gene_info"}, 0, False),
        ],
    )
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_parent_id_with_no_hits_when_searching_then_warns(
        self, mock_get_client, kwargs, found, expect_warning
    ):
        # GIVEN a Synapse client returning a fixed hit count
        class FakeClient:
            async def rest_post_async(self, path, body):
                return {"found": found, "start": 0, "hits": [], "facets": []}

        mock_get_client.return_value = FakeClient()

        # WHEN we search
        result = await SearchService.search(MagicMock(), **kwargs)

        # THEN only a parent-scoped search with no hits explains why
        if expect_warning:
            (warning,) = result["warnings"]
            assert warning.startswith("No results directly inside syn123.")
            assert "get_entity_children" in warning
            assert "whole names" in warning
        else:
            assert "warnings" not in result

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_search_failure_when_searching_then_error_names_inputs(
        self, mock_get_client
    ):
        # GIVEN a Synapse client whose search call fails
        class FakeClient:
            async def rest_post_async(self, path, body):
                raise RuntimeError("search backend unavailable")

        mock_get_client.return_value = FakeClient()

        # WHEN we search
        result = await SearchService.search(
            MagicMock(), query_term="glioma", parent_id="syn123"
        )

        # THEN the error dict says which search failed
        assert "error" in result and "error_type" in result
        assert result["query_term"] == "glioma"
        assert result["parent_id"] == "syn123"


class TestSearchSynapseToolLayer:
    @pytest.mark.parametrize("bad_id", ["not-an-id", "4505", "syn", "syn\u00b2"])
    @patch("synapse_mcp.tools.SearchService.search", new_callable=AsyncMock)
    async def test_given_invalid_parent_id_when_called_then_rejected_before_service(
        self, mock_service, bad_id
    ):
        from synapse_mcp.tools import search_synapse

        # WHEN the tool is called with a parent_id that is not a Synapse ID
        result = await search_synapse(MagicMock(), query_term="glioma", parent_id=bad_id)

        # THEN it returns a validation error without invoking the service
        assert result["error"].startswith(f"Invalid Synapse ID: {bad_id}.")
        assert "query_term" in result["error"]
        assert result["error_type"] == "ValueError"
        mock_service.assert_not_called()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"query_term": "4505"},
            {"name": "Cancer"},
            {"query_term": "glioma", "entity_type": "file"},
            {"query_term": "glioma", "entity_types": ["file"], "limit": 2, "offset": 4},
        ],
    )
    @patch("synapse_mcp.tools.SearchService.search", new_callable=AsyncMock)
    async def test_given_keyword_search_when_called_then_reaches_service(
        self, mock_service, kwargs
    ):
        from synapse_mcp.tools import search_synapse

        mock_service.return_value = {"found": 1, "hits": []}

        # WHEN the tool is called without parent_id
        result = await search_synapse(MagicMock(), **kwargs)

        # THEN no ID validation runs and the arguments reach the service
        assert result == {"found": 1, "hits": []}
        call_kwargs = mock_service.call_args.kwargs
        for key, value in kwargs.items():
            assert call_kwargs[key] == value
        assert call_kwargs["parent_id"] is None

    @patch("synapse_mcp.tools.SearchService.search", new_callable=AsyncMock)
    async def test_given_valid_parent_id_when_called_then_forwarded_to_service(
        self, mock_service
    ):
        from synapse_mcp.tools import search_synapse

        mock_service.return_value = {"found": 1, "hits": []}

        # WHEN the tool is called with a valid parent_id
        await search_synapse(
            MagicMock(), query_term="Glioma_MDC_2025_test.zip", parent_id="syn63663299"
        )

        # THEN both the keyword and the parent reach the service
        call_kwargs = mock_service.call_args.kwargs
        assert call_kwargs["query_term"] == "Glioma_MDC_2025_test.zip"
        assert call_kwargs["parent_id"] == "syn63663299"

    async def test_description_states_parent_id_scope(self):
        from synapse_mcp import mcp

        tools = {t.name: t for t in await mcp.local_provider.list_tools()}

        # THEN the description tells the LLM the filter is direct children only
        assert "direct children only" in tools["search_synapse"].description
