"""Tests for the read-only legacy client registry (DPE-1635)."""

import json

import pytest

pytest.importorskip("redis")

from synapse_mcp.oauth.client_registry import (
    LEGACY_REDIS_NAMESPACE,
    ClientRegistration,
    FileLegacyClientRegistry,
    RedisLegacyClientRegistry,
    create_legacy_client_registry,
)


class FakeRedis:
    def __init__(self):
        self.data: dict[str, dict[str, str]] = {}
        self.from_url_calls: list[tuple[str, dict]] = []

    def hkeys(self, key: str):
        return list(self.data.get(key, {}).keys())

    def hget(self, key: str, field: str):
        return self.data.get(key, {}).get(field)


@pytest.fixture
def fake_redis(monkeypatch):
    instance = FakeRedis()

    def _from_url(url: str, **kwargs):
        instance.from_url_calls.append((url, kwargs))
        return instance

    monkeypatch.setattr("synapse_mcp.oauth.client_registry.redis.Redis.from_url", _from_url)
    return instance


def _record(client_id: str) -> dict:
    return {
        "client_id": client_id,
        "client_secret": None,
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "grant_types": ["authorization_code", "refresh_token"],
    }


def test_auto_backend_uses_redis_when_redis_url_set(fake_redis):
    registry = create_legacy_client_registry({"REDIS_URL": "redis://localhost/0"})
    assert isinstance(registry, RedisLegacyClientRegistry)


def test_explicit_redis_backend_reads_redis_url_only(fake_redis):
    env = {
        "SYNAPSE_MCP_CLIENT_REGISTRY_BACKEND": "redis",
        "SYNAPSE_MCP_CLIENT_REGISTRY_REDIS_URL": "redis://other/0",
        "REDIS_URL": "redis://localhost/0",
    }
    assert isinstance(create_legacy_client_registry(env), RedisLegacyClientRegistry)
    assert [url for url, _ in fake_redis.from_url_calls] == ["redis://localhost/0"]


def test_redis_registry_fails_fast_on_unreachable_valkey(fake_redis):
    RedisLegacyClientRegistry("redis://localhost/0")
    [(_, kwargs)] = fake_redis.from_url_calls
    assert kwargs["socket_connect_timeout"] == 2
    assert kwargs["socket_timeout"] == 2


def test_file_backend_without_redis(tmp_path):
    path = tmp_path / "client_registry.json"
    registry = create_legacy_client_registry({"SYNAPSE_MCP_CLIENT_REGISTRY_PATH": str(path)})
    assert isinstance(registry, FileLegacyClientRegistry)


def test_state_dir_sets_default_file_location(tmp_path):
    path = tmp_path / "client_registry.json"
    path.write_text(json.dumps({"c1": _record("c1")}))
    registry = create_legacy_client_registry({"SYNAPSE_MCP_STATE_DIR": str(tmp_path)})
    assert registry.list_client_ids() == ["c1"]


def test_redis_registry_reads_records(fake_redis):
    fake_redis.data[LEGACY_REDIS_NAMESPACE] = {
        "b": json.dumps(_record("b")),
        "a": json.dumps(_record("a")),
    }
    registry = RedisLegacyClientRegistry("redis://localhost/0")

    assert registry.list_client_ids() == ["a", "b"]
    loaded = registry.load_one("a")
    assert isinstance(loaded, ClientRegistration)
    assert loaded.client_id == "a"
    assert loaded.grant_types == ["authorization_code", "refresh_token"]
    assert registry.load_one("missing") is None


def test_file_registry_reads_records(tmp_path):
    path = tmp_path / "client_registry.json"
    path.write_text(json.dumps({"x": _record("x")}))
    registry = FileLegacyClientRegistry(path)

    assert registry.list_client_ids() == ["x"]
    assert registry.load_one("x").client_id == "x"
    assert registry.load_one("y") is None


def test_file_registry_missing_file_is_empty(tmp_path):
    registry = FileLegacyClientRegistry(tmp_path / "absent.json")
    assert registry.list_client_ids() == []
    assert registry.load_one("anything") is None


def test_registry_is_read_only():
    """The legacy registry must not expose any write path."""
    for cls in (FileLegacyClientRegistry, RedisLegacyClientRegistry):
        assert not hasattr(cls, "save")
        assert not hasattr(cls, "remove")
