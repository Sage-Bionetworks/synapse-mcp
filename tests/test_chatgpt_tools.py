"""A ChatGPT sign-in sees only the five tools OpenAI reviews.

``SessionAwareOAuthProxy.load_access_token`` records the MCP client on the
access token, and ``chatgpt_tools_middleware`` limits a ChatGPT client to
``CHATGPT_TOOLS``. Every other client keeps the full list. The tests drive the
middleware through an in-memory MCP client with a fake token in the request
auth context, so nothing reaches Synapse.
"""

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from starlette.testclient import TestClient

from synapse_mcp import mcp
from synapse_mcp.auth_middleware import (
    CHATGPT_TOOLS,
    chatgpt_tools_middleware,
    is_chatgpt_client,
    write_scope_middleware,
)
from synapse_mcp.oauth.proxy import MCP_CLIENT_CLAIM, SessionAwareOAuthProxy
from synapse_mcp.services.tool_service import MUTATION_TAG, WRITE_SCOPE

pytestmark = pytest.mark.anyio("asyncio")

REPO_ROOT = Path(__file__).resolve().parent.parent
PROXY = "synapse_mcp.oauth.proxy"
READ_SCOPES = ["openid", "view"]
ALL_SCOPES = ["openid", "view", WRITE_SCOPE]

# Shapes from https://developers.openai.com/apps-sdk/build/auth
CHATGPT_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
CHATGPT_CALLBACK_REDIRECT = "https://chatgpt.com/connector/oauth/abc123"
CHATGPT_CIMD_ID = "https://chatgpt.com/oauth/client.json"
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"

CHATGPT = {"client_id": "dcr-chatgpt", "redirect_uris": [CHATGPT_REDIRECT]}
CLAUDE = {"client_id": "dcr-claude", "redirect_uris": [CLAUDE_REDIRECT]}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@contextmanager
def signed_in(scopes, mcp_client=None):
    """Set the request's access token, optionally naming its MCP client."""
    claims = {} if mcp_client is None else {MCP_CLIENT_CLAIM: mcp_client}
    token = AccessToken(token="fake", client_id="synapse", scopes=scopes, claims=claims)
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        yield
    finally:
        auth_context_var.reset(reset)


async def _listed_names(server, scopes, mcp_client):
    with signed_in(scopes, mcp_client):
        async with Client(server) as client:
            return {tool.name for tool in await client.list_tools()}


class TestIsChatGPTClient:
    @pytest.mark.parametrize("client_id, redirect_uris", [
        ("dcr-1", [CHATGPT_REDIRECT]),
        ("dcr-1", [CHATGPT_CALLBACK_REDIRECT]),
        ("dcr-1", [CLAUDE_REDIRECT, CHATGPT_REDIRECT]),
        (CHATGPT_CIMD_ID, []),
        ("https://chatgpt.com/oauth/abc123/client.json", []),
    ])
    def test_recognises_chatgpt(self, client_id, redirect_uris):
        assert is_chatgpt_client(client_id, redirect_uris)

    @pytest.mark.parametrize("client_id, redirect_uris", [
        ("dcr-1", [CLAUDE_REDIRECT]),
        ("dcr-1", []),
        ("dcr-1", ["http://chatgpt.com/connector_platform_oauth_redirect"]),
        ("dcr-1", ["https://chatgpt.com.evil.example/cb"]),
        ("dcr-1", ["https://evil.example/chatgpt.com"]),
        ("https://evil.example/oauth/client.json", []),
        ("chatgpt.com", []),
    ])
    def test_rejects_other_clients(self, client_id, redirect_uris):
        assert not is_chatgpt_client(client_id, redirect_uris)


class TestChatGPTToolList:
    async def test_every_chatgpt_tool_exists_and_is_read_only(self):
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        assert CHATGPT_TOOLS <= set(tools)
        assert not [n for n in CHATGPT_TOOLS if MUTATION_TAG in tools[n].tags]


