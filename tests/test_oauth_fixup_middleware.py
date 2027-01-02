"""Tests for _OAuthFixupMiddleware in app.py."""

import base64
import json
import logging
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from key_value.aio.stores.memory import MemoryStore
from starlette.applications import Starlette

from synapse_mcp.app import _OAuthFixupMiddleware
from synapse_mcp.oauth.proxy import SessionAwareOAuthProxy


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


async def _call(middleware, method, path, body=b"", headers=(), query_string=b""):
    """Send one HTTP request through ``middleware`` and collect what the client gets.

    ``body`` is bytes, or a list of byte chunks sent as separate ``http.request`` messages.
    Returns ``(status, headers, body, body_messages)``.
    """
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query_string,
        "headers": list(headers),
    }
    parts = [body] if isinstance(body, bytes) else list(body)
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
            "headers": [(b"content-type", content_type), (b"x-test", b"1"),
                        (b"www-authenticate", b'Bearer error="invalid_token"'),
                        (b"cache-control", b"no-store")],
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


def _rejection_records(caplog):
    return [r for r in caplog.records
            if r.name == "synapse_mcp.app" and "/token rejected" in r.getMessage()]


class TestTokenPassThrough:
    """The /token logging must not change what the client or FastMCP sees."""

    async def test_success_response_passes_through_and_logs_nothing(self, caplog):
        success = b'{"access_token":"tok-secret-0123456789","token_type":"Bearer"}'
        inner, _ = _recording_app(200, (success,))
        middleware = _OAuthFixupMiddleware(inner)

        with caplog.at_level(logging.DEBUG, logger="synapse_mcp.app"):
            status, headers, body, _ = await _call(middleware, "POST", "/token", TOKEN_FORM)

        assert status == 200
        assert headers == [(b"content-type", b"application/json"), (b"x-test", b"1"),
                           (b"www-authenticate", b'Bearer error="invalid_token"'),
                           (b"cache-control", b"no-store")]
        assert body == success
        assert _app_log_lines(caplog) == []

    async def test_rejected_response_passes_through_unchanged(self):
        inner, _ = _recording_app(
            401, (b"not ", b"json"), content_type=b"text/plain")
        middleware = _OAuthFixupMiddleware(inner)

        status, headers, body, body_messages = await _call(
            middleware, "POST", "/token", TOKEN_FORM)

        assert status == 401
        assert headers == [(b"content-type", b"text/plain"), (b"x-test", b"1"),
                           (b"www-authenticate", b'Bearer error="invalid_token"'),
                           (b"cache-control", b"no-store")]
        assert body == b"not json"
        assert body_messages == 2

    async def test_request_body_reaches_the_app_byte_for_byte(self):
        inner, seen = _recording_app(200)
        middleware = _OAuthFixupMiddleware(inner)

        await _call(middleware, "POST", "/token", [TOKEN_FORM[:20], TOKEN_FORM[20:40], TOKEN_FORM[40:]])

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


# ---------------------------------------------------------------------------
# DPE-1927: /token rejections are logged with their reason
# ---------------------------------------------------------------------------

JWT_BEARER = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
CIMD_CLIENT_ID = "https://chatgpt.example.com/oauth/abc/client.json"


def _b64url(data: dict) -> str:
    raw = json.dumps(data).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _fake_assertion():
    """An unsigned JWT-shaped client assertion; its signature segment is a marker."""
    header = {"alg": "RS256", "kid": "k1", "typ": "JWT"}
    claims = {"iss": CIMD_CLIENT_ID, "sub": CIMD_CLIENT_ID, "aud": "https://mcp.example.org/",
              "iat": 1_800_000_000, "exp": 1_800_000_300, "jti": "jti-1"}
    return f"{_b64url(header)}.{_b64url(claims)}.SIGNATURE-MARKER-xyz"


