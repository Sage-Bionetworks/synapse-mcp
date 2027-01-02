"""A second address, ``/chatgpt``, that lists five read-only tools.

OpenAI reviews every tool a plugin lists, and its guidelines (6.2(b)) require
every operation the plugin can perform to be in that list. This address fixes
the list to five read-only tools, whatever ``/mcp`` offers.

This is one application with two addresses. ``/chatgpt`` serves the same tool
objects as ``/mcp``, in the same process, behind the same sign-in. It has its
own server object holding only the tools in ``CHATGPT_TOOLS``, so any other
tool is unknown there rather than hidden.

ChatGPT gets the same five tools at ``/mcp``. ``chatgpt_tools_middleware``
recognises a ChatGPT sign-in from its token and lists ``CHATGPT_TOOLS`` in
place of the discovery view (``search_tools``, ``call_read_tool``,
``call_write_tool``), which every other client keeps.
"""

from collections.abc import Sequence
from contextlib import asynccontextmanager
import re
from urllib.parse import urlparse

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, AuthContext
from fastmcp.server.auth.middleware import RequireAuthMiddleware
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.server.middleware.authorization import AuthMiddleware
from fastmcp.tools.base import Tool
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_protected_resource_routes,
)
from starlette.routing import Route

from .auth_middleware import OAuthTokenMiddleware, PATAuthMiddleware
from .oauth.proxy import MCP_CLIENT_CLAIM

CHATGPT_PATH = "/chatgpt"

# The complete tool list at /chatgpt. OpenAI reviews each entry, and rescans
# the published address daily, so adding a name here changes the live plugin.
CHATGPT_TOOLS = (
    "search_synapse",
    "get_entity",
    "get_entity_annotations",
    "get_entity_children",
    "get_entity_provenance",
)

# The exact scopes a sign-in for this address is granted, whatever the client
# asks for. Without "modify", the token can't change anything in Synapse, at
# this address or at /mcp.
CHATGPT_SCOPES = ["openid", "view"]

_INSTRUCTIONS = (
    "Synapse is a collaborative data platform for researchers where data is "
    "organized in public or private projects. These tools search Synapse and "
    "read the metadata, annotations, contents and provenance of what the "
    "signed-in user can see. They are read-only and never return file content. "
    "Review entity metadata for attribution and licensing."
)

_DISTINCT_FROM = "Distinct from: "


def _describe_for_chatgpt(description: str, unavailable: set[str]) -> str:
    """Drop references to tools that do not exist at this address."""

    def mentions_unavailable(text: str) -> bool:
        return any(re.search(rf"\b{name}\b", text) for name in unavailable)

    lines = []
    for line in description.split("\n"):
        if line.startswith(_DISTINCT_FROM):
            names = line.removeprefix(_DISTINCT_FROM).split(", ")
            names = [name for name in names if name not in unavailable]
            line = _DISTINCT_FROM + ", ".join(names) if names else ""
        elif mentions_unavailable(line):
            sentences = re.split(r"(?<=\.)\s+(?=[A-Z])", line)
            line = " ".join(s for s in sentences if not mentions_unavailable(s))
        lines.append(line)
    return "\n".join(lines).strip()


async def chatgpt_tools(source: FastMCP) -> list[Tool]:
    """Return the ``CHATGPT_TOOLS`` registered on ``source``, in order."""
    catalog = {tool.name: tool for tool in await source.local_provider.list_tools()}
    missing = [name for name in CHATGPT_TOOLS if name not in catalog]
    if missing:
        raise RuntimeError(f"Tools listed for {CHATGPT_PATH} do not exist: {missing}")
    unavailable = set(catalog) - set(CHATGPT_TOOLS)
    return [
        catalog[name].model_copy(
            update={
                "description": _describe_for_chatgpt(
                    catalog[name].description or "", unavailable
                )
            }
        )
        for name in CHATGPT_TOOLS
    ]


# ChatGPT's OAuth redirect URIs and CIMD client IDs are all on this host
# (https://developers.openai.com/apps-sdk/build/auth).
CHATGPT_HOST = "chatgpt.com"


def is_chatgpt_client(client_id: str, redirect_uris: list[str]) -> bool:
    """Whether an MCP client is ChatGPT, by its CIMD client ID or redirect URIs.

    A sign-in code can only be delivered to a registered redirect URI, so a
    token for a client with a ChatGPT redirect came through ChatGPT. Another
    client copying that URI only limits itself to fewer tools.
    """
    for url in (client_id, *redirect_uris):
        parsed = urlparse(url)
        if parsed.scheme == "https" and parsed.hostname == CHATGPT_HOST:
            return True
    return False