@pytest.fixture
async def catalog():
    """The real tool catalog behind the OAuth-mode tool middleware."""
    tools = await mcp.list_tools()
    server = FastMCP(
        "chatgpt-test",
        middleware=[write_scope_middleware(), chatgpt_tools_middleware()],
    )
    for tool in tools:
        server.add_tool(tool)
    every = {tool.name for tool in tools}
    reads = {tool.name for tool in tools if MUTATION_TAG not in tool.tags}
    return server, every, reads


class TestToolsList:
    @pytest.mark.parametrize("scopes", [READ_SCOPES, ALL_SCOPES])
    async def test_chatgpt_lists_only_its_tools(self, catalog, scopes):
        server, _, _ = catalog

        assert await _listed_names(server, scopes, CHATGPT) == CHATGPT_TOOLS

    async def test_chatgpt_cimd_client_lists_only_its_tools(self, catalog):
        server, _, _ = catalog
        cimd = {"client_id": CHATGPT_CIMD_ID, "redirect_uris": []}

        assert await _listed_names(server, ALL_SCOPES, cimd) == CHATGPT_TOOLS

    async def test_other_clients_keep_the_full_list(self, catalog):
        server, every, reads = catalog

        assert await _listed_names(server, ALL_SCOPES, CLAUDE) == every
        assert await _listed_names(server, READ_SCOPES, CLAUDE) == reads

    async def test_token_without_client_claim_is_unchanged(self, catalog):
        server, every, _ = catalog

        assert await _listed_names(server, ALL_SCOPES, None) == every


class TestOtherComponents:
    @pytest.fixture
    def server(self):
        calls = []
        server = FastMCP("chatgpt-call-test", middleware=[chatgpt_tools_middleware()])

        @server.tool(name="get_entity")
        def get_entity() -> str:
            calls.append("get_entity")
            return "entity"

        @server.tool(name="get_wiki_page")
        def get_wiki_page() -> str:
            calls.append("get_wiki_page")
            return "wiki"

        @server.resource("synapse://example")
        def example() -> str:
            return "example"

        @server.prompt
        def explore() -> str:
            return "explore"

        return server, calls

    async def test_chatgpt_cannot_call_an_unlisted_tool(self, server):
        server, calls = server
        with signed_in(ALL_SCOPES, CHATGPT):
            async with Client(server) as client:
                result = await client.call_tool("get_wiki_page", {}, raise_on_error=False)

        assert result.is_error
        assert calls == []

    async def test_chatgpt_can_call_a_listed_tool(self, server):
        server, calls = server
        with signed_in(READ_SCOPES, CHATGPT):
            async with Client(server) as client:
                result = await client.call_tool("get_entity", {})

        assert not result.is_error
        assert calls == ["get_entity"]

    async def test_chatgpt_sees_no_resources_or_prompts(self, server):
        server, _ = server
        with signed_in(READ_SCOPES, CHATGPT):
            async with Client(server) as client:
                assert await client.list_resources() == []
                assert await client.list_prompts() == []

    async def test_other_clients_see_resources_and_prompts(self, server):
        server, _ = server
        with signed_in(READ_SCOPES, CLAUDE):
            async with Client(server) as client:
                assert len(await client.list_resources()) == 1
                assert len(await client.list_prompts()) == 1


