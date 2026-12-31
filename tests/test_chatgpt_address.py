"""Tests for /chatgpt, the address that lists five read-only tools.

They go through the HTTP app, because what matters is what a client that
connects to each address can see and call.
"""

import asyncio
import base64
import functools
import hashlib
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from synapse_mcp import mcp
from synapse_mcp.app import grant_types_middleware
from synapse_mcp.chatgpt import CHATGPT_TOOLS, SynapseFastMCP, chatgpt_tools
from synapse_mcp.oauth.proxy import SessionAwareOAuthProxy

pytestmark = pytest.mark.anyio("asyncio")

BASE_URL = "http://localhost:9000"
CALLBACK = "http://localhost:1234/cb"
HEADERS = {"Accept": "application/json, text/event-stream"}

FIVE_TOOLS = {
    "search_synapse",
    "get_entity",
    "get_entity_annotations",
    "get_entity_children",
    "get_entity_provenance",
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def client():
    """The real server (token mode), with both addresses."""
    app = mcp.http_app(stateless_http=True, json_response=True)
    with TestClient(app, base_url=BASE_URL) as test_client:
        yield test_client


def rpc(client, path, method, **params):
    response = client.post(path, headers=HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert response.status_code == 200, response.text
    return response.json()


def tool_names(client, path):
    return [t["name"] for t in rpc(client, path, "tools/list")["result"]["tools"]]


class TestToolList:
    def test_chatgpt_lists_exactly_the_five_tools(self, client):
        names = tool_names(client, "/chatgpt")
        assert len(names) == 5
        assert set(names) == FIVE_TOOLS

    async def test_main_address_still_lists_the_whole_server(self, client):
        names = set(tool_names(client, "/mcp"))
        assert names == {t.name for t in await mcp.list_tools()}
        assert names != FIVE_TOOLS

    def test_chatgpt_tools_are_labelled_read_only(self, client):
        for tool in rpc(client, "/chatgpt", "tools/list")["result"]["tools"]:
            labels = tool["annotations"]
            assert labels["readOnlyHint"] is True, tool["name"]
            assert labels["destructiveHint"] is False, tool["name"]
            assert "openWorldHint" in labels, tool["name"]

    def test_chatgpt_offers_no_resources_or_prompts(self, client):
        assert rpc(client, "/chatgpt", "resources/list")["result"]["resources"] == []
        assert rpc(client, "/chatgpt", "prompts/list")["result"]["prompts"] == []

    async def test_no_mutating_tool_is_listed(self):
        assert not [t.name for t in await chatgpt_tools(mcp) if "mutation" in t.tags]

    async def test_descriptions_only_mention_tools_that_exist_there(self):
        others = {t.name for t in await mcp.local_provider.list_tools()} - FIVE_TOOLS
        for tool in await chatgpt_tools(mcp):
            mentioned = {n for n in others if re.search(rf"\b{n}\b", tool.description)}
            assert not mentioned, tool.name
            assert tool.description.startswith("Use this when"), tool.name

    async def test_a_missing_tool_stops_startup(self, monkeypatch):
        monkeypatch.setattr(
            "synapse_mcp.chatgpt.CHATGPT_TOOLS", (*CHATGPT_TOOLS, "get_renamed"))
        with pytest.raises(RuntimeError, match="get_renamed"):
            await chatgpt_tools(mcp)


class TestOtherToolsAreUnreachable:
    async def test_every_other_tool_is_unknown(self, client):
        catalog = {t.name for t in await mcp.local_provider.list_tools()}
        others = (catalog - FIVE_TOOLS) | {
            "search_tools", "call_read_tool", "call_write_tool"}
        assert len(others) > 60
        for name in sorted(others):
            result = rpc(client, "/chatgpt", "tools/call", name=name, arguments={})
            assert "Unknown tool" in json.dumps(result), (name, result)

    def test_listed_tool_runs(self, client, monkeypatch):
        async def fake_get_entity(ctx, entity_id, *args, **kwargs):
            return {"id": entity_id, "name": "Example"}

        monkeypatch.setattr(
            "synapse_mcp.tools.EntityService.get_entity", fake_get_entity)
        result = rpc(client, "/chatgpt", "tools/call",
                     name="get_entity", arguments={"entity_id": "syn123456"})
        assert result["result"]["structuredContent"]["name"] == "Example"


class TestEntityChildrenTool:
    """get_entity_children pages by token through the listed tool (DPE-1917)."""

    def test_caller_pages_by_passing_the_token_back(self, client, monkeypatch):
        received = []
        pages = {
            None: {"entity_id": "syn123456", "results": [{"id": "syn1"}, {"id": "syn2"}],
                   "next_page_token": "tok-2"},
            "tok-2": {"entity_id": "syn123456", "results": [{"id": "syn3"}],
                      "next_page_token": None},
        }

        async def fake_get_children(ctx, entity_id, next_page_token=None):
            received.append((entity_id, next_page_token))
            return pages[next_page_token]

        monkeypatch.setattr(
            "synapse_mcp.tools.EntityService.get_children", fake_get_children)

        first = rpc(client, "/chatgpt", "tools/call", name="get_entity_children",
                    arguments={"entity_id": "syn123456"})["result"]["structuredContent"]
        second = rpc(client, "/chatgpt", "tools/call", name="get_entity_children",
                     arguments={"entity_id": "syn123456",
                                "next_page_token": first["next_page_token"]},
                     )["result"]["structuredContent"]

        assert received == [("syn123456", None), ("syn123456", "tok-2")]
        assert [c["id"] for c in first["results"] + second["results"]] == [
            "syn1", "syn2", "syn3"]
        assert second["next_page_token"] is None

    def test_invalid_id_returns_an_error_dict(self, client):
        result = rpc(client, "/chatgpt", "tools/call", name="get_entity_children",
                     arguments={"entity_id": "not-an-id"})["result"]["structuredContent"]
        assert result == {"error": "Invalid Synapse ID: not-an-id"}

    def test_description_points_to_get_entity_for_full_metadata(self, client):
        tools = rpc(client, "/chatgpt", "tools/list")["result"]["tools"]
        description = next(
            t["description"] for t in tools if t["name"] == "get_entity_children")
        # Only the primary text: the generated "Related terms:" and
        # "Distinct from:" lines already name get_entity as a sibling.
        primary = description.split("\n\nRelated terms:")[0]
        assert re.search(r"\bget_entity\b(?!_)", primary)
        assert "full metadata" in primary
        # A Link child: the caller is told to ask the user which one they want,
        # and get_entity says how to fetch the Link itself.
        assert "Link" in primary and "ask the user" in primary
        get_entity_description = next(
            t["description"] for t in tools if t["name"] == "get_entity")
        assert "follow_link=False returns the Link itself" in get_entity_description

    def test_get_entity_passes_follow_link_through(self, client, monkeypatch):
        received = []

        async def fake_get_entity(ctx, entity_id, follow_link=True):
            received.append((entity_id, follow_link))
            return {"id": entity_id}

        monkeypatch.setattr(
            "synapse_mcp.tools.EntityService.get_entity", fake_get_entity)

        rpc(client, "/chatgpt", "tools/call", name="get_entity",
            arguments={"entity_id": "syn123456"})
        rpc(client, "/chatgpt", "tools/call", name="get_entity",
            arguments={"entity_id": "syn123456", "follow_link": False})

        assert received == [("syn123456", True), ("syn123456", False)]


@pytest.fixture
def oauth_client(monkeypatch, tmp_path):
    """A server with sign-in turned on, holding the same tools."""
    registry = SimpleNamespace(load_one=lambda _: None, save=lambda _: None)
    monkeypatch.setattr(
        "synapse_mcp.oauth.proxy.create_client_registry", lambda *_, **__: registry)
    monkeypatch.setattr("fastmcp.settings.home", tmp_path)
    proxy = SessionAwareOAuthProxy(
        upstream_authorization_endpoint="https://signin.example.org",
        upstream_token_endpoint="https://token.example.org",
        upstream_client_id="client",
        upstream_client_secret="secret" * 8,
        redirect_path="/oauth/callback",
        token_verifier=SimpleNamespace(
            required_scopes=["openid", "view"], scopes_supported=["openid", "view"]),
        base_url=BASE_URL,
        valid_scopes=["openid", "view", "modify"],
    )
    server = SynapseFastMCP("Test", auth=proxy)
    for tool in asyncio.run(mcp.local_provider.list_tools()):
        server.add_tool(tool)
    app = server.http_app(stateless_http=True, middleware=[grant_types_middleware])
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as test_client:
        test_client.proxy = proxy
        yield test_client


def authorize(client, resource, scope="openid view"):
    client_id = client.post("/register", json={
        "client_name": "ChatGPT", "redirect_uris": [CALLBACK],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none",
        "scope": "openid view modify",
    }).json()["client_id"]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(b"a" * 50).digest()).rstrip(b"=").decode()
    return client.get("/authorize", params={
        "client_id": client_id, "redirect_uri": CALLBACK, "response_type": "code",
        "code_challenge": challenge, "code_challenge_method": "S256",
        "state": "s", "scope": scope, "resource": resource,
    }).headers["location"]


class TestSignIn:
    @pytest.mark.parametrize("path", ["/chatgpt", "/mcp"])
    def test_requests_without_a_token_are_refused(self, oauth_client, path):
        response = oauth_client.post(path, headers=HEADERS, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 401
        assert (f"{BASE_URL}/.well-known/oauth-protected-resource{path}"
                in response.headers["www-authenticate"])

    def test_chatgpt_metadata_names_its_own_address(self, oauth_client):
        data = oauth_client.get("/.well-known/oauth-protected-resource/chatgpt").json()
        assert data["resource"] == f"{BASE_URL}/chatgpt"
        assert data["scopes_supported"] == ["openid", "view"]

    def test_authorization_server_metadata_is_served_for_chatgpt(self, oauth_client):
        url = "/.well-known/oauth-authorization-server"
        root = oauth_client.get(url).json()
        assert oauth_client.get(f"{url}/chatgpt").json() == root

    @pytest.mark.parametrize("resource", [
        f"{BASE_URL}/mcp", f"{BASE_URL}/chatgpt",
        f"{BASE_URL}/chatgpt/", f"{BASE_URL}/chatgpt?x=1"])
    def test_sign_in_starts_for_both_addresses(self, oauth_client, resource):
        assert authorize(oauth_client, resource).startswith(f"{BASE_URL}/consent")

    @pytest.mark.parametrize("resource", [
        "https://evil.example.org/chatgpt", f"{BASE_URL}/other",
        f"{BASE_URL}/chatgpt/extra"])
    def test_sign_in_is_refused_for_any_other_address(self, oauth_client, resource):
        location = authorize(oauth_client, resource)
        assert location.startswith(CALLBACK)
        assert "error=" in location and "code=" not in location


def saved_scopes(client, location):
    """The scopes FastMCP saved for this sign-in, which it sends to Synapse."""
    [txn_id] = parse_qs(urlparse(location).query)["txn_id"]
    transaction = client.portal.call(
        functools.partial(client.proxy._transaction_store.get, key=txn_id))
    return transaction.scopes


class TestScopes:
    @pytest.mark.parametrize("scope", [
        "openid view modify", "openid modify", "openid", "openid view"])
    def test_chatgpt_sign_in_is_granted_only_view(self, oauth_client, scope):
        location = authorize(oauth_client, f"{BASE_URL}/chatgpt", scope=scope)
        assert saved_scopes(oauth_client, location) == ["openid", "view"]

    def test_main_address_keeps_the_requested_scopes(self, oauth_client):
        location = authorize(oauth_client, f"{BASE_URL}/mcp", scope="openid view modify")
        assert saved_scopes(oauth_client, location) == ["openid", "view", "modify"]

    def test_chatgpt_sign_in_log_shows_requested_and_granted(self, oauth_client, caplog):
        with caplog.at_level("INFO", logger="synapse_mcp.oauth"):
            authorize(oauth_client, f"{BASE_URL}/chatgpt", scope="openid view modify")
        [message] = [r.getMessage() for r in caplog.records
                     if r.getMessage().startswith("Sign-in started")]
        assert f"resource={BASE_URL}/chatgpt" in message
        assert "scopes_requested=openid view modify" in message
        assert "scopes_to_synapse=openid view" in message
        assert "scopes_to_synapse=openid view modify" not in message
