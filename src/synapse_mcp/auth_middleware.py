"""
MCP-Compliant OAuth Token Middleware for Multi-User Servers.

This middleware implements OAuth 2.1 token validation as required by the
Model Context Protocol specification.

## MCP Specification Compliance

Per MCP spec (https://modelcontextprotocol.io/specification/2025-03-26/basic/authorization):

## Token Validation

Validates every request:
1. **Extracts** token from Authorization header: `Authorization: Bearer <token>`
2. **Validates** JWT structure and expiration
3. **Returns HTTP 401** if token is missing, invalid, or expired
4. **Stores** validated token in context for tools to use

## Error Responses

Per OAuth 2.1 / MCP spec:
- **401 Unauthorized**: Missing, invalid, or expired token
- **403 Forbidden**: Valid token but insufficient permissions (handled at tool level)

## Architecture

Each request is independently authenticated. No caching or session lookups bc client sends token with every request.
- Proper multi-user isolation
- Spec compliance
- Simple, auditable auth flow
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from typing import Any, Optional
from urllib.parse import urlparse

from fastmcp.server.auth import AuthContext, restrict_tag
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.middleware.authorization import AuthMiddleware
from fastmcp.tools.base import Tool
try:
    from fastmcp.server.dependencies import get_http_request
except ImportError:
    get_access_token = None
    get_http_request = None

from starlette.exceptions import HTTPException

from .oauth.proxy import MCP_CLIENT_CLAIM
from .services.tool_service import MUTATION_TAG, WRITE_SCOPE
from .utils import mask_identifier, mask_token

logger = logging.getLogger("synapse_mcp.auth_middleware")


def write_scope_middleware() -> AuthMiddleware:
    """Hide and block write/destructive tools unless the token has ``modify``.

    Every tool ``@service_tool`` registers with ``operation="write"`` or
    ``"destructive"`` carries the ``mutation`` tag. For a token without the
    ``modify`` scope this middleware drops those tools from ``tools/list``
    and rejects ``tools/call`` on them, so a client signed in with only
    ``openid view`` sees just the read tools.

    OAuth mode only: a request with no token is treated as unauthorized, so
    installing this in PAT-over-HTTP mode would hide every write tool. FastMCP
    skips the check on the STDIO transport.
    """
    return AuthMiddleware(auth=restrict_tag(MUTATION_TAG, scopes=[WRITE_SCOPE]))


# The complete tool list ChatGPT sees. OpenAI reviews every tool its plugin
# lists and rescans daily, so changing this set, or these tools' names,
# descriptions or schemas, changes the published plugin.
CHATGPT_TOOLS = frozenset({
    "search_synapse",
    "get_entity",
    "get_entity_annotations",
    "get_entity_children",
    "get_entity_provenance",
})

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


class ChatGPTToolsMiddleware(AuthMiddleware):
    """``AuthMiddleware`` that limits ChatGPT sign-ins to ``CHATGPT_TOOLS``."""


def chatgpt_tools_middleware() -> AuthMiddleware:
    """Show a ChatGPT sign-in only the tools in ``CHATGPT_TOOLS``.

    Other tools, resources and prompts are dropped from the lists and refused
    when called, on every address, so a ChatGPT token can't reach more than
    OpenAI reviewed. Other clients are unaffected.

    The MCP client comes from the ``MCP_CLIENT_CLAIM`` claim that
    ``SessionAwareOAuthProxy.load_access_token`` adds. A token without it
    (PAT mode, STDIO) is left alone. OAuth mode only, like
    ``write_scope_middleware``.
    """

    def check(ctx: AuthContext) -> bool:
        claims = ctx.token.claims if ctx.token is not None else None
        client = (claims or {}).get(MCP_CLIENT_CLAIM)
        if not client or not is_chatgpt_client(
            client.get("client_id", ""), client.get("redirect_uris", [])
        ):
            return True
        return isinstance(ctx.component, Tool) and ctx.component.name in CHATGPT_TOOLS

    return ChatGPTToolsMiddleware(auth=check)


class AuthenticationError(HTTPException):
    """HTTP 401 Unauthorized - Missing or invalid token."""

    def __init__(self, detail: str = "Authentication required"):
        super().__init__(status_code=401, detail=detail)


def validate_jwt_token(token: str) -> None:
    """
    Validate JWT token according to MCP spec requirements.

    Validates:
    - Token is a valid JWT structure
    - Token is not expired

    Raises:
        AuthenticationError: If token is invalid or expired (HTTP 401)
    """
    try:
        import jwt

        # Decode without signature verification (we trust Synapse's token)
        # But validate structure and expiration
        decoded = jwt.decode(token, options={"verify_signature": False})

        # Check expiration (required by OAuth 2.1)
        exp = decoded.get("exp")
        if exp is None:
            logger.warning("Token missing 'exp' claim")
            raise AuthenticationError("Invalid token: missing expiration")

        # Check if token is expired
        now = datetime.now(timezone.utc).timestamp()
        if now >= exp:
            logger.info("Token expired: exp=%s, now=%s", exp, now)
            raise AuthenticationError("Token expired")

        # Token is valid
        logger.debug("Token validated: expires_at=%s",
                     datetime.fromtimestamp(exp, timezone.utc).isoformat())

    except jwt.DecodeError as e:
        logger.warning("Invalid JWT token structure: %s", e)
        raise AuthenticationError("Invalid token format")
    except AuthenticationError:
        # Re-raise our own exceptions
        raise
    except Exception as e:
        logger.error("Token validation error: %s", e)
        raise AuthenticationError("Token validation failed")


class OAuthTokenMiddleware(Middleware):
    """
    Extracts OAuth tokens from request headers for multi-user FastMCP servers.

    Intercepts tool and resource calls, extracts the OAuth token
    from the Authorization header, and stores it in the fastmcp_context for use
    by downstream tools.

    The token is expected in the Authorization header as:
        Authorization: Bearer <synapse_jwt_token>

    Each request is independently authenticated, maintaining proper multi-user isolation.
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        """
        Intercepts a tool call to store OAuth token information in the context.

        This method is called by the FastMCP server before a tool is executed.
        It calls `_store_auth_info` to resolve and cache the token, and then
        passes control to the next middleware in the chain.

        Args:
            context: The middleware context for the current call.
            call_next: A callable that invokes the next middleware.

        Returns:
            The result of the next middleware in the chain.
        """

        await self._store_auth_info(context)
        return await call_next(context)

    async def on_call_resource(self, context: MiddlewareContext, call_next):
        """
        Intercepts a resource call to store OAuth token information in the context.

        This method is called by the FastMCP server before a resource is accessed.
        It calls `_store_auth_info` to resolve and cache the token, and then
        passes control to the next middleware in the chain.

        Args:
            context: The middleware context for the current call.
            call_next: A callable that invokes the next middleware.

        Returns:
            The result of the next middleware in the chain.
        """

        await self._store_auth_info(context)
        return await call_next(context)

    async def _store_auth_info(self, context: MiddlewareContext) -> None:
        """
        Extract and validate OAuth token from request, storing it in context.

        Raises:
            AuthenticationError (HTTP 401): If token is missing, invalid, or expired
        """
        # Inspect HTTP request to see what auth info is sent (debug mode)
        if get_http_request and logger.isEnabledFor(logging.DEBUG):
            try:
                http_request = get_http_request()
                if http_request:
                    logger.debug(
                        "HTTP Request - URL: %s, Method: %s, Has Auth: %s",
                        getattr(http_request, 'url', None),
                        getattr(http_request, 'method', None),
                        'authorization' in http_request.headers if hasattr(
                            http_request, 'headers') else False,
                    )
            except Exception as exc:
                logger.debug("Could not inspect HTTP request: %s", exc)

        fast_ctx = getattr(context, "fastmcp_context", None)
        logger.debug(
            "_store_auth_info invoked: context=%s fastmcp_context=%s",
            type(context).__name__,
            type(fast_ctx).__name__ if fast_ctx else None,
        )
        if fast_ctx is None:
            logger.debug("Skipping OAuth middleware: missing fastmcp_context")
            return

        # Resolve and validate token - raises AuthenticationError on failure
        token = await self._resolve_token(context, fast_ctx)

        # Store validated token in context for connection_auth to use
        if hasattr(fast_ctx, "set_state"):
            await fast_ctx.set_state("oauth_access_token", token, serializable=False)
            logger.debug("Stored validated OAuth token in context")
        else:
            logger.warning(
                "FastMCP context does not expose set_state; unable to store token")

    async def _resolve_token(self, context: MiddlewareContext, fast_ctx: Any) -> str:
        """
        Resolve and validate OAuth token from the request.

        Per MCP spec: "authorization MUST be included in every HTTP request"

        Validates:
        - Token is present in Authorization header
        - Token is a valid JWT structure
        - Token is not expired

        Raises:
            AuthenticationError (HTTP 401): If token is missing, invalid, or expired

        Returns:
            str: Validated token
        """

        token = None
        http_request = None

        if get_http_request:
            try:
                http_request = get_http_request()
            except Exception as exc:
                logger.debug(
                    "Could not get HTTP request: %s", exc)

        # Primary path: Get upstream Synapse token from FastMCP's
        # authenticated user.  In fastmcp >=2.14.6, OAuthProxy resolves
        # its proxy JWT to the upstream Synapse token via
        # SynapseJWTVerifier.  The result is stored in
        # request.scope["user"].access_token by BearerAuthBackend.
        if http_request:
            try:
                user = http_request.scope.get("user")
                if user and hasattr(user, "access_token"):
                    access_token = user.access_token
                    if isinstance(access_token, str):
                        token = access_token
                    else:
                        token = getattr(
                            access_token, "raw_token", None
                        )
                        if not token:
                            token = getattr(
                                access_token, "token", None
                            )
                    if token:
                        logger.debug(
                            "Extracted upstream token from "
                            "authenticated user: %s",
                            mask_token(token))
            except Exception as exc:
                logger.debug(
                    "Could not extract upstream token "
                    "from user: %s", exc)

        # Fallback: Extract from Authorization header
        # (pre-2.14.6 or non-proxy modes)
        if not token and http_request:
            try:
                if hasattr(http_request, 'headers'):
                    auth_header = http_request.headers.get(
                        "authorization")
                    if (auth_header
                            and auth_header.startswith("Bearer ")):
                        token = auth_header[len("Bearer "):]
                        logger.info(
                            "Extracted token from Authorization "
                            "header: %s",
                            mask_token(token))
            except Exception as exc:
                logger.warning(
                    "Could not extract token from HTTP "
                    "request: %s", exc)

        # Fallback: Check auth_context (in case FastMCP populates it differently)
        if not token:
            auth_ctx = getattr(context, "auth_context", None)
            if not auth_ctx:
                auth_ctx = getattr(fast_ctx, "auth_context", None)

            if auth_ctx:
                token = getattr(auth_ctx, "token", None)
                if token:
                    logger.info("Using token from auth_context: %s",
                                mask_token(token))

        # Last resort: Check for bearer token in context message headers
        if not token:
            token = self._extract_token_from_headers(context)
            if token:
                logger.info(
                    "Extracted token from context headers: %s", mask_token(token))

        if not token:
            logger.warning("No Authorization header in request - HTTP 401")
            raise AuthenticationError("Missing Authorization header")

        # Validate token per OAuth 2.1 / MCP spec
        validate_jwt_token(token)

        # Return validated token
        return token

    def _extract_token_from_headers(self, context: MiddlewareContext) -> Optional[str]:
        """Extract token from context message headers."""
        message = getattr(context, "message", None)
        headers = getattr(message, "headers", {}) if message else {}
        auth_header = headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header[len("Bearer "):]
            logger.debug("Using Authorization header bearer token")
            return token
        return None


