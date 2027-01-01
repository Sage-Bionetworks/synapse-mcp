"""Tests for _OAuthFixupMiddleware in app.py."""

import json
import logging

import pytest

from synapse_mcp.app import _OAuthFixupMiddleware


pytestmark = pytest.mark.anyio("asyncio")

# Expected sorted scopes_supported list
SCOPES_SUPPORTED = ["modify", "openid", "view"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _make_asgi_app(response_body: dict, status: int = 200):
    """Create a minimal ASGI app that returns a JSON response."""
    body = json.dumps(response_body).encode()

    async def app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": body,
                "more_body": False,
            }
        )

    return app


async def _invoke_metadata(middleware, path="/.well-known/oauth-authorization-server"):
    """Send a GET request to the metadata endpoint through the middleware."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": b"",
        "headers": [],
    }

    received_status = None
    received_body = b""

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        nonlocal received_status, received_body
        if message["type"] == "http.response.start":
            received_status = message.get("status")
        elif message["type"] == "http.response.body":
            received_body += message.get("body", b"")

    await middleware(scope, receive, send)
    return received_status, json.loads(received_body)


class TestHandleMetadata:
    """Tests for _handle_metadata patching of authorization server metadata."""

    async def test_injects_scopes_supported_when_missing(self):
        """scopes_supported should be injected when not present in upstream."""
        upstream = {
            "issuer": "https://auth.example.com",
            "authorization_endpoint": "https://auth.example.com/authorize",
            "token_endpoint": "https://auth.example.com/token",
            "token_endpoint_auth_methods_supported": ["none"],
        }
        middleware = _OAuthFixupMiddleware(_make_asgi_app(upstream))

        _, data = await _invoke_metadata(middleware)

        assert data["scopes_supported"] == SCOPES_SUPPORTED

    async def test_preserves_existing_scopes_supported(self):
        """If upstream already has scopes_supported, don't overwrite it."""
        upstream = {
            "issuer": "https://auth.example.com",
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["custom_scope"],
        }
        middleware = _OAuthFixupMiddleware(_make_asgi_app(upstream))

        _, data = await _invoke_metadata(middleware)

        assert data["scopes_supported"] == ["custom_scope"]

    async def test_adds_none_to_token_auth_methods(self):
        """Existing behavior: 'none' is added to token_endpoint_auth_methods_supported."""
        upstream = {
            "issuer": "https://auth.example.com",
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
        }
        middleware = _OAuthFixupMiddleware(_make_asgi_app(upstream))

        _, data = await _invoke_metadata(middleware)

        assert "none" in data["token_endpoint_auth_methods_supported"]
        assert "client_secret_basic" in data["token_endpoint_auth_methods_supported"]

    async def test_both_patches_applied_together(self):
        """Both scopes_supported and token auth methods are patched in one pass."""
        upstream = {
            "issuer": "https://auth.example.com",
            "token_endpoint_auth_methods_supported": ["client_secret_post"],
        }
        middleware = _OAuthFixupMiddleware(_make_asgi_app(upstream))

        _, data = await _invoke_metadata(middleware)

        assert data["scopes_supported"] == SCOPES_SUPPORTED
        assert "none" in data["token_endpoint_auth_methods_supported"]

    async def test_content_length_updated(self):
        """Content-Length header is updated after patching."""
        upstream = {
            "issuer": "https://auth.example.com",
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
        }
        middleware = _OAuthFixupMiddleware(_make_asgi_app(upstream))

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/.well-known/oauth-authorization-server",
            "query_string": b"",
            "headers": [],
        }

        headers_received = []
        body_received = b""

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            nonlocal headers_received, body_received
            if message["type"] == "http.response.start":
                headers_received = message.get("headers", [])
            elif message["type"] == "http.response.body":
                body_received += message.get("body", b"")

        await middleware(scope, receive, send)

        content_length = None
        for k, v in headers_received:
            if k == b"content-length":
                content_length = int(v)
        assert content_length == len(body_received)


class TestPathScopedMetadataAlias:
    """Tests for /.well-known/oauth-authorization-server/mcp alias."""

    async def test_mcp_path_returns_metadata(self):
        """Path-scoped URL serves the same metadata as the root."""
        upstream = {
            "issuer": "https://auth.example.com",
            "token_endpoint_auth_methods_supported": [
                "client_secret_basic",
            ],
        }
        middleware = _OAuthFixupMiddleware(_make_asgi_app(upstream))

        _, data = await _invoke_metadata(
            middleware,
            path="/.well-known/oauth-authorization-server/mcp",
        )

        assert data["issuer"] == "https://auth.example.com"
        assert data["scopes_supported"] == SCOPES_SUPPORTED
        assert "none" in data[
            "token_endpoint_auth_methods_supported"
        ]

    async def test_mcp_path_rewrites_to_root(self):
        """The /mcp path is rewritten so the downstream app sees the root."""
        captured_paths = []

        async def tracking_app(scope, receive, send):
            captured_paths.append(scope["path"])
            body = json.dumps({"issuer": "x"}).encode()
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": body,
                "more_body": False,
            })

        middleware = _OAuthFixupMiddleware(tracking_app)
        await _invoke_metadata(
            middleware,
            path="/.well-known/oauth-authorization-server/mcp",
        )

        assert captured_paths == [
            "/.well-known/oauth-authorization-server"
        ]


