"""Tests for FormService."""

import json
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client, FastMCP
from synapseclient.models.mixins.form import StateEnum

from synapse_mcp import mcp
from synapse_mcp.connection_auth import ConnectionAuthError
from synapse_mcp.discovery import SplitCallTransform
from synapse_mcp.services.form_service import FormService

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend():
    return "asyncio"


TS = "synapse_mcp.services.tool_service"

REVIEWER_STATES = ["SUBMITTED_WAITING_FOR_REVIEW", "ACCEPTED", "REJECTED"]
OWNER_STATES = ["WAITING_FOR_SUBMISSION", *REVIEWER_STATES]


def _empty_page_client():
    client = MagicMock()
    client.rest_post_async = AsyncMock(
        return_value={"page": [], "nextPageToken": None}
    )
    return client


async def _proxy_server():
    """Serve the registered list_form_data behind call_read_tool, without auth.

    The global app turns on OAuth when its credentials are exported, and an
    in-memory call carries no bearer token, so it would be rejected before it
    reached the tool.
    """
    tools = {t.name: t for t in await mcp._list_tools()}
    server = FastMCP("list-form-data-proxy-test")
    server.add_tool(tools["list_form_data"])
    server.add_transform(
        SplitCallTransform(max_results=7, call_tool_name="call_read_tool")
    )
    return server


def _sent(client):
    """Return the URI and decoded body of the single POST that was made."""
    client.rest_post_async.assert_awaited_once()
    kwargs = client.rest_post_async.call_args.kwargs
    return kwargs["uri"], json.loads(kwargs["body"])


class TestListFormData:
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_group_id_when_listed_then_returns_one_page_with_token(
        self, mock_get_client
    ):
        # GIVEN /form/data/list returns a page plus a continuation token.
        client = MagicMock()
        client.rest_post_async = AsyncMock(
            return_value={
                "page": [
                    {"formDataId": "fd-1", "submissionStatus": "SUBMITTED"},
                    {"formDataId": "fd-2", "submissionStatus": "ACCEPTED"},
                ],
                "nextPageToken": "fd-tok-2",
            }
        )
        mock_get_client.return_value = client

        # WHEN we list form data for the group
        result = await FormService.list_form_data(
            MagicMock(), group_id="9"
        )

        # THEN we get a single page surfacing the next token, and the
        # request hits the caller-scoped endpoint with no token in body.
        assert result["group_id"] == "9"
        assert result["next_page_token"] == "fd-tok-2"
        assert [r["formDataId"] for r in result["results"]] == ["fd-1", "fd-2"]
        assert client.rest_post_async.call_args.kwargs["uri"] == "/form/data/list"
        body = json.loads(client.rest_post_async.call_args.kwargs["body"])
        assert body == {"groupId": "9", "filterByState": OWNER_STATES}

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_filter_and_reviewer_when_listed_then_routes_to_reviewer(
        self, mock_get_client
    ):
        # GIVEN a state filter and reviewer flag
        client = MagicMock()
        client.rest_post_async = AsyncMock(
            return_value={"page": [], "nextPageToken": None}
        )
        mock_get_client.return_value = client

        # WHEN we list with filter_by_state and as_reviewer
        await FormService.list_form_data(
            MagicMock(),
            group_id="9",
            filter_by_state=["submitted_waiting_for_review", "accepted"],
            as_reviewer=True,
        )

        # THEN the reviewer URI is used and filterByState rides in the body.
        assert (
            client.rest_post_async.call_args.kwargs["uri"]
            == "/form/data/list/reviewer"
        )
        body = json.loads(client.rest_post_async.call_args.kwargs["body"])
        assert body == {
            "groupId": "9",
            "filterByState": [
                "SUBMITTED_WAITING_FOR_REVIEW",
                "ACCEPTED",
            ],
        }

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_token_when_listed_then_forwards_in_body(
        self, mock_get_client
    ):
        # GIVEN a caller paginating with a previous page's token
        client = MagicMock()
        client.rest_post_async = AsyncMock(
            return_value={"page": [], "nextPageToken": None}
        )
        mock_get_client.return_value = client

        # WHEN we ask for the next page
        result = await FormService.list_form_data(
            MagicMock(), group_id="9", next_page_token="fd-tok-2"
        )

        # THEN the token rides in the body and the response surfaces a
        # null next_page_token (signalling end of pagination).
        body = json.loads(client.rest_post_async.call_args.kwargs["body"])
        assert body == {
            "groupId": "9",
            "filterByState": OWNER_STATES,
            "nextPageToken": "fd-tok-2",
        }
        assert result["next_page_token"] is None
        assert result["results"] == []

    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_expired_auth_when_listing_then_returns_error_dict(
        self, mock_get_client
    ):
        # GIVEN expired credentials
        mock_get_client.side_effect = ConnectionAuthError("expired")

        # WHEN we list form data
        result = await FormService.list_form_data(
            MagicMock(), group_id="9"
        )

        # THEN the auth error comes back as a single error dict
        # (the response shape is now a dict, not a list).
        assert isinstance(result, dict)
        assert "Authentication required" in result["error"]
        assert result["group_id"] == "9"


