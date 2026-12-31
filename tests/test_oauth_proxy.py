"""Tests for the Synapse OAuth proxy (FastMCP client_storage + legacy read-only fallback)."""

import importlib
import logging
from types import SimpleNamespace

import pytest
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import OAuthClientInformationFull
from key_value.aio.stores.memory import MemoryStore
from starlette.responses import RedirectResponse

import synapse_mcp.connection_auth as connection_auth
from synapse_mcp.oauth.client_registry import ClientRegistration
from synapse_mcp.oauth.proxy import SessionAwareOAuthProxy


pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeLegacyRegistry:
    """Read-only stand-in for the legacy client registry."""

    def __init__(self, records=None):
        self.records = dict(records or {})
        self.lookups = []

    def list_client_ids(self):
        return sorted(self.records)

    def load_one(self, client_id):
        self.lookups.append(client_id)
        return self.records.get(client_id)


def build_proxy(monkeypatch, legacy: FakeLegacyRegistry | None = None, storage=None, token_verifier=None):
    legacy = legacy if legacy is not None else FakeLegacyRegistry()
    monkeypatch.setattr(
        "synapse_mcp.oauth.proxy.create_legacy_client_registry", lambda *_, **__: legacy)
    if token_verifier is None:
        token_verifier = SimpleNamespace(required_scopes=[])
    return SessionAwareOAuthProxy(
        upstream_authorization_endpoint="https://auth",
        upstream_token_endpoint="https://token",
        upstream_client_id="client",
        upstream_client_secret="secret",
        redirect_path="/oauth/callback",
        token_verifier=token_verifier,
        base_url="http://localhost",
        client_storage=storage if storage is not None else MemoryStore(),
    )


@pytest.mark.anyio
async def test_handle_callback_sanitizes_none_state(monkeypatch):
    proxy = build_proxy(monkeypatch)

    async def fake_handle(self, request, *args, **kwargs):
        return RedirectResponse("http://app/callback?code=new-token&state=None")

    monkeypatch.setattr(OAuthProxy, "_handle_idp_callback", fake_handle)

    request = SimpleNamespace(headers={})

    response = await proxy._handle_idp_callback(request)

    assert isinstance(response, RedirectResponse)
    location = response.headers["location"]
    assert "code=new-token" in location
    assert "state=None" not in location
    assert "state=" not in location


@pytest.mark.anyio
async def test_handle_callback_preserves_valid_state(monkeypatch):
    proxy = build_proxy(monkeypatch)

    async def fake_handle(self, request, *args, **kwargs):
        return RedirectResponse("http://app/callback?code=token&state=valid123")

    monkeypatch.setattr(OAuthProxy, "_handle_idp_callback", fake_handle)

    request = SimpleNamespace(headers={})

    response = await proxy._handle_idp_callback(request)

    assert response.headers["location"].endswith("state=valid123")


@pytest.mark.anyio
async def test_connection_auth_with_oauth_token(monkeypatch):
    """Test that connection_auth.get_synapse_client works when an OAuth
    access token has been placed into the context by middleware.

    In fastmcp >=2.14.6 the OAuthProxy.verify_token() path requires tokens
    that were minted by the proxy's own JWT issuer (via the full
    exchange_authorization_code flow).  We therefore test the
    connection_auth layer independently — the middleware is responsible for
    placing the token in context, and connection_auth simply consumes it.
    """

    class DummySynapse:
        def __init__(self, *_, **__):
            self.logged_in = None

        def login(self, authToken=None, **kwargs):
            self.logged_in = authToken

        def getUserProfile(self):
            return {"ownerId": "user-123", "userName": "tester"}

    monkeypatch.setattr(connection_auth.synapseclient, "Synapse", DummySynapse)

    class DummyContext:
        def __init__(self):
            self._state = {}

        async def get_state(self, key, default=None):
            if key in self._state:
                return self._state[key]
            if default is not None:
                return default
            raise KeyError(key)

        async def set_state(self, key, value, serializable=True):
            self._state[key] = value

    token = "oauth-token-123"
    ctx = DummyContext()
    await ctx.set_state("oauth_access_token", token)

    client = await connection_auth.get_synapse_client(ctx)
    assert isinstance(client, DummySynapse)
    assert client.logged_in == token


def _client_info(client_id="client-xyz", grants=("authorization_code",)):
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=["http://127.0.0.1:5000/callback"],
        grant_types=list(grants),
        token_endpoint_auth_method="none",
    )


@pytest.mark.anyio
async def test_register_client_normalises_grants_and_uses_client_storage(monkeypatch):
    storage = MemoryStore()
    legacy = FakeLegacyRegistry()
    proxy = build_proxy(monkeypatch, legacy=legacy, storage=storage)

    await proxy.register_client(_client_info())

    stored = await storage.get(key="client-xyz", collection="mcp-oauth-proxy-clients")
    assert stored is not None
    assert set(stored["grant_types"]) == {"authorization_code", "refresh_token"}
    # No write path to the legacy registry exists any more.
    assert legacy.records == {}