async def test_private_key_jwt_without_client_id_logs_the_reason(monkeypatch, caplog):
    """Reproduces the app-review failure: FastMCP returns 401 "Missing client_id" for a
    private_key_jwt request with no form client_id, and used to log nothing."""
    monkeypatch.setattr(
        "synapse_mcp.oauth.proxy.create_legacy_client_registry",
        lambda *_, **__: SimpleNamespace(load_one=lambda _client_id: None),
    )
    proxy = SessionAwareOAuthProxy(
        upstream_authorization_endpoint="https://auth",
        upstream_token_endpoint="https://token",
        upstream_client_id="client",
        upstream_client_secret="secret",
        redirect_path="/oauth/callback",
        token_verifier=SimpleNamespace(required_scopes=[]),
        base_url="http://localhost",
        client_storage=MemoryStore(),
    )
    app = _OAuthFixupMiddleware(Starlette(routes=proxy.get_routes()))
    form = {
        "grant_type": "authorization_code",
        "code": "auth-code-0123456789",
        "redirect_uri": "https://chatgpt.example.com/connector/oauth/abc",
        "code_verifier": "v" * 43,
        "client_assertion_type": JWT_BEARER,
        "client_assertion": _fake_assertion(),
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        with caplog.at_level(logging.INFO, logger="synapse_mcp.app"):
            response = await client.post("/token", data=form)

    assert response.status_code == 401
    assert response.json()["error_description"] == "Missing client_id"
    rejected = _rejection_records(caplog)
    assert len(rejected) == 1
    assert rejected[0].levelno == logging.WARNING
    message = rejected[0].getMessage()
    assert 'error_description="Missing client_id"' in message
    assert "client_id=(none)" in message
    assert "client_assertion=yes" in message


INVALID_CLIENT_BODY = (json.dumps({
    "error": "invalid_client",
    "error_description": "Invalid client assertion: Invalid JWT assertion",
}).encode(),)


async def _rejected(caplog, form: bytes, headers=(), body_parts=INVALID_CLIENT_BODY):
    """Send ``form`` to /token through an app that rejects it; return the one log line."""
    inner, _ = _recording_app(401, body_parts)
    with caplog.at_level(logging.INFO, logger="synapse_mcp.app"):
        await _call(_OAuthFixupMiddleware(inner), "POST", "/token", form, headers)
    rejected = _rejection_records(caplog)
    assert len(rejected) == 1
    return rejected[0].getMessage()


class TestTokenRejectionLog:
    """What the /token rejection log line contains, and what it never contains."""

    async def test_logs_assertion_claims_and_no_credentials(self, caplog):
        assertion = _fake_assertion()
        code = "auth-code-0123456789"
        form = urlencode({
            "grant_type": "authorization_code",
            "client_id": CIMD_CLIENT_ID,
            "client_secret": "client-secret-value-xyz",
            "code": code,
            "code_verifier": "verifier-" + "v" * 40,
            "refresh_token": "refresh-token-value-xyz",
            "client_assertion_type": JWT_BEARER,
            "client_assertion": assertion,
        }).encode()
        # A response that echoes a submitted value must not leak it into the log.
        echoed = (json.dumps({"error": "invalid_grant",
                              "error_description": f"code {code} not found"}).encode(),)

        line = await _rejected(caplog, form, body_parts=echoed)

        assert "error=invalid_grant" in line
        assert f"client_id={CIMD_CLIENT_ID}" in line
        assert "client_assertion=yes" in line
        assert "alg=RS256 kid=k1" in line
        assert f"iss={CIMD_CLIENT_ID}" in line
        assert "aud=https://mcp.example.org/" in line
        assert "lifetime=300s" in line
        for leaked in (code, "client-secret-value-xyz", "verifier-", "refresh-token-value-xyz",
                       assertion, "SIGNATURE-MARKER", *assertion.split(".")[:2]):
            assert leaked not in line
        assert "<redacted>" in line

    async def test_basic_only_request_logs_the_username_not_the_password(self, caplog):
        credentials = base64.b64encode(b"basic-client:basic-password-xyz").decode()
        form = b"grant_type=authorization_code&code=auth-code-0123456789"

        line = await _rejected(
            caplog, form, headers=[(b"authorization", f"Basic {credentials}".encode())])

        assert "client_id=basic-client (from Basic)" in line
        assert "authorization_header=yes" in line
        assert "basic-password-xyz" not in line
        assert credentials not in line

    async def test_non_json_body_is_not_logged(self, caplog):
        line = await _rejected(
            caplog, TOKEN_FORM, body_parts=(b"<html>raw upstream page</html>",))

        assert "body=unparseable" in line
        assert "raw upstream page" not in line

    async def test_malformed_assertion_is_reported_unreadable(self, caplog):
        form = urlencode({"grant_type": "authorization_code",
                          "client_assertion_type": JWT_BEARER,
                          "client_assertion": "not-a-jwt-at-all"}).encode()

        line = await _rejected(caplog, form)

        assert "assertion=unreadable" in line
        assert "not-a-jwt-at-all" not in line

    async def test_echoed_secret_is_redacted_even_where_the_value_is_cut(self, caplog):
        refresh_token = "refresh-token-" + "r" * 60
        form = urlencode({"grant_type": "refresh_token",
                          "client_id": "client-abc",
                          "refresh_token": refresh_token}).encode()
        # The token starts before the 200-character cut and runs past it.
        description = "x" * 185 + f"{refresh_token} was rejected"
        echoed = (json.dumps({"error": "invalid_grant",
                              "error_description": description}).encode(),)

        line = await _rejected(caplog, form, body_parts=echoed)

        assert "refresh-token-" not in line
        assert "<redacted>" in line

    async def test_reason_survives_a_non_finite_assertion_lifetime(self, caplog):
        header = _b64url({"alg": "RS256", "kid": "k1"})
        claims = base64.urlsafe_b64encode(b'{"iss":"c","exp":1e309,"iat":1}').rstrip(b"=").decode()
        form = urlencode({"grant_type": "authorization_code",
                          "client_assertion_type": JWT_BEARER,
                          "client_assertion": f"{header}.{claims}.sig"}).encode()
        missing = (json.dumps({"error": "invalid_client",
                               "error_description": "Missing client_id"}).encode(),)

        line = await _rejected(caplog, form, body_parts=missing)

        assert 'error_description="Missing client_id"' in line
        assert "lifetime=" not in line

    async def test_basic_password_is_redacted_when_the_form_has_a_client_id(self, caplog):
        credentials = base64.b64encode(b"client-abc:basic-password-xyz").decode()
        echoed = (json.dumps({"error": "invalid_client",
                              "error_description": "bad secret basic-password-xyz"}).encode(),)

        line = await _rejected(
            caplog, TOKEN_FORM, headers=[(b"authorization", f"Basic {credentials}".encode())],
            body_parts=echoed)

        assert "client_id=client-abc" in line
        assert "basic-password-xyz" not in line

    async def test_every_value_of_a_repeated_secret_field_is_redacted(self, caplog):
        form = b"grant_type=authorization_code&code=first-code-0123456789&code=second-code-0123456789"
        echoed = (json.dumps({"error": "invalid_grant",
                              "error_description": "first-code-0123456789 is unknown"}).encode(),)

        line = await _rejected(caplog, form, body_parts=echoed)

        assert "first-code-0123456789" not in line

    async def test_reason_split_across_response_messages_is_logged_whole(self, caplog):
        body = json.dumps({"error": "invalid_client",
                           "error_description": "Missing client_id"}).encode()

        line = await _rejected(caplog, TOKEN_FORM, body_parts=(body[:15], body[15:]))

        assert 'error=invalid_client error_description="Missing client_id"' in line

    async def test_lowercase_basic_scheme_and_encoded_password(self, caplog):
        credentials = base64.b64encode(b"basic-client:pass%3Aword-xyz").decode()
        echoed = (json.dumps({"error": "invalid_client",
                              "error_description": "bad secret pass:word-xyz"}).encode(),)

        line = await _rejected(
            caplog, b"grant_type=authorization_code",
            headers=[(b"authorization", f"basic {credentials}".encode())], body_parts=echoed)

        assert "client_id=basic-client (from Basic)" in line
        assert "pass:word-xyz" not in line
        assert "pass%3Aword-xyz" not in line

    async def test_assertion_segments_are_redacted_wherever_they_appear(self, caplog):
        signature = "SIGNATURE-SEGMENT-0123456789"
        header = _b64url({"alg": "RS256", "kid": signature})
        claims = _b64url({"iss": CIMD_CLIENT_ID, "sub": CIMD_CLIENT_ID})
        form = urlencode({"grant_type": "authorization_code",
                          "client_assertion_type": JWT_BEARER,
                          "client_assertion": f"{header}.{claims}.{signature}"}).encode()

        line = await _rejected(caplog, form)

        assert signature not in line

    async def test_truncated_request_copy_drops_the_free_text_reason(self, caplog):
        form = b"grant_type=authorization_code&padding=" + b"p" * (70 * 1024) + b"&client_id=late"

        line = await _rejected(caplog, form)

        assert "error=invalid_client" in line
        assert "error_description" not in line
        assert "request=truncated" in line


async def test_request_messages_reach_the_app_as_sent_including_a_disconnect():
    """/token request messages are forwarded one by one, not buffered, so a client
    that disconnects mid-body is seen as disconnected rather than as a short body."""
    outer = [
        {"type": "http.request", "body": b"grant_type=authorization_code&co", "more_body": True},
        {"type": "http.disconnect"},
    ]
    seen = []

    async def inner(scope, receive, send):
        while True:
            message = await receive()
            seen.append(message["type"])
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 400, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def receive():
        return outer.pop(0)

    async def send(message):
        pass

    scope = {"type": "http", "method": "POST", "path": "/token", "query_string": b"", "headers": []}
    await _OAuthFixupMiddleware(inner)(scope, receive, send)

    assert seen == ["http.request", "http.disconnect"]
