import logging
import os
import sys
from dataclasses import dataclass


class ConfigLoadError(Exception):
    pass


def env_verbose() -> bool:
    return os.getenv("GIT_REMOTE_GCS_VERBOSE", "0") == "1"


def resolve_lock_ttl(explicit: int | None) -> int:
    """Resolve effective lock TTL: positive CLI flag when passed, else GIT_REMOTE_GCS_LOCK_TTL (or 60)."""
    if explicit is not None:
        if explicit <= 0:
            raise ConfigLoadError(f"--lock-ttl must be positive, got {explicit}")
        return explicit
    return Config.from_env().lock_ttl


@dataclass(frozen=True)
class Config:
    verbose: bool
    lock_ttl: int
    max_chain: int = 20  # auto-compaction delta-count threshold; 0 disables auto (spec §8)

    @classmethod
    def from_env(cls) -> "Config":
        raw_ttl = os.getenv("GIT_REMOTE_GCS_LOCK_TTL", "60")
        try:
            lock_ttl = int(raw_ttl)
        except ValueError as ex:
            raise ConfigLoadError(f"GIT_REMOTE_GCS_LOCK_TTL must be an integer, got '{raw_ttl}'") from ex
        if lock_ttl <= 0:
            raise ConfigLoadError(f"GIT_REMOTE_GCS_LOCK_TTL must be positive, got {lock_ttl}")
        raw_chain = os.getenv("GIT_REMOTE_GCS_MAX_CHAIN", "20")
        try:
            max_chain = int(raw_chain)
        except ValueError as ex:
            raise ConfigLoadError(f"GIT_REMOTE_GCS_MAX_CHAIN must be an integer, got '{raw_chain}'") from ex
        if max_chain < 0:
            raise ConfigLoadError(f"GIT_REMOTE_GCS_MAX_CHAIN must be zero or positive, got {max_chain}")
        return cls(verbose=env_verbose(), lock_ttl=lock_ttl, max_chain=max_chain)


def init_logging(verbose: bool) -> None:
    # stdout carries the remote-helper protocol, so logs must only ever go to stderr.
    # Called again when git sends "option verbosity"; basicConfig is a no-op then, only the level changes.
    logging.basicConfig(stream=sys.stderr, format="%(name)s %(levelname)s: %(message)s")
    logging.getLogger("git_gcs").setLevel(logging.DEBUG if verbose else logging.WARNING)
