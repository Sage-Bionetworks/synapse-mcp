"""Tests for the OAuth proxy with persistent client registry."""

import json
from types import SimpleNamespace

import pytest
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import OAuthClientInformationFull
from starlette.responses import RedirectResponse

import synapse_mcp.connection_auth as connection_auth
from synapse_mcp.oauth.proxy import SessionAwareOAuthProxy


pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeRegistry:
    def __init__(self):
        self.records = {}

    def load_all(self):
        return list(self.records.values())

    def load_one(self, client_id):
        return self.records.get(client_id)

    def save(self, registration):
        self.records[registration.client_id] = registration

    def remove(self, client_id):
        self.records.pop(client_id, None)


def build_proxy(monkeypatch, registry: FakeRegistry | None = None, token_verifier=None):
    if registry is not None:
        monkeypatch.setattr(
            "synapse_mcp.oauth.proxy.create_client_registry", lambda *_, **__: registry)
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
    )


@pytest.mark.anyio
async def test_handle_callback_sanitizes_none_state(monkeypatch):
    proxy = build_proxy(monkeypatch, FakeRegistry())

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
    proxy = build_proxy(monkeypatch, FakeRegistry())

    async def fake_handle(self, request, *args, **kwargs):
        return RedirectResponse("http://app/callback?code=token&state=valid123")

    monkeypatch.setattr(OAuthProxy, "_handle_idp_callback", fake_handle)

    request = SimpleNamespace(headers={})

    response = await proxy._handle_idp_callback(request)

    assert response.headers["location"].endswith("state=valid123")


@pytest.mark.anyio
async def test_client_registry_persists_across_instances(monkeypatch, tmp_path):
    registry_path = tmp_path / "clients.json"
    monkeypatch.setenv("SYNAPSE_MCP_CLIENT_REGISTRY_PATH", str(registry_path))

    proxy = build_proxy(monkeypatch)

    client_info = OAuthClientInformationFull(
        client_id="client-xyz",
        client_secret="secret",
        redirect_uris=["http://127.0.0.1:5000/callback"],
        grant_types=["authorization_code"],
    )

    await proxy.register_client(client_info)

    saved = json.loads(registry_path.read_text())
    assert "client-xyz" in saved

    new_proxy = build_proxy(monkeypatch)

    assert await new_proxy.get_client("client-xyz") is not None


@pytest.mark.anyio
async def test_static_clients_loaded_from_env(monkeypatch):
    payload = json.dumps(
        [
            {
                "client_id": "static-client",
                "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
            }
        ]
    )
    monkeypatch.setenv("SYNAPSE_MCP_STATIC_CLIENTS", payload)

    proxy = build_proxy(monkeypatch, FakeRegistry())

    assert await proxy.get_client("static-client") is not None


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


@pytest.mark.anyio
async def test_get_client_falls_back_to_registry(monkeypatch):
    """A fresh proxy (empty _client_store) should resolve clients
    that exist only in the persistent registry — simulates a
    container restart where the DiskStore is wiped but Redis persists."""
    from synapse_mcp.oauth.client_registry import ClientRegistration

    registry = FakeRegistry()
    registry.records["persisted-client"] = ClientRegistration(
        client_id="persisted-client",
        client_secret=None,
        redirect_uris=["http://127.0.0.1:5000/callback"],
        grant_types=["authorization_code", "refresh_token"],
    )

    proxy = build_proxy(monkeypatch, registry)

    result = await proxy.get_client("persisted-client")
    assert result is not None
    assert result.client_id == "persisted-client"

    assert await proxy.get_client("nonexistent") is None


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
    proxy = build_proxy(monkeypatch, FakeRegistry())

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
        monkeypatch, FakeRegistry(),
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