def _signed_in_through_chatgpt(token: AccessToken | None) -> bool:
    """Whether ``token`` names ChatGPT in its ``MCP_CLIENT_CLAIM`` claim."""
    claims = token.claims if token is not None else None
    client = (claims or {}).get(MCP_CLIENT_CLAIM)
    return bool(client) and is_chatgpt_client(
        client.get("client_id", ""), client.get("redirect_uris", [])
    )


def _allowed_for_chatgpt(ctx: AuthContext) -> bool:
    """Allow everything, except that ChatGPT may only use ``CHATGPT_TOOLS``."""
    if not _signed_in_through_chatgpt(ctx.token):
        return True
    return isinstance(ctx.component, Tool) and ctx.component.name in CHATGPT_TOOLS


class ChatGPTToolsMiddleware(AuthMiddleware):
    """Show a ChatGPT sign-in exactly ``CHATGPT_TOOLS``, wherever it connects.

    At ``/mcp`` the discovery transform lists ``search_tools`` and the
    ``call_*_tool`` proxies in place of most tools. OpenAI reviews named
    tools, so a ChatGPT sign-in gets ``chatgpt_tools()`` instead: the same
    five definitions ``/chatgpt`` lists. Anything else, including the proxies,
    resources and prompts, is dropped from the lists and refused when called.

    The MCP client comes from the ``MCP_CLIENT_CLAIM`` claim that
    ``SessionAwareOAuthProxy.load_access_token`` adds. A token without it
    (PAT mode, STDIO) is left alone, as is every other client.
    """

    def __init__(self) -> None:
        super().__init__(auth=_allowed_for_chatgpt)

    async def on_list_tools(self, context: MiddlewareContext, call_next) -> Sequence[Tool]:
        tools = await super().on_list_tools(context, call_next)
        if not _signed_in_through_chatgpt(get_access_token()):
            return tools
        return await chatgpt_tools(context.fastmcp_context.fastmcp)


def chatgpt_tools_middleware() -> ChatGPTToolsMiddleware:
    """The middleware that limits ChatGPT sign-ins. OAuth mode only."""
    return ChatGPTToolsMiddleware()


class SynapseFastMCP(FastMCP):
    """FastMCP server whose streamable HTTP app also answers at ``/chatgpt``."""

    def http_app(self, *args, transport="http", **kwargs):
        app = super().http_app(*args, transport=transport, **kwargs)
        if transport in ("http", "streamable-http"):
            self._add_chatgpt_address(
                app,
                stateless_http=kwargs.get("stateless_http"),
                json_response=kwargs.get("json_response"),
            )
        return app

    def _add_chatgpt_address(self, app, **http_options) -> None:
        server = FastMCP(
            "Synapse",
            instructions=_INSTRUCTIONS,
            website_url=self.website_url,
            icons=self.icons,
        )
        for middleware in self.middleware:
            if isinstance(middleware, (OAuthTokenMiddleware, PATAuthMiddleware)):
                server.add_middleware(middleware)

        # Only the endpoint and lifespan of this app are used. The main app's
        # middleware (authentication, request context, host checks) already
        # wraps every route added below.
        inner = server.http_app(path=CHATGPT_PATH, **http_options)
        route = next(r for r in inner.routes if getattr(r, "path", None) == CHATGPT_PATH)
        endpoint = route.endpoint
        routes = []

        if self.auth:
            # One sign-in for both addresses: accept this address as an OAuth
            # resource, granted only CHATGPT_SCOPES, and publish its own
            # metadata so clients can find it.
            resource_url = self.auth.accept_resource_path(CHATGPT_PATH, CHATGPT_SCOPES)
            endpoint = RequireAuthMiddleware(
                endpoint,
                self.auth.required_scopes,
                build_resource_metadata_url(resource_url),
            )
            routes += create_protected_resource_routes(
                resource_url=resource_url,
                authorization_servers=[self.auth.issuer_url],
                scopes_supported=CHATGPT_SCOPES,
            )

        routes.append(Route(CHATGPT_PATH, endpoint=endpoint, methods=route.methods))
        app.router.routes[:0] = routes

        main_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(scope_app):
            for tool in await chatgpt_tools(self):
                server.add_tool(tool)
            async with main_lifespan(scope_app) as state, inner.lifespan(inner):
                yield state

        app.router.lifespan_context = lifespan


__all__ = [
    "CHATGPT_HOST",
    "CHATGPT_PATH",
    "CHATGPT_SCOPES",
    "CHATGPT_TOOLS",
    "ChatGPTToolsMiddleware",
    "SynapseFastMCP",
    "chatgpt_tools",
    "chatgpt_tools_middleware",
    "is_chatgpt_client",
]
