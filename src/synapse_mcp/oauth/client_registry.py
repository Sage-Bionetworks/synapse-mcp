"""Read-only access to the legacy OAuth client registry.

Before FastMCP's ``client_storage`` was wired in (DPE-1633, 2026-04-10),
dynamically registered clients were persisted here as plaintext JSON, in
either a Redis hash (``synapse_mcp:client_registry``) or a local file.
Clients are no longer written to this registry; FastMCP's encrypted
``client_storage`` is the single source of truth.

This module is kept only so that clients which exist *solely* in the legacy
registry keep working while we measure whether any remain (DPE-1635).
Removal of this module and purge of the Redis key is tracked in DPE-1898.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
from typing import Mapping, Optional

try:
    import redis
    from redis.exceptions import RedisError

    REDIS_AVAILABLE = True
except ImportError:  # pragma: no cover - redis optional
    redis = None  # type: ignore[assignment]
    RedisError = Exception  # type: ignore[assignment, misc]
    REDIS_AVAILABLE = False

logger = logging.getLogger("synapse_mcp.oauth")

LEGACY_REDIS_NAMESPACE = "synapse_mcp:client_registry"


@dataclass
class ClientRegistration:
    """Serializable representation of a dynamically registered client."""

    client_id: str
    client_secret: Optional[str]
    redirect_uris: list[str]
    grant_types: list[str]


def _parse_record(item: dict) -> ClientRegistration:
    return ClientRegistration(
        client_id=item["client_id"],
        client_secret=item.get("client_secret"),
        redirect_uris=list(item.get("redirect_uris", [])),
        grant_types=list(item.get("grant_types", [])),
    )


class LegacyClientRegistry:
    """Read-only view of the legacy client registry."""

    def list_client_ids(self) -> list[str]:  # pragma: no cover - interface only
        raise NotImplementedError

    def load_one(self, client_id: str) -> Optional[ClientRegistration]:  # pragma: no cover - interface only
        raise NotImplementedError


class FileLegacyClientRegistry(LegacyClientRegistry):
    """Reads the legacy JSON file registry (local development only)."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def _read(self) -> dict:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text())
        except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover - defensive
            logger.warning("Failed to read legacy client registry file %s: %s", self._path, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def list_client_ids(self) -> list[str]:
        return sorted(self._read().keys())

    def load_one(self, client_id: str) -> Optional[ClientRegistration]:
        item = self._read().get(client_id)
        if item is None:
            return None
        try:
            return _parse_record(item)
        except (KeyError, TypeError) as exc:  # pragma: no cover - defensive
            logger.warning("Malformed legacy file client record for %s: %s", client_id, exc)
            return None


class RedisLegacyClientRegistry(LegacyClientRegistry):
    """Reads the legacy Redis hash registry."""

    def __init__(self, redis_url: str, namespace: str = LEGACY_REDIS_NAMESPACE) -> None:
        if not REDIS_AVAILABLE:  # pragma: no cover - defensive
            raise RuntimeError("Redis support not available - install redis package")
        self._namespace = namespace
        # Fail fast: get_client consults this on every FastMCP miss, so a hung
        # Valkey must not stall sign-in. RedisError is caught in load_one.
        self._redis = redis.Redis.from_url(
            redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
        )

    def list_client_ids(self) -> list[str]:
        return sorted(self._redis.hkeys(self._namespace))

    def load_one(self, client_id: str) -> Optional[ClientRegistration]:
        try:
            raw = self._redis.hget(self._namespace, client_id)
        except RedisError as exc:  # pragma: no cover - network failures
            logger.warning("Failed to load legacy client %s from Redis: %s", client_id, exc)
            return None

        if raw is None:
            return None
        try:
            return _parse_record(json.loads(raw))
        except (KeyError, TypeError, json.JSONDecodeError) as exc:  # pragma: no cover - defensive
            logger.warning("Malformed legacy Redis client record for %s: %s", client_id, exc)
            return None


def create_legacy_client_registry(env: Optional[Mapping[str, str]] = None) -> LegacyClientRegistry:
    """Open the legacy registry using the same configuration rules as before."""

    env = env if env is not None else os.environ
    backend = (env.get("SYNAPSE_MCP_CLIENT_REGISTRY_BACKEND") or "auto").lower()

    if backend == "auto":
        backend = "redis" if env.get("REDIS_URL") else "file"

    if backend == "redis":
        redis_url = env.get("REDIS_URL")
        if redis_url and REDIS_AVAILABLE:
            logger.info("Legacy client registry (read-only): Redis at %s", _redact_redis_url(redis_url))
            return RedisLegacyClientRegistry(redis_url)
        logger.warning("Redis legacy client registry requested but unavailable; falling back to file backend")

    path = env.get("SYNAPSE_MCP_CLIENT_REGISTRY_PATH")
    if path is None:
        base_dir = env.get("SYNAPSE_MCP_STATE_DIR")
        registry_dir = Path(base_dir) if base_dir else Path.home() / ".cache" / "synapse-mcp"
        path = str(registry_dir / "client_registry.json")

    resolved_path = Path(path).expanduser()
    logger.info("Legacy client registry (read-only): file at %s", resolved_path)
    return FileLegacyClientRegistry(resolved_path)


def _redact_redis_url(redis_url: str) -> str:
    if "@" in redis_url:
        return redis_url.split("@", 1)[-1]
    return redis_url


__all__ = [
    "LEGACY_REDIS_NAMESPACE",
    "ClientRegistration",
    "FileLegacyClientRegistry",
    "LegacyClientRegistry",
    "RedisLegacyClientRegistry",
    "create_legacy_client_registry",
]
