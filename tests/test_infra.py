# pyright: basic

import pytest

from git_gcs.infra import Config, ConfigLoadError, resolve_lock_ttl


def test_max_chain_defaults_to_20(monkeypatch):
    monkeypatch.delenv("GIT_REMOTE_GCS_MAX_CHAIN", raising=False)
    assert Config.from_env().max_chain == 20


def test_max_chain_parses_env(monkeypatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "5")
    assert Config.from_env().max_chain == 5


def test_max_chain_zero_disables_auto_compaction(monkeypatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "0")
    assert Config.from_env().max_chain == 0


def test_max_chain_rejects_negative(monkeypatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "-1")
    with pytest.raises(ConfigLoadError, match="GIT_REMOTE_GCS_MAX_CHAIN"):
        Config.from_env()


def test_max_chain_rejects_non_integer(monkeypatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "many")
    with pytest.raises(ConfigLoadError, match="must be an integer"):
        Config.from_env()


def test_resolve_lock_ttl_honors_env_and_rejects_non_positive(monkeypatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", "120")
    assert resolve_lock_ttl(None) == 120
    assert resolve_lock_ttl(30) == 30
    with pytest.raises(ConfigLoadError, match="must be positive"):
        resolve_lock_ttl(0)
    with pytest.raises(ConfigLoadError, match="must be positive"):
        resolve_lock_ttl(-5)