# ---------------------------------------------------------------------------
# Requests that must pass through the middleware unchanged
# ---------------------------------------------------------------------------

TOKEN_FORM = (
    b"grant_type=authorization_code&code=auth-code-0123456789"
    b"&code_verifier=" + b"v" * 43 + b"&client_id=client-abc"
)


async def _call(middleware, method, path, body=b"", headers=(), query_string=b"", chunks=1):
    """Send one HTTP request through ``middleware`` and collect what the client gets.

    ``chunks`` splits the request body across that many ``http.request`` messages.
    Returns ``(status, headers, body, body_messages)``.
    """
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query_string,
        "headers": list(headers),
    }
    size = max(1, -(-len(body) // chunks))
    parts = [body[i:i + size] for i in range(0, len(body), size)] or [b""]
    messages = [
        {"type": "http.request", "body": part, "more_body": i < len(parts) - 1}
        for i, part in enumerate(parts)
    ]

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    received = {"status": None, "headers": None, "body": b"", "body_messages": 0}

    async def send(message):
        if message["type"] == "http.response.start":
            received["status"] = message["status"]
            received["headers"] = message.get("headers", [])
        elif message["type"] == "http.response.body":
            received["body"] += message.get("body", b"")
            received["body_messages"] += 1

    await middleware(scope, receive, send)
    return received["status"], received["headers"], received["body"], received["body_messages"]


def _recording_app(status=200, body_parts=(b"{}",), content_type=b"application/json"):
    """An inner app that reads the whole request, records it, and replies with ``body_parts``."""
    seen = {}

    async def app(scope, receive, send):
        request_body = b""
        while True:
            message = await receive()
            request_body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        seen["body"] = request_body
        seen["query_string"] = scope.get("query_string", b"")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", content_type), (b"x-test", b"1")],
        })
        for i, part in enumerate(body_parts):
            await send({
                "type": "http.response.body",
                "body": part,
                "more_body": i < len(body_parts) - 1,
            })

    return app, seen


def _app_log_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "synapse_mcp.app"]


class TestTokenPassThrough:
    """The /token logging must not change what the client or FastMCP sees."""

    async def test_success_response_passes_through_and_logs_nothing(self, caplog):
        success = b'{"access_token":"tok-secret-0123456789","token_type":"Bearer"}'
        inner, _ = _recording_app(200, (success,))
        middleware = _OAuthFixupMiddleware(inner)

        with caplog.at_level(logging.DEBUG, logger="synapse_mcp.app"):
            status, headers, body, _ = await _call(middleware, "POST", "/token", TOKEN_FORM)

        assert status == 200
        assert (b"x-test", b"1") in headers
        assert body == success
        assert _app_log_lines(caplog) == []

    async def test_rejected_response_passes_through_unchanged(self):
        inner, _ = _recording_app(
            401, (b"not ", b"json"), content_type=b"text/plain")
        middleware = _OAuthFixupMiddleware(inner)

        status, headers, body, body_messages = await _call(
            middleware, "POST", "/token", TOKEN_FORM)

        assert status == 401
        assert (b"content-type", b"text/plain") in headers
        assert body == b"not json"
        assert body_messages == 2

    async def test_request_body_reaches_the_app_byte_for_byte(self):
        inner, seen = _recording_app(200)
        middleware = _OAuthFixupMiddleware(inner)

        await _call(middleware, "POST", "/token", TOKEN_FORM, chunks=3)

        assert seen["body"] == TOKEN_FORM


class TestExistingFixupsStillApply:
    """Guards for the /register and /authorize fixes in the same middleware."""

    async def test_register_adds_refresh_token_grant(self):
        inner, seen = _recording_app(201, (b'{"client_id":"new-client"}',))
        middleware = _OAuthFixupMiddleware(inner)
        registration = {
            "redirect_uris": ["https://client.example.com/callback"],
            "grant_types": ["authorization_code"],
        }

        await _call(middleware, "POST", "/register", json.dumps(registration).encode())

        assert json.loads(seen["body"])["grant_types"] == [
            "authorization_code", "refresh_token"]

    async def test_authorize_strips_unsupported_scopes(self):
        inner, seen = _recording_app(302, (b"",))
        middleware = _OAuthFixupMiddleware(inner)

        await _call(middleware, "GET", "/authorize",
                    query_string=b"client_id=c&scope=openid+view+offline_access")

        assert b"offline_access" not in seen["query_string"]
        assert b"scope=openid+view" in seen["query_string"]
