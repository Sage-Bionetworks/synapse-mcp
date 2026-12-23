"""A second address, ``/chatgpt``, that lists five read-only tools.

OpenAI reviews every tool a plugin lists, and its guidelines (6.2(b)) require
every operation the plugin can perform to be in that list. This address fixes
the list to five read-only tools, whatever ``/mcp`` offers.

This is one application with two addresses. ``/chatgpt`` serves the same tool
objects as ``/mcp``, in the same process, behind the same sign-in. It has its
own server object holding only the tools in ``CHATGPT_TOOLS``, so any other
tool is unknown there rather than hidden. ``/mcp`` is unchanged.
"""

from contextlib import asynccontextmanager
import re

from fastmcp import FastMCP
from fastmcp.server.auth.middleware import RequireAuthMiddleware
from fastmcp.tools.base import Tool
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_protected_resource_routes,
)
from starlette.routing import Route

from .auth_middleware import OAuthTokenMiddleware, PATAuthMiddleware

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
    "CHATGPT_PATH",
    "CHATGPT_SCOPES",
    "CHATGPT_TOOLS",
    "SynapseFastMCP",
    "chatgpt_tools",
]
