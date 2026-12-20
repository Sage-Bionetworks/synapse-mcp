#!/usr/bin/env python
"""Report OAuth clients that exist only in the legacy client registry (DPE-1635).

Read-only. For every client ID in the legacy registry (Redis hash
``synapse_mcp:client_registry``, or the local JSON file), checks whether
FastMCP's encrypted ``client_storage`` also has it. Clients that are
*legacy-only* are the ones that would have to re-register once the legacy
fallback is removed (DPE-1898).

Must run with the same environment as the server, because it needs
``REDIS_URL`` and ``SYNAPSE_OAUTH_CLIENT_SECRET`` to open FastMCP's store.
In deployed environments run it inside a task (e.g. via ECS exec):

    python scripts/audit_legacy_oauth_clients.py

Prints client IDs and counts only; never prints secrets. Exit code is 0 when
no legacy-only clients were found, 1 when some were, 2 on configuration error.
"""

from __future__ import annotations

import asyncio
import os
import sys

from synapse_mcp.oauth.client_registry import create_legacy_client_registry
from synapse_mcp.oauth.factory import _create_redis_storage

# Collection FastMCP's OAuthProxy uses for DCR clients (fastmcp 3.4.x,
# OAuthProxy._client_store default_collection).
FASTMCP_CLIENT_COLLECTION = "mcp-oauth-proxy-clients"


async def _audit(env: dict[str, str]) -> int:
    client_secret = env.get("SYNAPSE_OAUTH_CLIENT_SECRET")
    if not env.get("REDIS_URL") or not client_secret:
        print("REDIS_URL and SYNAPSE_OAUTH_CLIENT_SECRET must both be set.", file=sys.stderr)
        return 2

    storage = _create_redis_storage(env, client_secret)
    if storage is None:
        print("Could not open FastMCP client_storage.", file=sys.stderr)
        return 2

    legacy = create_legacy_client_registry(env)
    legacy_ids = legacy.list_client_ids()

    in_both: list[str] = []
    legacy_only: list[str] = []
    unreadable: list[str] = []
    for client_id in legacy_ids:
        try:
            value = await storage.get(key=client_id, collection=FASTMCP_CLIENT_COLLECTION)
        except Exception:  # decryption failure, e.g. after upstream secret rotation
            unreadable.append(client_id)
            continue
        (in_both if value is not None else legacy_only).append(client_id)

    print(f"Legacy registry clients:            {len(legacy_ids)}")
    print(f"  also in FastMCP client_storage:   {len(in_both)}")
    print(f"  legacy-only (would re-register):  {len(legacy_only)}")
    print(f"  FastMCP entry unreadable:         {len(unreadable)}")
    for client_id in legacy_only:
        print(f"legacy-only: {client_id}")
    for client_id in unreadable:
        print(f"unreadable:  {client_id}")

    # Unreadable entries are misses for OAuthProxy too, so they count as legacy-only.
    return 1 if (legacy_only or unreadable) else 0


def main() -> int:
    return asyncio.run(_audit(dict(os.environ)))


if __name__ == "__main__":
    sys.exit(main())
