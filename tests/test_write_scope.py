"""Write/destructive tools are listed and callable only with the ``modify`` scope.

``auth_middleware.write_scope_middleware`` keys on the ``mutation`` tag that
``@service_tool`` attaches to every write/destructive tool. These tests drive
it through an in-memory MCP client with a fake access token in the request
auth context, so nothing reaches Synapse.
"""

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

from synapse_mcp import mcp
from synapse_mcp.auth_middleware import write_scope_middleware
from synapse_mcp.services.tool_service import MUTATION_TAG, WRITE_SCOPE

pytestmark = pytest.mark.anyio("asyncio")

REPO_ROOT = Path(__file__).resolve().parent.parent
READ_SCOPES = ["openid", "view"]
ALL_SCOPES = ["openid", "view", WRITE_SCOPE]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@contextmanager
def signed_in(scopes):
    """Set the request's access token; ``None`` means no token at all."""
    user = (
        None
        if scopes is None
        else AuthenticatedUser(
            AccessToken(token="fake", client_id="client", scopes=scopes)
        )
    )
    reset = auth_context_var.set(user)
    try:
        yield
    finally:
        auth_context_var.reset(reset)


async def _listed_names(server, scopes):
    with signed_in(scopes):
        async with Client(server) as client:
            return {tool.name for tool in await client.list_tools()}


@pytest.fixture
async def catalog():
    """The real tool catalog behind the write-scope middleware."""
    tools = await mcp.list_tools()
    server = FastMCP("scope-test", middleware=[write_scope_middleware()])
    for tool in tools:
        server.add_tool(tool)
    every = {tool.name for tool in tools}
    reads = {tool.name for tool in tools if MUTATION_TAG not in tool.tags}
    return server, every, reads


class TestToolsList:
    async def test_view_only_token_lists_only_read_tools(self, catalog):
        server, every, reads = catalog
        assert reads != every  # the catalog has write tools to hide

        assert await _listed_names(server, READ_SCOPES) == reads

    async def test_modify_token_lists_every_tool(self, catalog):
        server, every, _ = catalog

        assert await _listed_names(server, ALL_SCOPES) == every

    async def test_missing_token_lists_only_read_tools(self, catalog):
        server, _, reads = catalog

        assert await _listed_names(server, None) == reads


class TestToolsCall:
    @pytest.fixture
    def server(self):
        calls = []
        server = FastMCP("scope-call-test", middleware=[write_scope_middleware()])

        @server.tool(tags={"entity", "write", MUTATION_TAG})
        def create_thing() -> str:
            calls.append("create_thing")
            return "created"

        @server.tool(tags={"entity", "read", "readonly"})
        def get_thing() -> str:
            calls.append("get_thing")
            return "thing"

        return server, calls

    async def test_view_only_token_cannot_call_write_tool(self, server):
        server, calls = server
        with signed_in(READ_SCOPES):
            async with Client(server) as client:
                result = await client.call_tool(
                    "create_thing", {}, raise_on_error=False
                )

        assert result.is_error
        assert calls == []

    async def test_view_only_token_can_call_read_tool(self, server):
        server, calls = server
        with signed_in(READ_SCOPES):
            async with Client(server) as client:
                result = await client.call_tool("get_thing", {})

        assert not result.is_error
        assert calls == ["get_thing"]

    async def test_modify_token_can_call_write_tool(self, server):
        server, calls = server
        with signed_in(ALL_SCOPES):
            async with Client(server) as client:
                result = await client.call_tool("create_thing", {})

        assert not result.is_error
        assert calls == ["create_thing"]


def _middleware_in_child(env_overrides, drop):
    """Import ``synapse_mcp.app`` in a fresh interpreter; return middleware names.

    ``app.py`` picks OAuth or PAT mode at import time, so each mode needs its
    own process.
    """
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


def test_oauth_mode_installs_write_scope_middleware():
    names = _middleware_in_child(
        {"SYNAPSE_OAUTH_CLIENT_ID": "client", "SYNAPSE_OAUTH_CLIENT_SECRET": "secret"},
        drop=("SYNAPSE_PAT",),
    )

    assert "AuthMiddleware" in names


def test_pat_mode_does_not_install_write_scope_middleware():
    # PAT-over-HTTP requests carry no OAuth token, so the scope check would
    # hide every write tool. PAT mode must not install it.
    names = _middleware_in_child(
        {"SYNAPSE_PAT": "dummy-for-tests"},
        drop=("SYNAPSE_OAUTH_CLIENT_ID", "SYNAPSE_OAUTH_CLIENT_SECRET"),
    )

    assert "AuthMiddleware" not in names