class PATAuthMiddleware(Middleware):
    """
    Middleware for PAT (Personal Access Token) authentication in development mode.

    This middleware extracts a SYNAPSE_PAT from environment variables at initialization
    and injects it into the request context for each tool/resource call.

    Unlike OAuth, PAT authentication:
    - Does not require Authorization headers
    - Uses a single token from environment for all connections
    - Provides full_access permissions
    - Is intended for development/testing only

    The PAT is checked once at middleware initialization (not on every request),
    providing better performance than runtime environment variable lookups.
    """

    def __init__(self):
        """Initialize PAT middleware with token from environment."""
        self.synapse_pat = os.environ.get("SYNAPSE_PAT")
        if not self.synapse_pat:
            raise ValueError(
                "PATAuthMiddleware requires SYNAPSE_PAT environment variable. "
                "Set SYNAPSE_PAT for development mode."
            )
        logger.info("PAT authentication enabled (development mode)")
        logger.debug("PAT token loaded from environment: %s",
                     mask_token(self.synapse_pat))

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        """
        Intercepts a tool call to inject PAT token into the context.

        Args:
            context: The middleware context for the current call.
            call_next: A callable that invokes the next middleware.

        Returns:
            The result of the next middleware in the chain.
        """
        await self._inject_pat(context)
        return await call_next(context)

    async def on_call_resource(self, context: MiddlewareContext, call_next):
        """
        Intercepts a resource call to inject PAT token into the context.

        Args:
            context: The middleware context for the current call.
            call_next: A callable that invokes the next middleware.

        Returns:
            The result of the next middleware in the chain.
        """
        await self._inject_pat(context)
        return await call_next(context)

    async def _inject_pat(self, context: MiddlewareContext) -> None:
        """
        Inject PAT token into the request context.

        Stores the PAT in the fastmcp_context state so connection_auth
        can retrieve it without needing to read from environment variables.
        """
        fast_ctx = getattr(context, "fastmcp_context", None)

        logger.debug(
            "_inject_pat invoked: context=%s fastmcp_context=%s",
            type(context).__name__,
            type(fast_ctx).__name__ if fast_ctx else None,
        )

        if fast_ctx is None:
            logger.warning("Missing fastmcp_context; unable to inject PAT")
            return

        if hasattr(fast_ctx, "set_state"):
            await fast_ctx.set_state("synapse_pat_token", self.synapse_pat, serializable=False)
            logger.debug("Injected PAT token into context")
        else:
            logger.warning(
                "FastMCP context does not expose set_state; unable to inject PAT")


__all__ = [
    "CHATGPT_TOOLS",
    "OAuthTokenMiddleware",
    "PATAuthMiddleware",
    "chatgpt_tools_middleware",
    "is_chatgpt_client",
    "write_scope_middleware",
]
