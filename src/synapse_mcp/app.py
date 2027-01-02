"""Core MCP application setup."""

from base64 import b64decode, b64encode, urlsafe_b64decode
import binascii
from datetime import datetime, timezone
from importlib.resources import files
import json
import logging
import math
import os
from urllib.parse import parse_qsl, unquote, urlparse

from mcp.types import Icon
from starlette.middleware import Middleware as ASGIMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from .chatgpt import CHATGPT_PATH, SynapseFastMCP
from .oauth import create_oauth_proxy
from .auth_middleware import OAuthTokenMiddleware, PATAuthMiddleware

logger = logging.getLogger("synapse_mcp.app")


# ---------------------------------------------------------------------------
# ASGI middleware – work around MCP-library and FastMCP OAuth limitations:
#
# 1. POST /register:  The MCP library requires grant_types to contain *both*
#    "authorization_code" and "refresh_token".  Many MCP clients (Claude Code,
#    claude.ai) only send "authorization_code".  The middleware adds
#    "refresh_token" so registration succeeds.
#
# 2. GET /.well-known/oauth-authorization-server:  The MCP library hardcodes
#    token_endpoint_auth_methods_supported: ["client_secret_post"].  Public
#    clients (browsers, Claude.ai) need "none" to be listed.  The middleware
#    patches the JSON response to include both methods.
#
# 3. GET /authorize:  Clients such as claude.ai request scopes Synapse doesn't
#    support (e.g. offline_access).  The middleware strips them.
#
# 4. POST /token:  FastMCP and the MCP library reject a token request's client
#    authentication without logging why.  The middleware logs each rejection
#    (status >= 400) with its reason and no credentials (DPE-1927).
# ---------------------------------------------------------------------------
class _OAuthFixupMiddleware:
    """Raw ASGI middleware that patches MCP library OAuth behaviour."""

    def __init__(self, app):
        self.app = app

    SUPPORTED_SCOPES = {"openid", "view", "modify"}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # --- Fix 1: normalise grant_types + scopes on POST /register ------
        if scope["method"] == "POST" and scope["path"] == "/register":
            await self._handle_register(scope, receive, send)
            return

        # --- Fix 2: patch token_endpoint_auth_methods on GET metadata -----
        # Match both the root and path-scoped (RFC 8414) metadata URLs.
        # Some clients (e.g. Codex CLI) probe the path-scoped variant
        # ``/.well-known/oauth-authorization-server/mcp`` derived from
        # the MCP endpoint path.
        if scope["method"] == "GET" and scope["path"] in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            f"/.well-known/oauth-authorization-server{CHATGPT_PATH}",
        ):
            # Rewrite the path-scoped URL to the root so the downstream
            # FastMCP OAuth handler serves the metadata for every path.
            scope["path"] = "/.well-known/oauth-authorization-server"
            await self._handle_metadata(scope, receive, send)
            return

        # --- Fix 3: strip unsupported scopes from GET /authorize ----------
        # Claude.ai sends scope=openid+view+offline_access in the
        # authorization URL.  The server rejects scopes the client wasn't
        # registered with, so we strip them from the query string.
        if scope["method"] == "GET" and scope["path"] == "/authorize":
            self._strip_query_scopes(scope)

        # --- Fix 4: log why POST /token was rejected ----------------------
        # FastMCP and the MCP SDK reject a token request's client
        # authentication (e.g. "Missing client_id") without logging it.
        if scope["method"] == "POST" and scope["path"] == "/token":
            await self._handle_token(scope, receive, send)
            return

        await self.app(scope, receive, send)

    def _strip_query_scopes(self, scope):
        """Remove unsupported scopes from the ``scope`` query parameter."""
        from urllib.parse import parse_qsl, urlencode

        qs = scope.get("query_string", b"").decode("latin-1")
        params = parse_qsl(qs, keep_blank_values=True)
        new_params = []
        changed = False
        for key, value in params:
            if key == "scope":
                parts = value.split()
                filtered = [s for s in parts if s in self.SUPPORTED_SCOPES]
                removed = set(parts) - set(filtered)
                if removed:
                    logger.info(
                        "Stripped unsupported scopes from /authorize: %s",
                        removed,
                    )
                    value = " ".join(filtered)
                    changed = True
            new_params.append((key, value))
        if changed:
            scope["query_string"] = urlencode(new_params).encode("latin-1")

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _safe_registration_summary(data: dict) -> dict:
        """Return a log-safe copy of a registration request/response body.

        Strips ``client_secret`` and truncates ``redirect_uris`` values to
        avoid leaking credentials or flooding logs with long URIs.
        """
        safe = {}
        for key, value in data.items():
            if "secret" in key.lower():
                safe[key] = "<redacted>"
            elif key == "redirect_uris" and isinstance(value, list):
                safe[key] = [
                    (u[:80] + "…") if isinstance(u, str) and len(u) > 80 else u
                    for u in value
                ]
            else:
                safe[key] = value
        return safe

    @staticmethod
    async def _read_body(receive) -> bytes:
        """Read the whole HTTP request body, stopping early on a disconnect."""
        body_parts: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            body_parts.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        return b"".join(body_parts)

    async def _handle_register(self, scope, receive, send):
        """Ensure ``grant_types`` includes ``refresh_token``."""
        raw = await self._read_body(receive)
        parsed_ok = False
        try:
            data = json.loads(raw)
            parsed_ok = True
            logger.info(
                "OAuth /register request: %s",
                self._safe_registration_summary(data),
            )
            modified = False

            # Normalise grant_types
            grants = data.get("grant_types", [])
            if "authorization_code" in grants and "refresh_token" not in grants:
                data["grant_types"] = grants + ["refresh_token"]
                modified = True
                logger.info("Normalised grant_types to include refresh_token")

            # Strip unsupported scopes – the MCP library rejects any
            # scope not in scopes_supported.  Claude.ai sends
            # "offline_access" which Synapse doesn't support.
            raw_scope = data.get("scope")
            if isinstance(raw_scope, str):
                requested = raw_scope.split()
                filtered = [s for s in requested if s in self.SUPPORTED_SCOPES]
                removed = set(requested) - set(filtered)
                if removed:
                    data["scope"] = " ".join(filtered) if filtered else None
                    if data["scope"] is None:
                        del data["scope"]
                    modified = True
                    logger.info(
                        "Stripped unsupported scopes from /register: %s",
                        removed,
                    )

            if modified:
                raw = json.dumps(data).encode()
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning("Failed to parse /register body: %s", exc)

        body_sent = False

        async def patched_receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.disconnect"}

        # Capture the response status and body so we can log errors.
        response_status = None
        response_body_parts: list[bytes] = []

        async def logging_send(message):
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message.get("status")
            elif message["type"] == "http.response.body":
                response_body_parts.append(message.get("body", b""))
            await send(message)

        await self.app(scope, patched_receive, logging_send)

        # Log the outcome
        resp_raw = b"".join(response_body_parts)
        if response_status and response_status >= 400:
            try:
                resp_data = json.loads(resp_raw)
                logger.info(
                    "OAuth /register FAILED (HTTP %s): %s",
                    response_status,
                    resp_data,
                )
            except (json.JSONDecodeError, TypeError):
                logger.info(
                    "OAuth /register FAILED (HTTP %s): %s",
                    response_status,
                    resp_raw[:500],
                )
        else:
            try:
                resp_data = json.loads(resp_raw)
                logger.info(
                    "OAuth /register OK (HTTP %s): client_id=%s",
                    response_status,
                    resp_data.get("client_id", "?"),
                )
            except (json.JSONDecodeError, TypeError):
                logger.info("OAuth /register response: HTTP %s",
                            response_status)

    # Form fields whose values are credentials. They are never logged, and
    # any of their values that shows up in the log line is redacted.
    _TOKEN_SECRET_FIELDS = (
        "client_secret", "code", "code_verifier", "refresh_token", "client_assertion",
    )
    # Shorter values aren't redacted, so a one-letter code can't blank out the line.
    _MIN_REDACT_LENGTH = 8
    _MAX_LOGGED_VALUE = 200
    # How much of the request and of an error response is kept for the log line.
    _MAX_KEPT_BODY = 64 * 1024

    async def _handle_token(self, scope, receive, send):
        """Log why ``POST /token`` was rejected, passing everything through unchanged.

        Every ASGI message goes to the app and the client as it arrives; the
        middleware only keeps a bounded copy of the request body and, for a
        response with status >= 400, of the response body. A successful
        response carries tokens, so its body is never kept.
        """
        request_copy = bytearray()
        error_copy = bytearray()
        status = None
        request_size = 0

        def keep(copy: bytearray, chunk: bytes) -> None:
            copy.extend(chunk[:max(0, self._MAX_KEPT_BODY - len(copy))])

        async def copying_receive():
            nonlocal request_size
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                request_size += len(chunk)
                keep(request_copy, chunk)
            return message

        async def capture_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message.get("status")
            elif (message["type"] == "http.response.body"
                  and status is not None and status >= 400):
                keep(error_copy, message.get("body", b""))
            await send(message)

        await self.app(scope, copying_receive, capture_send)

        if status is None or status < 400:
            return
        try:
            logger.warning(self._token_rejection_summary(
                status, bytes(request_copy), scope.get("headers", []), bytes(error_copy),
                request_truncated=request_size > len(request_copy)))
        except Exception:  # logging must never affect the response
            logger.warning("OAuth /token rejected (HTTP %s); request could not be summarised", status)

    @classmethod
    def _token_rejection_summary(cls, status, raw, headers, response_body,
                                 request_truncated=False) -> str:
        """Build the one-line, credential-free log message for a rejected /token.

        When only part of the request was kept, some submitted secrets may be
        unknown, so the free-text ``error_description`` is left out.
        """
        pairs = parse_qsl(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        form = dict(pairs)
        # Every value of a secret field, not only the last one the form keeps.
        secrets = [value for name, value in pairs if name in cls._TOKEN_SECRET_FIELDS]
        # Each segment of a JWT assertion too, so a claim that repeats one is caught.
        for assertion in (value for name, value in pairs if name == "client_assertion"):
            secrets.extend(assertion.split("."))

        client_id = form.get("client_id")
        authorization = next(
            (value.decode("latin-1") for name, value in headers if name.lower() == b"authorization"),
            "",
        )
        if authorization[:6].lower() == "basic ":
            try:
                user, _, password = b64decode(authorization[6:], validate=True).decode().partition(":")
            except (binascii.Error, UnicodeDecodeError):
                pass
            else:
                secrets.extend((password, unquote(password)))
                if not client_id and user:
                    client_id = f"{unquote(user)} (from Basic)"

        def clip(value) -> str:
            return cls._clip(value, secrets)

        try:
            data = json.loads(response_body)
            if not isinstance(data, dict):
                raise ValueError
            reason = f"error={clip(data.get('error'))}"
            if request_truncated:
                reason += " request=truncated"
            else:
                reason += f' error_description="{clip(data.get("error_description"))}"'
        except ValueError:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
            reason = "body=unparseable"

        parts = [
            f"OAuth /token rejected (HTTP {status}): {reason}",
            f"client_id={clip(client_id) if client_id else '(none)'}",
            f"grant_type={clip(form.get('grant_type'))}",
            f"client_assertion_type={clip(form.get('client_assertion_type'))}",
            f"client_assertion={'yes' if form.get('client_assertion') else 'no'}",
            f"authorization_header={'yes' if authorization else 'no'}",
        ]
        if form.get("client_assertion"):
            try:
                parts.append(cls._assertion_summary(form["client_assertion"], clip))
            except Exception:  # an odd assertion must not cost the rejection reason
                parts.append("assertion=unreadable")
        return " ".join(parts)

    @staticmethod
    def _assertion_summary(assertion: str, clip) -> str:
        """Readable header fields and claims of a JWT, without checking its signature.

        Only the fields that explain a rejection are kept, each rendered with
        ``clip``; the token itself and its signature are never part of the output.
        """
        try:
            header_segment, payload_segment = assertion.split(".")[:2]
            header, claims = (
                json.loads(urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
                for segment in (header_segment, payload_segment)
            )
            if not isinstance(header, dict) or not isinstance(claims, dict):
                raise ValueError
        except (ValueError, binascii.Error):
            return "assertion=unreadable"

        fields = [f"{key}={clip(header.get(key))}" for key in ("alg", "kid")]
        fields += [f"{key}={clip(claims.get(key))}" for key in ("iss", "sub", "aud")]
        exp, iat = claims.get("exp"), claims.get("iat")
        if (isinstance(exp, (int, float)) and isinstance(iat, (int, float))
                and math.isfinite(exp - iat)):
            fields.append(f"lifetime={int(exp - iat)}s")
        return "assertion: " + " ".join(fields)

    @classmethod
    def _clip(cls, value, secrets=()) -> str:
        """A log-safe rendering of a client-supplied value: one line, bounded length.

        Any of ``secrets`` in the value is redacted before the value is cut, so
        a secret that runs past the cut can't leave a prefix in the log.
        """
        text = "-" if value is None else str(value)
        for secret in secrets:
            if secret and len(secret) >= cls._MIN_REDACT_LENGTH:
                text = text.replace(secret, "<redacted>")
        text = text.replace("\r", "\\r").replace("\n", "\\n")
        return text[:cls._MAX_LOGGED_VALUE]

    async def _handle_metadata(self, scope, receive, send):
        """Patch authorization-server metadata for client compatibility."""
        response_parts: list[bytes] = []
        response_start = None

        async def capture_send(message):
            nonlocal response_start
            if message["type"] == "http.response.start":
                response_start = message
            elif message["type"] == "http.response.body":
                response_parts.append(message.get("body", b""))
                if not message.get("more_body", False):
                    # All body received – patch and forward
                    body = b"".join(response_parts)
                    try:
                        data = json.loads(body)
                        patched = False
                        methods = data.get(
                            "token_endpoint_auth_methods_supported", []
                        )
                        if "none" not in methods:
                            data["token_endpoint_auth_methods_supported"] = (
                                methods + ["none"]
                            )
                            patched = True
                            logger.debug(
                                "Patched token_endpoint_auth_methods_supported"
                            )

                        # Workaround for openai/codex#15643: Codex CLI
                        # reads scopes_supported from the authorization
                        # server metadata instead of the protected resource
                        # metadata as the MCP spec requires. Inject
                        # scopes_supported here so Codex registers OAuth
                        # apps with the correct scopes.
                        if "scopes_supported" not in data:
                            data["scopes_supported"] = sorted(
                                self.SUPPORTED_SCOPES
                            )
                            patched = True
                            logger.debug(
                                "Injected scopes_supported into "
                                "authorization server metadata"
                            )

                        if patched:
                            body = json.dumps(data).encode()
                    except (json.JSONDecodeError, TypeError):
                        pass

                    # Fix Content-Length and send
                    headers = [
                        (k, v) for k, v in response_start.get("headers", [])
                        if k.lower() != b"content-length"
                    ]
                    headers.append(
                        (b"content-length", str(len(body)).encode())
                    )
                    response_start["headers"] = headers
                    await send(response_start)
                    await send({
                        "type": "http.response.body",
                        "body": body,
                        "more_body": False,
                    })
            else:
                await send(message)

        await self.app(scope, receive, capture_send)


# Expose as a ``starlette.middleware.Middleware`` instance so it can be
# passed directly to ``mcp.run(middleware=[...])`` in ``__main__``.
grant_types_middleware = ASGIMiddleware(_OAuthFixupMiddleware)


# Determine authentication mode and configure server accordingly
auth = create_oauth_proxy()
has_pat = bool(os.environ.get("SYNAPSE_PAT"))
has_oauth = bool(
    os.environ.get("SYNAPSE_OAUTH_CLIENT_ID")
    and os.environ.get("SYNAPSE_OAUTH_CLIENT_SECRET")
)

# Server instructions
_INSTRUCTIONS = (
    "Synapse is a collaborative data platform for researchers where data is organized in public or private projects. "
    "Synapse MCP Server helps users discover and understand Synapse data that they can see, providing tools for: "
    "searches, wiki retrieval, metadata retrieval, and project traversal (through projects/folders). "
    "Review entity metadata for attribution and licensing. "
    "Each connection must authenticate with a Synapse."
)

# Shown on the sign-in page and sent to MCP clients. Embedded as a data URI so
# the page needs no extra request or image host.
_LOGO_SVG = (files("synapse_mcp") / "assets" / "synapse-logo.svg").read_bytes()
_BRANDING = {
    "website_url": "https://www.synapse.org",
    "icons": [
        Icon(
            src=f"data:image/svg+xml;base64,{b64encode(_LOGO_SVG).decode()}",
            mimeType="image/svg+xml",
        )
    ],
}

if auth and has_oauth:
    # Production mode: OAuth authentication
    mcp = SynapseFastMCP("Synapse MCP Server", instructions=_INSTRUCTIONS, auth=auth, **_BRANDING)
    mcp.add_middleware(OAuthTokenMiddleware())

    logger.info("Server configured for OAuth authentication (production mode)")
    print("🔐 OAuth authentication configured (production mode)")

    if has_pat:
        logger.warning(
            "Both SYNAPSE_PAT and OAuth credentials detected. "
            "Using OAuth (production mode). "
            "Remove SYNAPSE_OAUTH_CLIENT_ID/SECRET to use PAT mode."
        )
        print("⚠️  Warning: SYNAPSE_PAT ignored in OAuth mode")

elif has_pat:
    # Development mode: PAT authentication
    mcp = SynapseFastMCP("Synapse MCP Server", instructions=_INSTRUCTIONS, auth=None, **_BRANDING)
    mcp.add_middleware(PATAuthMiddleware())

    logger.info("Server configured for PAT authentication (development mode)")
    print("🔧 PAT authentication configured (development mode)")

else:
    # No authentication configured
    raise ValueError(
        "No authentication configured. Set one of:\n"
        "  Production (OAuth): SYNAPSE_OAUTH_CLIENT_ID + SYNAPSE_OAUTH_CLIENT_SECRET\n"
        "  Development (PAT):  SYNAPSE_PAT"
    )


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    """Standard HTTP health check endpoint for Kubernetes and monitoring systems."""
    return JSONResponse(
        {
            "status": "healthy",
            "service": "synapse-mcp",
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "version": "0.2.0",
            "is_oauth_configured": bool(
                os.environ.get("SYNAPSE_OAUTH_CLIENT_ID")
                and os.environ.get("SYNAPSE_OAUTH_CLIENT_SECRET")
            ),
        }
    )


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
async def oauth_protected_resource_root(request: Request) -> JSONResponse:
    """Serve RFC 9728 protected resource metadata at the root path.

    FastMCP serves this at ``/.well-known/oauth-protected-resource/mcp``
    (path-suffixed per the spec), but the ``WWW-Authenticate`` header in 401
    responses advertises the root path without the ``/mcp`` suffix.  This
    route ensures both URLs resolve so that all MCP clients — including
    Claude Code and claude.ai — can complete OAuth discovery.
    """
    raw_server_url = os.environ.get("MCP_SERVER_URL", "http://127.0.0.1:9000")
    parsed = urlparse(raw_server_url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    resource_url = raw_server_url.rstrip("/")

    return JSONResponse(
        {
            "resource": resource_url,
            "authorization_servers": [f"{base_url}/"],
            "scopes_supported": sorted(_OAuthFixupMiddleware.SUPPORTED_SCOPES),
            "bearer_methods_supported": ["header"],
        }
    )


@mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
async def serve_openai_apps_challenge(request: Request) -> PlainTextResponse:
    """Expose the OpenAI Apps verification challenge."""
    return PlainTextResponse(
        "kyVzLqWw2pZii6ZqrqAt3uG9NKKK-DF8fEiGMl1lLUI",
        media_type="text/plain",
    )


__all__ = [
    "auth",
    "mcp",
    "health_check",
    "oauth_protected_resource_root",
    "serve_openai_apps_challenge",
]
