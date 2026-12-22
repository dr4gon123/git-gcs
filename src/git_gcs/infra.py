import logging
import os
import sys
from dataclasses import dataclass


class ConfigLoadError(Exception):
    pass


def env_verbose() -> bool:
    return os.getenv("GIT_REMOTE_GCS_VERBOSE", "0") == "1"


def _parse_int(raw: str, label: str, *, min_value: int) -> int:
    try:
        value = int(raw)
    except ValueError as ex:
        raise ConfigLoadError(f"{label} must be an integer, got '{raw}'") from ex
    if value < min_value:
        if min_value == 1:
            requirement = "positive"
        elif min_value == 0:
            requirement = "zero or positive"
        else:
            requirement = f">= {min_value}"
        raise ConfigLoadError(f"{label} must be {requirement}, got {value}")
    return value


def parse_positive_int(raw: str, label: str) -> int:
    return _parse_int(raw, label, min_value=1)


def _env_int(name: str, default: str, *, min_value: int) -> int:
    return _parse_int(os.getenv(name, default), name, min_value=min_value)


def env_lock_ttl() -> int:
    return _env_int("GIT_REMOTE_GCS_LOCK_TTL", "60", min_value=1)


def resolve_lock_ttl(explicit: int | None) -> int:
    """Resolve effective lock TTL: positive CLI flag when passed, else GIT_REMOTE_GCS_LOCK_TTL (or 60)."""
    if explicit is not None:
        if explicit <= 0:
            raise ConfigLoadError(f"lock TTL must be positive, got {explicit}")
        return explicit
    return env_lock_ttl()


@dataclass(frozen=True)
class Config:
    verbose: bool
    lock_ttl: int
    max_chain: int = 20  # auto-compaction delta-count threshold; 0 disables auto (spec §8)

    @classmethod
    def from_env(cls) -> "Config":
        lock_ttl = env_lock_ttl()
        max_chain = _env_int("GIT_REMOTE_GCS_MAX_CHAIN", "20", min_value=0)
        return cls(verbose=env_verbose(), lock_ttl=lock_ttl, max_chain=max_chain)


def init_logging(verbose: bool) -> None:
    # stdout carries the remote-helper protocol, so logs must only ever go to stderr.
    # Called again when git sends "option verbosity"; basicConfig is a no-op then, only the level changes.
    logging.basicConfig(stream=sys.stderr, format="%(name)s %(levelname)s: %(message)s")
    logging.getLogger("git_gcs").setLevel(logging.DEBUG if verbose else logging.WARNING)
