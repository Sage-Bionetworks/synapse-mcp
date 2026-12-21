"""FastMCP OAuth proxy extensions for Synapse."""

import asyncio
import logging
import os
from typing import List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
from mcp.server.auth.provider import OAuthClientInformationFull
from pydantic import AnyUrl, TypeAdapter

from .client_registry import (
    ClientRegistration,
    LegacyClientRegistry,
    create_legacy_client_registry,
)

logger = logging.getLogger("synapse_mcp.oauth")


class SessionAwareOAuthProxy(OAuthProxy):
    """Synapse OAuth proxy.

    Client registrations, upstream tokens, JTI mappings and auth codes are
    persisted by FastMCP's ``client_storage`` (Fernet-encrypted Redis in
    deployed environments). On top of FastMCP this class:

    * normalises DCR ``grant_types`` to include ``refresh_token``;
    * strips empty ``state`` parameters from the IdP callback redirect;
    * temporarily falls back to the read-only legacy client registry for
      clients registered before FastMCP's storage was enabled (DPE-1635),
      logging a WARNING on every hit. Removal tracked in DPE-1898.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._legacy_registry: LegacyClientRegistry = create_legacy_client_registry(os.environ)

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
