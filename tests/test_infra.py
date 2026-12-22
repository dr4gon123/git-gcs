import pytest

from git_gcs.infra import (
    Config,
    ConfigLoadError,
    env_lock_ttl,
    env_verbose,
    parse_positive_int,
    resolve_lock_ttl,
)


def test_env_verbose(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GIT_REMOTE_GCS_VERBOSE", raising=False)
    assert env_verbose() is False
    monkeypatch.setenv("GIT_REMOTE_GCS_VERBOSE", "0")
    assert env_verbose() is False
    monkeypatch.setenv("GIT_REMOTE_GCS_VERBOSE", "1")
    assert env_verbose() is True


def test_parse_positive_int_valid():
    assert parse_positive_int("1", "--lock-ttl") == 1
    assert parse_positive_int("60", "--lock-ttl") == 60


@pytest.mark.parametrize(
    ("raw", "match"),
    [("abc", "must be an integer"), ("0", "must be positive"), ("-5", "must be positive")],
)
def test_parse_positive_int_rejects_invalid(raw: str, match: str):
    with pytest.raises(ConfigLoadError, match=f"--lock-ttl {match}"):
        parse_positive_int(raw, "--lock-ttl")


def test_max_chain_defaults_to_20(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GIT_REMOTE_GCS_MAX_CHAIN", raising=False)
    assert Config.from_env().max_chain == 20


def test_max_chain_parses_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "5")
    assert Config.from_env().max_chain == 5


def test_max_chain_zero_disables_auto_compaction(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "0")
    assert Config.from_env().max_chain == 0


def test_max_chain_rejects_negative(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "-1")
    with pytest.raises(ConfigLoadError, match="GIT_REMOTE_GCS_MAX_CHAIN"):
        Config.from_env()


def test_max_chain_rejects_non_integer(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "many")
    with pytest.raises(ConfigLoadError, match="must be an integer"):
        Config.from_env()


def test_env_lock_ttl_defaults_to_60(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GIT_REMOTE_GCS_LOCK_TTL", raising=False)
    assert env_lock_ttl() == 60


@pytest.mark.parametrize(
    ("raw", "match"),
    [("bad", "must be an integer"), ("0", "must be positive"), ("-5", "must be positive")],
)
def test_lock_ttl_env_rejects_invalid(monkeypatch: pytest.MonkeyPatch, raw: str, match: str):
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", raw)
    with pytest.raises(ConfigLoadError, match=f"GIT_REMOTE_GCS_LOCK_TTL {match}"):
        env_lock_ttl()
    with pytest.raises(ConfigLoadError, match=f"GIT_REMOTE_GCS_LOCK_TTL {match}"):
        Config.from_env()
    with pytest.raises(ConfigLoadError, match=f"GIT_REMOTE_GCS_LOCK_TTL {match}"):
        resolve_lock_ttl(None)


def test_resolve_lock_ttl_honors_env_and_rejects_non_positive(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", "120")
    assert resolve_lock_ttl(None) == 120
    assert resolve_lock_ttl(30) == 30
    with pytest.raises(ConfigLoadError, match="lock TTL must be positive"):
        resolve_lock_ttl(0)
    with pytest.raises(ConfigLoadError, match="lock TTL must be positive"):
        resolve_lock_ttl(-5)


def test_resolve_lock_ttl_ignores_invalid_max_chain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "bad")
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", "90")
    assert resolve_lock_ttl(None) == 90