@pytest.mark.anyio
async def test_registered_client_survives_restart_via_shared_storage(monkeypatch):
    """Simulates a container restart: new proxy, same Redis-backed storage."""
    storage = MemoryStore()
    await build_proxy(monkeypatch, storage=storage).register_client(_client_info())

    legacy = FakeLegacyRegistry()
    restarted = build_proxy(monkeypatch, legacy=legacy, storage=storage)

    client = await restarted.get_client("client-xyz")
    assert client is not None
    assert client.client_id == "client-xyz"
    assert legacy.lookups == []  # FastMCP hit; legacy registry not consulted


@pytest.mark.anyio
async def test_get_client_falls_back_to_legacy_registry_with_warning(monkeypatch, caplog):
    legacy = FakeLegacyRegistry({
        "legacy-client": ClientRegistration(
            client_id="legacy-client",
            client_secret=None,
            redirect_uris=["http://127.0.0.1:5000/callback"],
            grant_types=["authorization_code", "refresh_token"],
        )
    })
    proxy = build_proxy(monkeypatch, legacy=legacy)

    with caplog.at_level(logging.INFO, logger="synapse_mcp.oauth"):
        client = await proxy.get_client("legacy-client")

    assert client is not None
    assert client.client_id == "legacy-client"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("legacy client registry" in r.getMessage() for r in warnings)


@pytest.mark.anyio
async def test_get_client_unknown_returns_none_and_logs_info(monkeypatch, caplog):
    proxy = build_proxy(monkeypatch)

    with caplog.at_level(logging.INFO, logger="synapse_mcp.oauth"):
        assert await proxy.get_client("nonexistent") is None

    assert any(
        r.levelno == logging.INFO and "must re-register" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.anyio
async def test_upstream_client_id_resolves_without_registration(monkeypatch):
    """claude.ai-style clients that skip DCR are handled by FastMCP itself."""
    legacy = FakeLegacyRegistry()
    proxy = build_proxy(monkeypatch, legacy=legacy)

    client = await proxy.get_client("client")  # == upstream_client_id

    assert client is not None
    assert legacy.lookups == []


def test_session_storage_package_removed():
    with pytest.raises(ImportError):
        importlib.import_module("synapse_mcp.session_storage")


def _sign_in_params(**overrides):
    from mcp.server.auth.provider import AuthorizationParams

    fields = dict(
        state="s", scopes=["openid", "view", "modify"], code_challenge="c",
        redirect_uri="https://chatgpt.com/connector/oauth/callback",
        redirect_uri_provided_explicitly=True,
        resource="http://localhost/mcp",
    )
    fields.update(overrides)
    return AuthorizationParams(**fields)


@pytest.mark.anyio
async def test_sign_in_is_logged_at_info(monkeypatch, caplog):
    """Staging needs one log line per sign-in showing what the client sent."""
    proxy = build_proxy(monkeypatch)

    async def fake_authorize(self, client, params):
        return "https://auth/next"

    monkeypatch.setattr(OAuthProxy, "authorize", fake_authorize)
    client = SimpleNamespace(client_id="abc123", client_name="ChatGPT")

    with caplog.at_level("INFO", logger="synapse_mcp.oauth"):
        assert await proxy.authorize(client, _sign_in_params()) == "https://auth/next"

    [message] = [r.getMessage() for r in caplog.records
                 if r.getMessage().startswith("Sign-in started")]
    assert "client_id=abc123" in message
    assert "client_name=ChatGPT" in message
    assert "redirect_uri=https://chatgpt.com/connector/oauth/callback" in message
    assert "resource=http://localhost/mcp" in message
    assert "scopes_requested=openid view modify" in message
    assert "scopes_to_synapse=openid view modify" in message


@pytest.mark.anyio
async def test_sign_in_log_shows_a_missing_resource_and_default_scopes(monkeypatch, caplog):
    proxy = build_proxy(
        monkeypatch,
        token_verifier=SimpleNamespace(required_scopes=["openid", "view"]))

    async def fake_authorize(self, client, params):
        return "https://auth/next"

    monkeypatch.setattr(OAuthProxy, "authorize", fake_authorize)
    client = SimpleNamespace(client_id="abc123", client_name=None)

    with caplog.at_level("INFO", logger="synapse_mcp.oauth"):
        await proxy.authorize(client, _sign_in_params(resource=None, scopes=None))

    [message] = [r.getMessage() for r in caplog.records
                 if r.getMessage().startswith("Sign-in started")]
    assert "client_name=(none)" in message
    assert "resource=(none)" in message
    assert "scopes_requested=(none)" in message
    assert "scopes_to_synapse=openid view" in message
