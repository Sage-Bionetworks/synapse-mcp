"""End-to-end tests for the data-use notice on the OAuth consent page."""

import base64
import hashlib
import re
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from synapse_mcp.oauth.proxy import (
    _MARKERS,
    DATA_ACCESS_TYPES_URL,
    GOVERNANCE_URL,
    TERMS_URL,
    SessionAwareOAuthProxy,
)

pytestmark = pytest.mark.anyio("asyncio")


@pytest.fixture
def anyio_backend():
    return "asyncio"


BASE_URL = "http://localhost:9000"
CALLBACK = "http://localhost:1234/cb"


@pytest.fixture
def consent(monkeypatch, tmp_path):
    """Yield (client, consent_url, page) for a freshly started sign-in."""
    registry = SimpleNamespace(load_one=lambda _: None, save=lambda _: None)
    monkeypatch.setattr(
        "synapse_mcp.oauth.proxy.create_client_registry", lambda *_, **__: registry)
    monkeypatch.setattr("fastmcp.settings.home", tmp_path)
    proxy = SessionAwareOAuthProxy(
        upstream_authorization_endpoint="https://signin.example.org",
        upstream_token_endpoint="https://token.example.org",
        upstream_client_id="client",
        upstream_client_secret="secret" * 8,
        redirect_path="/oauth/callback",
        token_verifier=SimpleNamespace(required_scopes=[], scopes_supported=[]),
        base_url=BASE_URL,
    )
    app = FastMCP("Synapse MCP Server", auth=proxy).http_app()
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
        client_id = client.post("/register", json={
            "client_name": "Test",
            "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }).json()["client_id"]
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(b"a" * 50).digest()).rstrip(b"=").decode()
        url = client.get("/authorize", params={
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s",
        }).headers["location"]
        yield client, url, client.get(url).text


def submit(consent, **fields):
    client, url, page = consent
    hidden = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]+)"', page))
    return client.post(url, data={**hidden, "submit": "true", **fields})


def test_notice_and_checkbox_are_shown(consent):
    page = consent[2]
    form = page[page.index('<form id="consentForm"'):page.index("</form>")]
    notice = page[page.index("Before you continue"):page.index('<form id="consentForm"')]
    assert "controlled-access data or metadata" in " ".join(notice.split())
    assert f'href="{DATA_ACCESS_TYPES_URL}"' in notice
    assert re.search(r'name="ai_policy_ack"[^>]*required', form)
    assert re.search(r'value="deny" formnovalidate', form)
    assert f'href="{GOVERNANCE_URL}"' in form
    assert f'href="{TERMS_URL}"' in form


def test_approve_without_acknowledgement_is_refused(consent):
    assert submit(consent, action="approve").status_code == 400


def test_approve_after_acknowledgement_goes_to_sign_in(consent):
    submit(consent, action="approve")  # a refused attempt can be retried
    response = submit(consent, action="approve", ai_policy_ack="yes")
    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    assert location.scheme == "https"
    assert location.hostname == "signin.example.org"


def test_deny_does_not_need_acknowledgement(consent):
    response = submit(consent, action="deny")
    assert response.status_code == 302
    assert "error=access_denied" in response.headers["location"]


@pytest.mark.parametrize("marker", _MARKERS)
def test_changed_fastmcp_markup_blocks_sign_in(consent, monkeypatch, marker):
    """If FastMCP's page no longer has a marker, refuse to show it at all."""
    from fastmcp.server.auth.oauth_proxy import consent as fastmcp_consent

    client, url, _ = consent
    real = fastmcp_consent.create_consent_html
    monkeypatch.setattr(fastmcp_consent, "create_consent_html",
                        lambda **kw: real(**kw).replace(marker, ""))
    with pytest.raises(RuntimeError, match="markup changed"):
        client.get(url)


def test_server_sends_synapse_logo():
    from synapse_mcp.app import mcp

    assert mcp.icons[0].src.startswith("data:image/svg+xml;base64,")
    assert mcp.website_url == "https://www.synapse.org"