@pytest.fixture
def proxy(monkeypatch, tmp_path):
    """A real proxy whose upstream token check is replaced."""
    registry = SimpleNamespace(load_one=lambda _: None, save=lambda _: None)
    monkeypatch.setattr(f"{PROXY}.create_client_registry", lambda *_, **__: registry)
    monkeypatch.setattr("fastmcp.settings.home", tmp_path)
    proxy = SessionAwareOAuthProxy(
        upstream_authorization_endpoint="https://signin.example.org",
        upstream_token_endpoint="https://token.example.org",
        upstream_client_id="synapse",
        upstream_client_secret="secret" * 8,
        redirect_path="/oauth/callback",
        token_verifier=SimpleNamespace(
            required_scopes=READ_SCOPES, scopes_supported=READ_SCOPES),
        base_url="http://localhost:9000",
        valid_scopes=ALL_SCOPES,
    )
    proxy.set_mcp_path("/mcp")

    async def upstream_check(self, token):
        return AccessToken(
            token="upstream", client_id="synapse", scopes=READ_SCOPES,
            claims={"sub": "123"})

    monkeypatch.setattr(f"{PROXY}.OAuthProxy.load_access_token", upstream_check)
    return proxy


def _token(proxy, client_id):
    return proxy.jwt_issuer.issue_access_token(
        client_id=client_id, scopes=READ_SCOPES, jti="jti-1")


class TestLoadAccessToken:
    async def test_records_a_registered_client_and_its_redirects(self, proxy):
        proxy.get_client = AsyncMock(return_value=SimpleNamespace(
            redirect_uris=[CHATGPT_REDIRECT]))

        access = await proxy.load_access_token(_token(proxy, "dcr-chatgpt"))

        assert access.claims["sub"] == "123"
        assert access.claims[MCP_CLIENT_CLAIM] == CHATGPT
        proxy.get_client.assert_awaited_once_with("dcr-chatgpt")

    async def test_cimd_client_is_named_without_a_lookup(self, proxy):
        proxy.get_client = AsyncMock()

        access = await proxy.load_access_token(_token(proxy, CHATGPT_CIMD_ID))

        assert access.claims[MCP_CLIENT_CLAIM] == {
            "client_id": CHATGPT_CIMD_ID, "redirect_uris": []}
        proxy.get_client.assert_not_awaited()

    async def test_unknown_client_has_no_redirects(self, proxy):
        proxy.get_client = AsyncMock(return_value=None)

        access = await proxy.load_access_token(_token(proxy, "dcr-gone"))

        assert access.claims[MCP_CLIENT_CLAIM] == {
            "client_id": "dcr-gone", "redirect_uris": []}

    async def test_failed_client_lookup_keeps_the_token(self, proxy):
        proxy.get_client = AsyncMock(side_effect=ConnectionError("redis down"))

        access = await proxy.load_access_token(_token(proxy, "dcr-chatgpt"))

        assert access.claims["sub"] == "123"
        assert access.claims[MCP_CLIENT_CLAIM] == {
            "client_id": "dcr-chatgpt", "redirect_uris": []}

    async def test_rejected_token_stays_rejected(self, proxy, monkeypatch):
        async def rejected(self, token):
            return None

        monkeypatch.setattr(f"{PROXY}.OAuthProxy.load_access_token", rejected)

        assert await proxy.load_access_token(_token(proxy, "dcr-chatgpt")) is None

    async def test_recorded_client_drives_the_tool_list(self, proxy, catalog):
        """The claim the proxy writes is the one the middleware reads."""
        server, _, _ = catalog
        proxy.get_client = AsyncMock(return_value=SimpleNamespace(
            redirect_uris=[CHATGPT_REDIRECT]))
        access = await proxy.load_access_token(_token(proxy, "dcr-chatgpt"))

        reset = auth_context_var.set(AuthenticatedUser(access))
        try:
            async with Client(server) as client:
                names = {tool.name for tool in await client.list_tools()}
        finally:
            auth_context_var.reset(reset)

        assert names == CHATGPT_TOOLS


