"""FastMCP OAuth proxy extensions for Synapse."""

import asyncio
import logging
import os
from typing import List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from fastmcp.utilities.ui import create_secure_html_response
from mcp.server.auth.provider import OAuthClientInformationFull
from pydantic import AnyHttpUrl, AnyUrl, TypeAdapter

from .client_registry import (
    ClientRegistration,
    LegacyClientRegistry,
    create_legacy_client_registry,
)

logger = logging.getLogger("synapse_mcp.oauth")


GOVERNANCE_URL = "https://docs.synapse.org/synapse-docs/synapse-governance"
DATA_ACCESS_TYPES_URL = "https://docs.synapse.org/synapse-docs/data-access-types"
TERMS_URL = "https://www.synapse.org/TrustCenter:TermsOfService"
_LINK_ATTRS = 'target="_blank" rel="noopener noreferrer"'

# Wording pending governance sign-off (DPE-1901).
DATA_USE_NOTICE_HTML = f"""
        <div class="info-box" role="note" style="text-align:left;
        background:#fff7ed;border:1px solid #f97316;color:#7c2d12">
            <p><strong style="color:#c2410c">Before you continue</strong></p>
            <ul style="margin:8px 0 0 20px">
                <li>If you are not on an enterprise AI plan, turn off model
                training in your AI tool's settings first.</li>
                <li>Do not use a consumer AI plan with controlled-access data
                or metadata.
                <a href="{DATA_ACCESS_TYPES_URL}" {_LINK_ATTRS}>Synapse data
                access types</a></li>
                <li>The assistant may be able to create, change, share or delete
                things in Synapse on your behalf.</li>
            </ul>
        </div>
"""
ACKNOWLEDGE_CHECKBOX_HTML = f"""
            <p style="text-align:left;margin:0 0 20px">
                <label>
                    <input type="checkbox" name="ai_policy_ack" value="yes"
                    required />
                    I've read the notice above, the
                    <a href="{GOVERNANCE_URL}" {_LINK_ATTRS}>Synapse governance
                    policies</a> and the
                    <a href="{TERMS_URL}" {_LINK_ATTRS}>Terms of Service</a>,
                    and will follow them.
                </label>
            </p>
            """
_CONSENT_FORM_MARKER = '<form id="consentForm"'
_BUTTON_GROUP_MARKER = '<div class="button-group">'
_DENY_BUTTON_MARKER = 'value="deny"'
_MARKERS = (_CONSENT_FORM_MARKER, _BUTTON_GROUP_MARKER, _DENY_BUTTON_MARKER)

# Access-token claim naming the MCP client that signed in:
# ``{"client_id": str, "redirect_uris": [str, ...]}``.
MCP_CLIENT_CLAIM = "mcp_client"


