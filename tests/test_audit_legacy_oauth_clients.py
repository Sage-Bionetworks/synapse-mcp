"""Tests for scripts/audit_legacy_oauth_clients.py (DPE-1635)."""

import importlib.util
from pathlib import Path

import pytest
from key_value.aio.stores.memory import MemoryStore

pytestmark = pytest.mark.anyio("asyncio")

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_legacy_oauth_clients.py"
ENV = {"REDIS_URL": "redis://localhost/0", "SYNAPSE_OAUTH_CLIENT_SECRET": "s3cret"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def audit():
    spec = importlib.util.spec_from_file_location("audit_legacy_oauth_clients", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLegacy:
    def __init__(self, ids):
        self._ids = ids

    def list_client_ids(self):
        return list(self._ids)


class ExplodingStore(MemoryStore):
    async def get(self, key, *, collection=None):
        if key == "bad":
            raise ValueError("decryption failed")
        return await super().get(key=key, collection=collection)


async def _run(audit, monkeypatch, legacy_ids, storage):
    monkeypatch.setattr(audit, "_create_redis_storage", lambda env, secret: storage)
    monkeypatch.setattr(audit, "create_legacy_client_registry", lambda env: FakeLegacy(legacy_ids))
    return await audit._audit(dict(ENV))


@pytest.mark.anyio
async def test_reports_zero_when_all_clients_migrated(audit, monkeypatch, capsys):
    storage = MemoryStore()
    await storage.put(key="a", value={"client_id": "a"}, collection=audit.FASTMCP_CLIENT_COLLECTION)

    assert await _run(audit, monkeypatch, ["a"], storage) == 0
    assert "legacy-only (would re-register):  0" in capsys.readouterr().out


@pytest.mark.anyio
async def test_reports_legacy_only_and_unreadable(audit, monkeypatch, capsys):
    storage = ExplodingStore()
    await storage.put(key="a", value={"client_id": "a"}, collection=audit.FASTMCP_CLIENT_COLLECTION)

    assert await _run(audit, monkeypatch, ["a", "old", "bad"], storage) == 1
    out = capsys.readouterr().out
    assert "legacy-only: old" in out
    assert "unreadable:  bad" in out


@pytest.mark.anyio
async def test_requires_configuration(audit):
    assert await audit._audit({}) == 2