class TestOverHTTP:
    """A real bearer token through FastMCP's HTTP auth, not a hand-set context.

    This is the path ChatGPT takes: the bearer check calls the proxy's
    ``load_access_token``, and the middleware reads the token from the request.
    If FastMCP stopped calling the override, ChatGPT would get the full list.
    """

    @pytest.fixture
    async def http(self, proxy):
        server = FastMCP(
            "chatgpt-http-test",
            auth=proxy,
            middleware=[write_scope_middleware(), chatgpt_tools_middleware()],
        )
        for tool in await mcp.list_tools():
            server.add_tool(tool)
        # Stateless JSON keeps the exchange to one plain POST per request.
        app = server.http_app(stateless_http=True, json_response=True)
        with TestClient(app, base_url="http://localhost:9000") as client:
            yield client

    @staticmethod
    def _listed(http, token):
        response = http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert response.status_code == 200, response.text
        return {tool["name"] for tool in response.json()["result"]["tools"]}

    async def test_chatgpt_token_lists_only_its_tools(self, proxy, http):
        proxy.get_client = AsyncMock(return_value=SimpleNamespace(
            redirect_uris=[CHATGPT_REDIRECT]))

        assert self._listed(http, _token(proxy, "dcr-chatgpt")) == CHATGPT_TOOLS

    async def test_other_token_keeps_the_read_list(self, proxy, catalog, http):
        _, _, reads = catalog
        proxy.get_client = AsyncMock(return_value=SimpleNamespace(
            redirect_uris=[CLAUDE_REDIRECT]))

        assert self._listed(http, _token(proxy, "dcr-claude")) == reads

    async def test_missing_token_is_refused(self, http):
        response = http.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

        assert response.status_code == 401


SNAPSHOT = Path(__file__).parent / "snapshots" / "chatgpt_tools.json"
UPDATE_SNAPSHOT_ENV = "UPDATE_CHATGPT_SNAPSHOT"


async def test_chatgpt_tool_metadata_matches_snapshot(catalog):
    """Pin exactly what ChatGPT is shown, because merging it publishes it.

    OpenAI rescans the live server daily and can't be held back, so any change
    here (including ``Related terms:`` / ``Distinct from:`` lines rendered from
    *other* tools' synonyms and siblings) reaches the published plugin.
    """
    server, _, _ = catalog
    with signed_in(ALL_SCOPES, CHATGPT):
        async with Client(server) as client:
            tools = await client.list_tools()
    current = sorted(
        (tool.model_dump(mode="json", by_alias=True, exclude_none=True)
         for tool in tools),
        key=lambda tool: tool["name"],
    )

    if os.environ.get(UPDATE_SNAPSHOT_ENV):
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")

    assert current == json.loads(SNAPSHOT.read_text()), (
        "ChatGPT's tool metadata changed. OpenAI's daily scan will pick this up "
        "from the live server once it's deployed. If the change is intended, "
        f"regenerate with `{UPDATE_SNAPSHOT_ENV}=1 uv run pytest "
        "tests/test_chatgpt_tools.py -k snapshot` and commit the diff."
    )


def _middleware_in_child(env_overrides, drop):
    """Import ``synapse_mcp.app`` in a fresh interpreter; return middleware names."""
    env = {**os.environ, **env_overrides}
    for key in drop:
        env.pop(key, None)
    env.pop("REDIS_URL", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from synapse_mcp.app import mcp; "
            "print(','.join(type(m).__name__ for m in mcp.middleware))",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-1].split(",")


def test_oauth_mode_installs_chatgpt_tools_middleware():
    names = _middleware_in_child(
        {"SYNAPSE_OAUTH_CLIENT_ID": "client", "SYNAPSE_OAUTH_CLIENT_SECRET": "secret"},
        drop=("SYNAPSE_PAT",),
    )

    assert "ChatGPTToolsMiddleware" in names


def test_pat_mode_does_not_install_chatgpt_tools_middleware():
    names = _middleware_in_child(
        {"SYNAPSE_PAT": "dummy-for-tests"},
        drop=("SYNAPSE_OAUTH_CLIENT_ID", "SYNAPSE_OAUTH_CLIENT_SECRET"),
    )

    assert "ChatGPTToolsMiddleware" not in names