class TestListFormDataStates:
    @pytest.mark.parametrize("change_case", [str.lower, str.upper])
    @pytest.mark.parametrize(
        "as_reviewer, uri, state",
        [(False, "/form/data/list", s) for s in OWNER_STATES]
        + [(True, "/form/data/list/reviewer", s) for s in REVIEWER_STATES],
    )
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_valid_state_in_either_case_then_sends_uppercase(
        self, mock_get_client, as_reviewer, uri, state, change_case
    ):
        client = mock_get_client.return_value = _empty_page_client()

        await FormService.list_form_data(
            MagicMock(),
            group_id="9",
            filter_by_state=[change_case(state)],
            as_reviewer=as_reviewer,
        )

        assert _sent(client) == (
            uri, {"groupId": "9", "filterByState": [state]}
        )

    @pytest.mark.parametrize("change_case", [str.lower, str.upper])
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_filter_and_token_as_reviewer_then_sends_both_in_order(
        self, mock_get_client, change_case
    ):
        client = mock_get_client.return_value = _empty_page_client()

        await FormService.list_form_data(
            MagicMock(),
            group_id="9",
            filter_by_state=[change_case("REJECTED"), change_case("ACCEPTED")],
            as_reviewer=True,
            next_page_token="fd-tok-2",
        )

        assert _sent(client) == (
            "/form/data/list/reviewer",
            {
                "groupId": "9",
                "filterByState": ["REJECTED", "ACCEPTED"],
                "nextPageToken": "fd-tok-2",
            },
        )

    @pytest.mark.parametrize("no_filter", [None, []])
    @pytest.mark.parametrize(
        "as_reviewer, uri, states",
        [
            (False, "/form/data/list", OWNER_STATES),
            (True, "/form/data/list/reviewer", REVIEWER_STATES),
        ],
    )
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_no_filter_then_sends_every_state_for_the_mode(
        self, mock_get_client, as_reviewer, uri, states, no_filter
    ):
        client = mock_get_client.return_value = _empty_page_client()

        await FormService.list_form_data(
            MagicMock(),
            group_id="9",
            filter_by_state=no_filter,
            as_reviewer=as_reviewer,
        )

        assert _sent(client) == (
            uri, {"groupId": "9", "filterByState": states}
        )

    @pytest.mark.parametrize(
        "state", ["waiting_for_submission", "WAITING_FOR_SUBMISSION"]
    )
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_waiting_for_submission_as_reviewer_then_errors(
        self, mock_get_client, state
    ):
        client = mock_get_client.return_value = _empty_page_client()

        result = await FormService.list_form_data(
            MagicMock(),
            group_id="9",
            filter_by_state=[state],
            as_reviewer=True,
        )

        assert result == {
            "error": (
                f"State '{state}' is not allowed when as_reviewer=True. "
                "Valid values: submitted_waiting_for_review, accepted, "
                "rejected"
            ),
            "error_type": "ValueError",
            "group_id": "9",
            "as_reviewer": True,
        }
        client.rest_post_async.assert_not_awaited()

    @pytest.mark.parametrize(
        "as_reviewer, valid",
        [
            (
                False,
                "waiting_for_submission, submitted_waiting_for_review, "
                "accepted, rejected",
            ),
            (True, "submitted_waiting_for_review, accepted, rejected"),
        ],
    )
    @pytest.mark.parametrize("states", [["bogus"], ["accepted", "bogus"]])
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_unknown_state_then_error_lists_valid_values(
        self, mock_get_client, states, as_reviewer, valid
    ):
        client = mock_get_client.return_value = _empty_page_client()

        result = await FormService.list_form_data(
            MagicMock(),
            group_id="9",
            filter_by_state=states,
            as_reviewer=as_reviewer,
        )

        assert result == {
            "error": f"Unknown state 'bogus'. Valid values: {valid}",
            "error_type": "ValueError",
            "group_id": "9",
            "as_reviewer": as_reviewer,
        }
        client.rest_post_async.assert_not_awaited()

    @pytest.mark.parametrize(
        "arguments, uri, states",
        [
            (
                {"filter_by_state": ["accepted"], "as_reviewer": True},
                "/form/data/list/reviewer",
                ["ACCEPTED"],
            ),
            ({}, "/form/data/list", OWNER_STATES),
        ],
    )
    @patch(f"{TS}.get_synapse_client", new_callable=AsyncMock)
    async def test_given_call_through_mcp_then_filter_reaches_the_api(
        self, mock_get_client, arguments, uri, states
    ):
        client = mock_get_client.return_value = _empty_page_client()

        async with Client(await _proxy_server()) as mcp_client:
            await mcp_client.call_tool(
                "call_read_tool",
                {
                    "name": "list_form_data",
                    "arguments": {"group_id": "9", **arguments},
                },
            )

        assert _sent(client) == (
            uri, {"groupId": "9", "filterByState": states}
        )

    async def test_tool_description_documents_every_state(self):
        # The states are prose in the tool description, so pin them to
        # the SDK enum the service validates against.
        tools = {t.name: t for t in await mcp._list_tools()}
        description = tools["list_form_data"].description
        documented = description.split("filter_by_state values: ")[1]
        documented = documented.split(")")[0]

        assert re.findall(r"'(\w+)'", documented) == [
            state.value.lower() for state in StateEnum
        ]
