"""End-to-end tests for the data-use notice on the OAuth consent page."""

import asyncio
import base64
import functools
import hashlib
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from synapse_mcp import mcp
from synapse_mcp.chatgpt import SynapseFastMCP, chatgpt_tools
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
WRITE_ACCESS = ("The assistant may be able to create, change, share or delete "
                "things in Synapse on your behalf.")
READ_ONLY = ("With this sign-in, the assistant can only read things in Synapse. "
             "It can't make changes on your behalf.")

# (resource, scope) for each kind of sign-in: the main address with no scope
# or with "modify", and /chatgpt, asking for more than it is granted.
MCP_DEFAULT = (None, None)
MCP_MODIFY = (f"{BASE_URL}/mcp", "openid view modify")
CHATGPT = (f"{BASE_URL}/chatgpt", "openid view modify")
SIGN_INS = {"mcp-default": MCP_DEFAULT, "mcp-modify": MCP_MODIFY, "chatgpt": CHATGPT}


@pytest.fixture
def server(monkeypatch, tmp_path):
    """A running server with sign-in turned on: (client, proxy)."""
    registry = SimpleNamespace(load_one=lambda _: None)
    monkeypatch.setattr(
        "synapse_mcp.oauth.proxy.create_legacy_client_registry", lambda *_, **__: registry)
    monkeypatch.setattr("fastmcp.settings.home", tmp_path)
    proxy = SessionAwareOAuthProxy(
        upstream_authorization_endpoint="https://signin.example.org",
        upstream_token_endpoint="https://token.example.org",
        upstream_client_id="client",
        upstream_client_secret="secret" * 8,
        redirect_path="/oauth/callback",
        token_verifier=SimpleNamespace(
            required_scopes=["openid", "view"], scopes_supported=["openid", "view"]),
        base_url=BASE_URL,
        valid_scopes=["openid", "view", "modify"],
    )
    app = SynapseFastMCP("Synapse MCP Server", auth=proxy)
    for tool in asyncio.run(chatgpt_tools(mcp)):
        app.add_tool(tool)
    with TestClient(app.http_app(), base_url=BASE_URL, follow_redirects=False) as client:
        yield client, proxy


@pytest.fixture
def sign_in(server):
    """Return a function that starts a sign-in and returns (client, url, response)."""
    client, _ = server

    def start(resource=None, scope=None):
        client_id = client.post("/register", json={
            "client_name": "Test",
            "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": "openid view modify",
        }).json()["client_id"]
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(b"a" * 50).digest()).rstrip(b"=").decode()
        params = {
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s",
        }
        if resource:
            params["resource"] = resource
        if scope:
            params["scope"] = scope
        url = client.get("/authorize", params=params).headers["location"]
        assert url.startswith(f"{BASE_URL}/consent"), url
        return client, url, client.get(url)

    return start


@pytest.fixture(params=list(SIGN_INS.values()), ids=list(SIGN_INS))
def consent(request, sign_in):
    """(client, consent_url, response) for each kind of sign-in."""
    return sign_in(*request.param)


def notice_text(page):
    """The notice above the consent form, as plain words."""
    notice = page[page.index("Before you continue"):page.index('<form id="consentForm"')]
    return " ".join(re.sub(r"<[^>]+>", " ", notice).split())


def submit(consent, **fields):
    client, url, response = consent
    hidden = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]+)"', response.text))
    return client.post(url, data={**hidden, "submit": "true", **fields})


def test_notice_and_checkbox_are_shown(consent):
    page = consent[2].text
    form = page[page.index('<form id="consentForm"'):page.index("</form>")]
    notice = page[page.index("Before you continue"):page.index('<form id="consentForm"')]
    text = notice_text(page)
    assert "turn off model training" in text
    assert "controlled-access data or metadata" in text
    assert f'href="{DATA_ACCESS_TYPES_URL}"' in notice
    assert re.search(r'name="ai_policy_ack"[^>]*required', form)
    assert re.search(r'value="deny" formnovalidate', form)
    assert f'href="{GOVERNANCE_URL}"' in form
    assert f'href="{TERMS_URL}"' in form


@pytest.mark.parametrize("kind", [MCP_DEFAULT, MCP_MODIFY], ids=["mcp-default", "mcp-modify"])
def test_main_address_shows_write_access(sign_in, kind):
    text = notice_text(sign_in(*kind)[2].text)
    assert WRITE_ACCESS in text
    assert READ_ONLY not in text


@pytest.mark.parametrize("resource, scope", [
    (CHATGPT[0], "openid view modify"),
    (CHATGPT[0], "openid view"),
    (CHATGPT[0], None),
    (f"{BASE_URL}/mcp", "openid view"),
], ids=["chatgpt-modify", "chatgpt-view", "chatgpt-no-scope", "mcp-view"])
def test_sign_in_without_modify_says_read_only(sign_in, resource, scope):
    text = notice_text(sign_in(resource, scope)[2].text)
    assert READ_ONLY in text
    assert "create, change, share or delete" not in text


@pytest.mark.parametrize("txn_id", [None, "no-such-sign-in"])
def test_unreadable_sign_in_keeps_write_access(server, txn_id):
    """A sign-in that can't be read back is not treated as read-only."""
    client, proxy = server
    check = functools.partial(proxy._is_read_only_sign_in, txn_id)
    assert client.portal.call(check) is False


def test_storage_error_keeps_write_access(server, monkeypatch, caplog):
    """If the saved sign-in can't be read, warn about write access and log it."""
    client, proxy = server

    async def fail(**_):
        raise TimeoutError("redis timed out")

    monkeypatch.setattr(proxy._transaction_store, "get", fail)
    with caplog.at_level("WARNING", logger="synapse_mcp.oauth"):
        assert client.portal.call(proxy._is_read_only_sign_in, "some-sign-in") is False
    assert "Could not read sign-in some-sign-in" in caplog.text


@pytest.mark.parametrize("scopes", [["openid", "view", "authorize"], ["openid", "download"]])
def test_other_scopes_keep_write_access(server, sign_in, scopes):
    """Only openid and view count as read-only; any other scope keeps the warning."""
    client, proxy = server
    url = sign_in(f"{BASE_URL}/mcp", "openid view")[1]
    [txn_id] = parse_qs(urlparse(url).query)["txn_id"]

    async def save_scopes():
        txn = await proxy._transaction_store.get(key=txn_id)
        txn.scopes = scopes
        await proxy._transaction_store.put(key=txn_id, value=txn, ttl=60)

    client.portal.call(save_scopes)
    assert client.portal.call(proxy._is_read_only_sign_in, txn_id) is False
    assert WRITE_ACCESS in notice_text(client.get(url).text)


def test_content_length_matches_the_page(consent):
    response = consent[2]
    assert int(response.headers["content-length"]) == len(response.content)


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