class SessionAwareOAuthProxy(OAuthProxy):
    """Synapse OAuth proxy.

    Client registrations, upstream tokens, JTI mappings and auth codes are
    persisted by FastMCP's ``client_storage`` (Fernet-encrypted Redis in
    deployed environments). On top of FastMCP this class:

    * normalises DCR ``grant_types`` to include ``refresh_token``;
    * strips empty ``state`` parameters from the IdP callback redirect;
    * accepts second addresses with fixed scopes (``accept_resource_path``);
    * adds the data-use notice and acknowledgement to the consent page;
    * temporarily falls back to the read-only legacy client registry for
      clients registered before FastMCP's storage was enabled (DPE-1635),
      logging a WARNING on every hit. Removal tracked in DPE-1898.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._legacy_registry: LegacyClientRegistry = create_legacy_client_registry(os.environ)
        # Second addresses this server accepts, each mapped to the exact
        # scopes a sign-in for it is granted.
        self._extra_resources: dict[str, list[str]] = {}

    def accept_resource_path(self, path: str, scopes: list[str]) -> AnyHttpUrl:
        """Let clients sign in for a second address of this same server.

        Returns the full URL of that address. A sign-in for it is granted
        exactly ``scopes``, whatever the client asks for, so Synapse never
        issues more than that.

        Tokens keep the audience of the main address, so a token from that
        sign-in is also valid at the main address, still limited to
        ``scopes``. The second address's tool list limits what that address
        offers, not what the token can reach.
        """
        url = self._get_resource_url(path)
        self._extra_resources[str(url).rstrip("/")] = list(scopes)
        return url

    async def load_access_token(self, token: str):  # type: ignore[override]
        """Verify a token, and record which MCP client it was issued to.

        FastMCP hands tool checks the upstream Synapse token, whose
        ``client_id`` is this server's own Synapse OAuth client. The MCP client
        (ChatGPT, Claude, ...) is only named in our own token, so copy it into
        the claims under ``MCP_CLIENT_CLAIM`` for checks such as
        ``chatgpt_tools_middleware``.
        """
        access = await super().load_access_token(token)
        if access is None:
            return None
        try:
            client_id = self.jwt_issuer.verify_token(token).get("client_id")
        except Exception:  # super() already verified it; stay permissive here
            client_id = None
        if not client_id:
            return access

        redirect_uris: list[str] = []
        # A CIMD client ID is the URL of its metadata document and names the
        # client by itself, so only registered (DCR) clients need a lookup.
        if not urlparse(client_id).scheme:
            try:
                client = await self.get_client(client_id)
            except Exception:  # a store outage shouldn't turn a valid token into a 500
                logger.warning(
                    "Client lookup failed for %s; recording it without redirect URIs",
                    client_id, exc_info=True)
                client = None
            if client is not None:
                redirect_uris = [str(uri) for uri in client.redirect_uris or []]

        claims = {
            **(access.claims or {}),
            MCP_CLIENT_CLAIM: {"client_id": client_id, "redirect_uris": redirect_uris},
        }
        return access.model_copy(update={"claims": claims})

    async def authorize(self, client, params) -> str:
        """Treat an accepted second address as the main one (RFC 8707).

        A sign-in for a second address gets that address's scopes in place of
        the requested ones. FastMCP sends the transaction's scopes to Synapse,
        so this is what Synapse grants, and a refresh can't widen it.
        """
        requested = params
        resource = getattr(params, "resource", None)
        if resource:
            # Clients may add a query string; FastMCP ignores it as well.
            url = urlparse(str(resource))._replace(params="", query="", fragment="")
            scopes = self._extra_resources.get(urlunparse(url).rstrip("/"))
            if scopes is not None:
                params = params.model_copy(update={
                    "resource": str(self._resource_url),
                    "scopes": list(scopes),
                })
        self._log_sign_in(client, requested, params.scopes)
        return await super().authorize(client, params)

    def _log_sign_in(self, client, params, scopes_to_synapse) -> None:
        """Record how a client signs in: its redirect, resource and scopes.

        These are the values that decide which tools a client gets, and they
        differ by client, so they are logged at INFO. Nothing secret is logged.
        """
        none = "(none)"
        logger.info(
            "Sign-in started: client_id=%s client_name=%s redirect_uri=%s "
            "resource=%s scopes_requested=%s scopes_to_synapse=%s",
            client.client_id,
            getattr(client, "client_name", None) or none,
            params.redirect_uri,
            getattr(params, "resource", None) or none,
            " ".join(params.scopes or []) or none,
            " ".join(scopes_to_synapse or self.required_scopes or []) or none,
        )

    def _registration_to_proxy_client(self, record: ClientRegistration) -> ProxyDCRClient:
        """Build a ProxyDCRClient from a legacy ClientRegistration."""
        default_grants = ["authorization_code", "refresh_token"]
        adapter = TypeAdapter(List[AnyUrl])
        redirect_source = record.redirect_uris if record.redirect_uris else [
            "http://127.0.0.1"]
        redirect_uris = adapter.validate_python(redirect_source)
        return ProxyDCRClient(
            client_id=record.client_id,
            client_secret=record.client_secret,
            redirect_uris=redirect_uris,
            grant_types=record.grant_types or default_grants,
            scope=self._default_scope_str,
            token_endpoint_auth_method="none",
            allowed_redirect_uri_patterns=self._allowed_client_redirect_uris,
        )

    async def get_client(self, client_id: str) -> Optional[OAuthClientInformationFull]:
        """Look up a registered client.

        FastMCP's ``client_storage`` is authoritative. Only on a miss do we
        consult the legacy registry (read-only, off the event loop).
        """
        client = await super().get_client(client_id)
        if client is not None:
            return client

        try:
            registration = await asyncio.to_thread(self._legacy_registry.load_one, client_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Legacy client registry lookup failed for %s: %s", client_id, exc)
            registration = None

        if registration is None:
            logger.info("OAuth client %s not found; client must re-register", client_id)
            return None

        logger.warning(
            "OAuth client %s resolved from legacy client registry "
            "(not present in FastMCP client_storage); see DPE-1898",
            client_id,
        )
        return self._registration_to_proxy_client(registration)

    async def register_client(self, client_info):
        # Ensure grant_types includes refresh_token — many MCP clients
        # (including Claude Code) only send authorization_code.  The MCP
        # spec and FastMCP require both, so we normalise before validation.
        if client_info.grant_types:
            grants = list(client_info.grant_types)
            if "authorization_code" in grants and "refresh_token" not in grants:
                grants.append("refresh_token")
                client_info.grant_types = grants
                logger.debug("Normalised grant_types to include refresh_token")

        logger.debug("register_client called with: id=%s, redirect_uris=%s, grants=%s",
                     client_info.client_id, client_info.redirect_uris, client_info.grant_types)
        await super().register_client(client_info)

    async def _show_consent_page(self, request):
        """Add the data-use notice and acknowledgement to the consent page."""
        response = await super()._show_consent_page(request)
        if response.status_code != 200:
            return response  # FastMCP error page or redirect
        body = response.body.decode("utf-8")
        missing = [m for m in _MARKERS if m not in body]
        if missing:
            # Fail closed: never show Allow without the notice and tick box.
            raise RuntimeError(
                f"FastMCP consent page markup changed; missing {missing}. "
                "The data-use notice cannot be shown, so sign-in is blocked."
            )
        for marker, replacement in (
            (_CONSENT_FORM_MARKER, DATA_USE_NOTICE_HTML + _CONSENT_FORM_MARKER),
            (_BUTTON_GROUP_MARKER, ACKNOWLEDGE_CHECKBOX_HTML + _BUTTON_GROUP_MARKER),
            # Deny must work without ticking the box.
            (_DENY_BUTTON_MARKER, _DENY_BUTTON_MARKER + " formnovalidate"),
        ):
            body = body.replace(marker, replacement, 1)
        response.body = body.encode("utf-8")
        response.headers["content-length"] = str(len(response.body))
        return response

    async def _submit_consent(self, request):
        """Refuse approval unless the acknowledgement box was ticked."""
        form = await request.form()  # cached by Starlette for super()
        if form.get("action") == "approve" and form.get("ai_policy_ack") != "yes":
            return create_secure_html_response(
                "<h1>Acknowledgement required</h1><p>Go back and tick the box "
                "to confirm you have read the notice.</p>",
                status_code=400,
            )
        return await super()._submit_consent(request)

    async def _handle_idp_callback(self, request, *args, **kwargs):
        result = await super()._handle_idp_callback(request, *args, **kwargs)

        if result and hasattr(result, "headers"):
            location = result.headers.get("location")
            if location:
                parsed = urlparse(location)
                query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
                filtered_pairs = [
                    (key, value)
                    for key, value in query_pairs
                    if not (
                        key == "state"
                        and (
                            value is None
                            or value == ""
                            or (isinstance(value, str) and value.lower() == "none")
                        )
                    )
                ]

                if len(filtered_pairs) != len(query_pairs):
                    new_query = urlencode(filtered_pairs, doseq=True)
                    new_location = urlunparse(parsed._replace(query=new_query))
                    result.headers["location"] = new_location
                    logger.debug(
                        "Removed empty state parameter from callback redirect")

        return result


__all__ = ["SessionAwareOAuthProxy"]
