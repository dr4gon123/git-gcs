"""GCS repository store, Ref lock discipline, and structured repository workflows.

Storage layout in GCS:
    <prefix>/HEAD                              - contains the default branch ref
    <prefix>/<ref>/<sha>.bundle                - full bundle (chain root) for a ref, e.g. refs/heads/main
    <prefix>/<ref>/<base>-<sha>.bundle         - delta bundle (chain link), base is its prerequisite
    <prefix>/<ref>/LOCK.lock                   - lock for concurrent push protection
    <prefix>/<ref>/PROTECTED                   - marker for protected branches
"""

import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Literal, Protocol

from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError
from google.cloud import storage

from git_gcs import chain
from git_gcs.chain import SHA_RE, Bundle, ChainHealth, header_mismatch, parse_bundle_header
from git_gcs.local_git import GitError, LocalGit

logger = logging.getLogger(__name__)

BUNDLE_KEY_RE = re.compile(rf"^({SHA_RE.pattern})(?:-({SHA_RE.pattern}))?\.bundle$")
LOCK_NAME = "LOCK.lock"
PROTECTED_NAME = "PROTECTED"
HEADER_CHUNK_BYTES = 8192
MAX_HEADER_BYTES = 1024 * 1024
MAX_METADATA_BYTES = 4096
_MAX_WORKERS = 8
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*[a-z0-9]$")


class RefLockError(Exception):
    pass


class ProtectedRefError(Exception):
    pass


class RefNotFoundError(Exception):
    pass


class StorageError(Exception):
    """Raised when the underlying object store fails."""


class AuthError(StorageError):
    """Raised when authenticating to the underlying object store fails."""


class BlobNotFoundError(StorageError):
    """Raised when downloading a specific blob key that does not exist."""

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(f"blob not found: {key}")


@contextmanager
def _translate_errors() -> Iterator[None]:
    try:
        yield
    except GoogleAuthError as ex:
        raise AuthError(str(ex)) from ex
    except gcs_exceptions.GoogleAPIError as ex:
        raise StorageError(str(ex)) from ex


class BlobLike(Protocol):
    @property
    def name(self) -> str | None: ...

    @property
    def updated(self) -> datetime | None: ...

    @property
    def time_created(self) -> datetime | None: ...

    @property
    def size(self) -> int | None: ...

    @property
    def generation(self) -> int | None: ...

    def upload_from_string(
        self,
        data: bytes | str,
        *,
        content_type: str = "text/plain",
        if_generation_match: int | None = None,
    ) -> None: ...

    def upload_from_filename(self, filename: str) -> None: ...

    def download_as_bytes(self, *, start: int | None = None, end: int | None = None) -> bytes: ...

    def download_to_filename(self, filename: str) -> None: ...

    def delete(self, *, if_generation_match: int | None = None) -> None: ...

    def exists(self) -> bool: ...

    def reload(self) -> None: ...


class BucketLike(Protocol):
    def blob(self, blob_name: str) -> BlobLike: ...

    def list_blobs(self, *, prefix: str | None = None) -> Iterable[BlobLike]: ...


class _ServerClock:
    """Tracks GCS server UTC time from HTTP Date response headers, advancing via monotonic clock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._anchor: tuple[datetime, float] | None = None

    def attach(self, client: object) -> None:
        hooks = getattr(getattr(client, "_http", None), "hooks", None)
        if isinstance(hooks, dict):
            hooks.setdefault("response", []).append(self.observe_response)

    def observe_response(self, response: object, *_args: object, **_kwargs: object) -> None:
        headers = getattr(response, "headers", None)
        raw_date = headers.get("Date") if headers is not None else None
        if not raw_date:
            return
        try:
            server_dt = parsedate_to_datetime(raw_date)
        except (TypeError, ValueError):
            return
        if server_dt.tzinfo is None:
            server_dt = server_dt.replace(tzinfo=UTC)
        with self._lock:
            self._anchor = (server_dt.astimezone(UTC), time.monotonic())

    def now(self) -> datetime:
        with self._lock:
            anchor = self._anchor
        if anchor is None:
            return datetime.now(UTC)
        server_dt, mono = anchor
        return server_dt + timedelta(seconds=time.monotonic() - mono)


def _default_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Repo:
    bucket: BucketLike
    prefix: str
    now: Callable[[], datetime] = field(default=_default_now, compare=False, repr=False)

    @classmethod
    def from_uri(cls, uri: str) -> "Repo":
        bucket, prefix = parse_uri(uri)
        with _translate_errors():
            client = storage.Client()
            clock = _ServerClock()
            clock.attach(client)
            return cls(bucket=client.bucket(bucket), prefix=prefix, now=clock.now)

    def key(self, *parts: str) -> str:
        return "/".join(p for p in (self.prefix, *parts) if p)


@dataclass(frozen=True)
class Lock:
    key: str
    generation: int


@dataclass(frozen=True)
class LockInfo:
    lock: Lock
    age: float
    host: str

    @property
    def key(self) -> str:
        return self.lock.key

    @property
    def generation(self) -> int:
        return self.lock.generation


@dataclass(frozen=True)
class RepoSnapshot:
    """Single-pass listing of a repository's refs/ subtree."""

    bundles: dict[str, list[Bundle]]
    protected: set[str]
    locks: list[LockInfo]


@dataclass(frozen=True)
class RefReport:
    ref: str
    health: ChainHealth
    protected: bool
    heads_count: int
    deep_bad: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DoctorReport:
    head: str | None
    refs: dict[str, str]
    ref_reports: list[RefReport]
    stale_locks: list[LockInfo]


@dataclass(frozen=True)
class RepairResult:
    ref: str
    status: Literal["repaired", "nothing_to_repair", "gap", "lock_lost", "skipped"]
    health: ChainHealth | None = None
    deleted_keys: list[str] = field(default_factory=list)
    reason: str | None = None


@dataclass(frozen=True)
class CompactResult:
    ref: str
    status: Literal[
        "compacted",
        "dry_run",
        "already_compact",
        "no_head",
        "fork",
        "missing_locally",
        "head_moved",
        "lock_lost",
        "skipped",
    ]
    head_sha: str | None = None
    heads_count: int = 0
    deletes: list[Bundle] = field(default_factory=list)
    delete_bytes: int = 0
    reason: str | None = None


def is_valid_bucket_name(bucket: str) -> bool:
    """Validate a bucket name against Google Cloud Storage bucket naming requirements."""
    if not _BUCKET_RE.fullmatch(bucket):
        return False
    max_len = 222 if "." in bucket else 63
    if not (3 <= len(bucket) <= max_len):
        return False
    if "." in bucket and any(not (1 <= len(part) <= 63) for part in bucket.split(".")):
        return False
    if bucket.startswith("goog") or "google" in bucket:
        return False
    try:
        ipaddress.IPv4Address(bucket)
    except ValueError:
        return True
    return False


def parse_uri(uri: str) -> tuple[str, str]:
    if not uri or any(
        ord(c) < 0x20 or ord(c) == 0x7F or (c.isspace() and c != " ") or c in "\"'" for c in uri
    ):
        raise ValueError(f"invalid GCS URI: {uri!r}")
    match = re.fullmatch(r"gcs://([^/]+)(?:/(.+))?", uri.rstrip("/"))
    if not match:
        raise ValueError(f"invalid GCS URI: {uri}")
    bucket, prefix = match.group(1), match.group(2) or ""
    if not is_valid_bucket_name(bucket):
        raise ValueError(f"invalid GCS bucket in URI: {uri}")
    if prefix and any(part in {"", ".", ".."} for part in prefix.split("/")):
        raise ValueError(f"invalid GCS prefix in URI: {uri}")
    return bucket, prefix


def is_valid_ref(ref: str) -> bool:
    """Subset of git check-ref-format rules, enough to reject anything git or our layout would trip on."""
    if not ref.startswith("refs/") or ref.endswith(("/", ".", ".lock")):
        return False
    if any(ord(c) < 0x20 or c in " ~^:?*[\\\x7f" for c in ref) or ".." in ref or "@{" in ref or "//" in ref:
        return False
    return not any(part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))


def is_nested(a: str, b: str) -> bool:
    return a.startswith(b + "/") or b.startswith(a + "/")


def _rel(repo: Repo, key: str) -> str:
    return key[len(repo.prefix) + 1 :] if repo.prefix else key


def _iter_ref_entries(repo: Repo, prefix: str) -> Iterator[tuple[BlobLike, str, str]]:
    with _translate_errors():
        blobs = iter(repo.bucket.list_blobs(prefix=prefix))
    while True:
        with _translate_errors():
            try:
                blob = next(blobs)
            except StopIteration:
                return
        if not blob.name:
            continue
        ref, _, filename = _rel(repo, blob.name).rpartition("/")
        if is_valid_ref(ref):
            yield blob, ref, filename


def _bundle_from_entry(ref: str, filename: str, blob: BlobLike) -> Bundle | None:
    if not blob.name or blob.updated is None:
        return None
    match = BUNDLE_KEY_RE.fullmatch(filename)
    if not match:
        return None
    base = match.group(1) if match.group(2) else None
    return Bundle(
        ref=ref,
        sha=match.group(2) or match.group(1),
        kind="delta" if base else "full",
        base=base,
        key=blob.name,
        updated=blob.updated,
        size=blob.size or 0,
    )


def _age(repo: Repo, created: datetime) -> float:
    # Both server clock (from GCS HTTP Date headers) and time_created originate from GCS,
    # eliminating client clock skew when evaluating lock staleness.
    return (repo.now() - created).total_seconds()


def _parse_lock_info(repo: Repo, blob: BlobLike) -> LockInfo | None:
    """Read lock metadata; returns None if the lock vanished mid-read (avoids ghost LockInfo)."""
    if not blob.name or blob.generation is None or blob.time_created is None:
        return None
    if blob.size == 0:
        host = "unknown"
    else:
        with _translate_errors():
            try:
                raw = blob.download_as_bytes(start=0, end=MAX_METADATA_BYTES - 1)
            except gcs_exceptions.NotFound:
                return None
            except gcs_exceptions.RequestRangeNotSatisfiable:
                host = "unknown"
            else:
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    host = payload.get("host", "unknown") if isinstance(payload, dict) else "unknown"
                except (ValueError, UnicodeDecodeError):
                    host = "unknown"
    return LockInfo(
        lock=Lock(key=blob.name, generation=blob.generation),
        age=_age(repo, blob.time_created),
        host=host,
    )


def snapshot_repo(repo: Repo) -> RepoSnapshot:
    """Single-pass scan of `refs/` collecting bundles, protected markers, and locks."""
    bundles: dict[str, list[Bundle]] = {}
    protected: set[str] = set()
    locks: list[LockInfo] = []
    for blob, ref, filename in _iter_ref_entries(repo, repo.key("refs/")):
        if filename == PROTECTED_NAME:
            protected.add(ref)
        elif filename == LOCK_NAME:
            if (info := _parse_lock_info(repo, blob)) is not None:
                locks.append(info)
        elif (bundle := _bundle_from_entry(ref, filename, blob)) is not None:
            bundles.setdefault(bundle.ref, []).append(bundle)
    return RepoSnapshot(bundles=bundles, protected=protected, locks=locks)


def list_all_bundles(repo: Repo) -> dict[str, list[Bundle]]:
    bundles: dict[str, list[Bundle]] = {}
    for blob, ref, filename in _iter_ref_entries(repo, repo.key("refs/")):
        if (bundle := _bundle_from_entry(ref, filename, blob)) is not None:
            bundles.setdefault(bundle.ref, []).append(bundle)
    return bundles


def list_ref_bundles(repo: Repo, ref: str) -> list[Bundle]:
    # The listing prefix also matches nested refs (refs/heads/foo/bar for refs/heads/foo), keep only our own.
    return [
        bundle
        for blob, entry_ref, filename in _iter_ref_entries(repo, repo.key(ref) + "/")
        if entry_ref == ref and (bundle := _bundle_from_entry(entry_ref, filename, blob)) is not None
    ]


def list_refs(repo: Repo) -> dict[str, str]:
    return chain.head_refs(list_all_bundles(repo))


def get_head(repo: Repo) -> str | None:
    with _translate_errors():
        try:
            raw = repo.bucket.blob(repo.key("HEAD")).download_as_bytes(start=0, end=MAX_METADATA_BYTES - 1)
        except gcs_exceptions.NotFound:
            return None
        except gcs_exceptions.RequestRangeNotSatisfiable:
            return ""
    return raw.decode("utf-8", errors="replace").strip()


def set_head(repo: Repo, ref: str) -> None:
    with _translate_errors():
        repo.bucket.blob(repo.key("HEAD")).upload_from_string(ref, content_type="text/plain")
    logger.debug("set HEAD -> %s", ref)


def ensure_head(repo: Repo, ref: str) -> None:
    """Atomically create HEAD pointing to `ref` only if HEAD does not already exist."""
    with _translate_errors():
        try:
            repo.bucket.blob(repo.key("HEAD")).upload_from_string(
                ref, content_type="text/plain", if_generation_match=0
            )
        except gcs_exceptions.PreconditionFailed:
            return
    logger.debug("initialized HEAD -> %s", ref)


def clear_head_locked(repo: Repo, lock: Lock, ref: str) -> None:
    """Delete HEAD if it points to `ref`, guarding lock ownership and HEAD generation."""
    if not holds_lock(repo, lock):
        raise RefLockError(f"lock expired before clearing HEAD for {ref}")
    blob = repo.bucket.blob(repo.key("HEAD"))
    with _translate_errors():
        try:
            blob.reload()
            if blob.generation is None:
                return
            raw = blob.download_as_bytes(start=0, end=MAX_METADATA_BYTES - 1)
        except (gcs_exceptions.NotFound, gcs_exceptions.RequestRangeNotSatisfiable):
            return
        if raw.decode("utf-8", errors="replace").strip() != ref:
            return
        try:
            blob.delete(if_generation_match=blob.generation)
        except (gcs_exceptions.NotFound, gcs_exceptions.PreconditionFailed):
            return
    logger.debug("cleared HEAD (was %s)", ref)


def upload_bundle(repo: Repo, ref: str, sha: str, local_path: Path, base: str | None = None) -> str:
    key = repo.key(ref, f"{base}-{sha}.bundle" if base else f"{sha}.bundle")
    with _translate_errors():
        repo.bucket.blob(key).upload_from_filename(str(local_path))
    logger.debug("uploaded bundle %s", key)
    return key


def download_blob(repo: Repo, key: str, local_path: Path) -> None:
    """Download by exact key — delta links carry their base in the key (<base>-<tip>.bundle)."""
    with _translate_errors():
        try:
            repo.bucket.blob(key).download_to_filename(str(local_path))
        except gcs_exceptions.NotFound as ex:
            raise BlobNotFoundError(key) from ex
    logger.debug("downloaded %s", key)


def _run_bounded[T, R](fn: Callable[[T], R], items: Sequence[T]) -> list[R]:
    if len(items) <= 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(items))) as pool:
        return list(pool.map(fn, items))


def download_blobs(repo: Repo, items: Sequence[tuple[str, Path]]) -> None:
    """Download `(key, local_path)` pairs using a bounded thread pool when multiple blobs are needed."""
    _run_bounded(lambda item: download_blob(repo, item[0], item[1]), items)


def delete_blob(repo: Repo, key: str) -> None:
    with _translate_errors(), suppress(gcs_exceptions.NotFound):
        repo.bucket.blob(key).delete()
    logger.debug("deleted %s", key)


def delete_blobs(repo: Repo, keys: Sequence[str]) -> None:
    """Delete multiple blob keys using a bounded thread pool."""
    _run_bounded(lambda k: delete_blob(repo, k), keys)


def delete_blobs_locked(repo: Repo, lock: Lock, keys: Sequence[str]) -> None:
    """Delete `keys` only if `lock` is still held."""
    if not keys:
        return
    if not holds_lock(repo, lock):
        raise RefLockError(f"lock expired before deleting blobs under {lock.key}")
    delete_blobs(repo, keys)


def replace_bundles_locked(
    repo: Repo,
    lock: Lock,
    ref: str,
    sha: str,
    local_path: Path,
    old_keys: Sequence[str],
    *,
    base: str | None = None,
) -> str:
    """Upload a bundle and delete superseded keys only if `lock` is still held."""
    new_key = upload_bundle(repo, ref, sha, local_path, base=base)
    if not holds_lock(repo, lock):
        raise RefLockError(f"lock expired during upload of {ref}, keeping old bundles")
    delete_blobs(repo, [k for k in old_keys if k != new_key])
    return new_key


def _has_header_terminator(chunk: bytes) -> bool:
    return b"\n\n" in chunk or b"\r\n\r\n" in chunk


def read_bundle_header(repo: Repo, key: str) -> tuple[list[str], list[str]]:
    """Read (prerequisite shas, ref shas) from a bundle's header using bounded range reads.

    Starts with an 8 KB range read and only expands up to MAX_HEADER_BYTES if the blank
    header-terminator line is not present in the initial chunk (e.g. a bundle listing hundreds
    of refs). Raises ValueError if the bundle is empty or if no header terminator is found
    within MAX_HEADER_BYTES.
    """
    blob = repo.bucket.blob(key)
    with _translate_errors():
        try:
            chunk = blob.download_as_bytes(start=0, end=HEADER_CHUNK_BYTES - 1)
            if len(chunk) >= HEADER_CHUNK_BYTES and not _has_header_terminator(chunk):
                chunk = blob.download_as_bytes(start=0, end=MAX_HEADER_BYTES - 1)
        except gcs_exceptions.RequestRangeNotSatisfiable as ex:
            raise ValueError("bundle is empty") from ex
    if len(chunk) >= MAX_HEADER_BYTES and not _has_header_terminator(chunk):
        raise ValueError(f"bundle header exceeds {MAX_HEADER_BYTES} bytes without terminator")
    return parse_bundle_header(chunk)


def delete_ref_guarded(repo: Repo, ref: str, lock_ttl: int, *, require_exists: bool = False) -> None:
    """Delete a ref under its Ref lock, enforcing Protected ref and lock-ownership checks."""
    with ref_lock(repo, ref, lock_ttl) as lock:
        if is_protected(repo, ref):
            raise ProtectedRefError(f"ref '{ref}' is protected")
        bundles = list_ref_bundles(repo, ref)
        if require_exists and not bundles:
            raise RefNotFoundError(f"ref '{ref}' not found on remote")
        delete_blobs_locked(repo, lock, [b.key for b in bundles])
        clear_head_locked(repo, lock, ref)
    logger.debug("deleted ref %s", ref)


def _create_lock_blob(blob: BlobLike, key: str, payload: str) -> Lock:
    blob.upload_from_string(payload, content_type="application/json", if_generation_match=0)
    if blob.generation is None:
        raise RefLockError(f"GCS returned no generation for lock {key}")
    return Lock(key=key, generation=blob.generation)


def acquire_lock(repo: Repo, ref: str, ttl: int) -> Lock | None:
    key = repo.key(ref, LOCK_NAME)
    blob = repo.bucket.blob(key)
    payload = json.dumps(
        {"pid": os.getpid(), "host": os.getenv("COMPUTERNAME", os.getenv("HOSTNAME", "unknown"))}
    )

    with _translate_errors():
        try:
            return _create_lock_blob(blob, key, payload)
        except gcs_exceptions.PreconditionFailed:
            pass

        try:
            blob.reload()
        except gcs_exceptions.NotFound:
            return None
        if blob.time_created is None:
            return None
        age = _age(repo, blob.time_created)
        if age <= ttl:
            logger.debug("lock %s is fresh (%.0fs)", key, age)
            return None

        logger.debug("replacing stale lock %s (%.0fs)", key, age)
        try:
            blob.delete(if_generation_match=blob.generation)
            return _create_lock_blob(blob, key, payload)
        except (gcs_exceptions.PreconditionFailed, gcs_exceptions.NotFound):
            logger.debug("another client acquired lock %s first", key)
            return None


def holds_lock(repo: Repo, lock: Lock) -> bool:
    blob = repo.bucket.blob(lock.key)
    with _translate_errors():
        try:
            blob.reload()
        except gcs_exceptions.NotFound:
            return False
    return blob.generation == lock.generation


def _delete_lock_blob(repo: Repo, lock: Lock, *, swallow_api_errors: bool) -> bool:
    with _translate_errors():
        try:
            repo.bucket.blob(lock.key).delete(if_generation_match=lock.generation)
            return True
        except (gcs_exceptions.NotFound, gcs_exceptions.PreconditionFailed):
            if swallow_api_errors:
                logger.warning("lock %s was lost before release", lock.key)
            return False
        except gcs_exceptions.GoogleAPIError as ex:
            if not swallow_api_errors:
                raise
            logger.warning("failed to release lock %s: %s", lock.key, ex)
            return False


def release_lock(repo: Repo, lock: Lock) -> None:
    # If our lock expired and someone else took over, the generation check keeps us from deleting theirs.
    # Swallow any storage/auth error so a transient unlock failure never masks the primary operation's outcome.
    try:
        _delete_lock_blob(repo, lock, swallow_api_errors=True)
    except AuthError as ex:
        logger.warning("failed to release lock %s: %s", lock.key, ex)


@contextmanager
def ref_lock(repo: Repo, ref: str, ttl: int) -> Iterator[Lock]:
    lock = acquire_lock(repo, ref, ttl)
    if lock is None:
        raise RefLockError(f"failed to acquire ref lock at {repo.key(ref, LOCK_NAME)}")
    try:
        yield lock
    finally:
        release_lock(repo, lock)


def delete_lock(repo: Repo, lock: LockInfo) -> bool:
    return _delete_lock_blob(repo, lock.lock, swallow_api_errors=False)


def is_protected(repo: Repo, ref: str) -> bool:
    with _translate_errors():
        return repo.bucket.blob(repo.key(ref, PROTECTED_NAME)).exists()


def protect_ref(repo: Repo, ref: str) -> None:
    with _translate_errors():
        repo.bucket.blob(repo.key(ref, PROTECTED_NAME)).upload_from_string("", content_type="text/plain")


def unprotect_ref(repo: Repo, ref: str) -> None:
    delete_blob(repo, repo.key(ref, PROTECTED_NAME))


def _check_bundle_header(repo: Repo, bundle: Bundle) -> str | None:
    try:
        prereqs, ref_shas = read_bundle_header(repo, bundle.key)
    except AuthError:
        raise
    except (StorageError, ValueError) as ex:
        return f"unreadable ({ex})"
    return header_mismatch(bundle, prereqs, ref_shas)


def deep_check_bundles(
    repo: Repo,
    bundles: Sequence[Bundle],
    *,
    cached: dict[tuple[str, datetime], str | None] | None = None,
) -> dict[str, str]:
    """Return key -> mismatch reason for every bundle whose header contradicts its key."""
    bad: dict[str, str] = {}
    to_check: list[Bundle] = []
    for bundle in bundles:
        cache_key = (bundle.key, bundle.updated)
        if cached is not None and cache_key in cached:
            reason = cached[cache_key]
            if reason is not None:
                bad[bundle.key] = reason
        else:
            to_check.append(bundle)
    results = _run_bounded(lambda bundle: _check_bundle_header(repo, bundle), to_check)
    for bundle, reason in zip(to_check, results, strict=True):
        if cached is not None:
            cached[(bundle.key, bundle.updated)] = reason
        if reason is not None:
            bad[bundle.key] = reason
    return bad


def inspect_repo(repo: Repo, lock_ttl: int, *, deep: bool = False) -> DoctorReport:
    """Single-pass repository inspection for `git-gcs doctor`."""
    snapshot = snapshot_repo(repo)
    refs = chain.head_refs(snapshot.bundles)
    head = get_head(repo)
    ref_reports: list[RefReport] = []
    for ref, bundles in sorted(snapshot.bundles.items()):
        bad = deep_check_bundles(repo, bundles) if deep else {}
        health = chain.chain_health(bundles, bad)
        heads_count = len({b.sha for b in chain.head_bundles(bundles)})
        ref_reports.append(
            RefReport(
                ref=ref,
                health=health,
                protected=ref in snapshot.protected,
                heads_count=heads_count,
                deep_bad=bad,
            )
        )
    stale_locks = [lock for lock in snapshot.locks if lock.age > lock_ttl]
    return DoctorReport(head=head, refs=refs, ref_reports=ref_reports, stale_locks=stale_locks)


def repair_ref(repo: Repo, ref: str, lock_ttl: int, *, deep: bool = False) -> RepairResult:
    """Repair one ref to one healthy minimal chain under its Ref lock."""
    try:
        with ref_lock(repo, ref, lock_ttl) as lock:
            fresh = list_ref_bundles(repo, ref)
            bad = deep_check_bundles(repo, fresh) if deep else {}
            health = chain.chain_health(fresh, bad)
            deleted_keys = [b.key for b in health.extra]
            if deleted_keys and not holds_lock(repo, lock):
                return RepairResult(ref=ref, status="lock_lost", health=health)
            if deleted_keys:
                delete_blobs(repo, deleted_keys)
            if health.state == "healthy":
                return RepairResult(ref=ref, status="nothing_to_repair", health=health)
            if health.state == "gap":
                return RepairResult(ref=ref, status="gap", health=health, deleted_keys=deleted_keys)
            return RepairResult(ref=ref, status="repaired", health=health, deleted_keys=deleted_keys)
    except RefLockError as ex:
        return RepairResult(ref=ref, status="skipped", reason=str(ex))


def _apply_compaction(repo: Repo, ref: str, head_sha: str, bundle_path: Path, lock_ttl: int) -> CompactResult:
    with ref_lock(repo, ref, lock_ttl) as lock:
        fresh = list_ref_bundles(repo, ref)
        fresh_head = chain.pick_head(fresh)
        if fresh_head is None or fresh_head.sha != head_sha:
            now = fresh_head.sha[:12] if fresh_head else "(none)"
            return CompactResult(ref=ref, status="head_moved", head_sha=head_sha, reason=now)
        deletes = chain.compaction_deletes(fresh, head_sha)
        if not deletes:
            return CompactResult(ref=ref, status="already_compact", head_sha=head_sha)
        upload_bundle(repo, ref, head_sha, bundle_path)
        if not holds_lock(repo, lock):
            return CompactResult(ref=ref, status="lock_lost", head_sha=head_sha)
        delete_blobs(repo, [b.key for b in deletes])
        return CompactResult(
            ref=ref,
            status="compacted",
            head_sha=head_sha,
            deletes=deletes,
            delete_bytes=sum(b.size for b in deletes),
        )


def compact_ref(
    repo: Repo,
    ref: str,
    bundles: list[Bundle],
    git_repo: LocalGit,
    lock_ttl: int,
    *,
    dry_run: bool = False,
) -> CompactResult:
    """Collapse one ref's chain into a single full bundle of its head; never moves a head."""
    plan = chain.plan_compaction(bundles)
    if plan.status != "compact":
        return CompactResult(
            ref=ref,
            status=plan.status,
            head_sha=plan.head.sha if plan.head else None,
            heads_count=plan.heads_count if plan.status == "fork" else 0,
        )
    if plan.head is None:
        return CompactResult(ref=ref, status="no_head")
    head = plan.head
    if not git_repo.has_object(head.sha):
        return CompactResult(ref=ref, status="missing_locally", head_sha=head.sha)
    if dry_run:
        return CompactResult(
            ref=ref,
            status="dry_run",
            head_sha=head.sha,
            deletes=plan.deletes,
            delete_bytes=plan.delete_bytes,
        )

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = git_repo.create_full_bundle(head.sha, Path(tmpdir) / f"{head.sha}.bundle")
            return _apply_compaction(repo, ref, head.sha, path, lock_ttl)
    except (RefLockError, GitError) as ex:
        return CompactResult(ref=ref, status="skipped", head_sha=head.sha, reason=str(ex))


def compact_repo(
    repo: Repo,
    git_repo: LocalGit,
    lock_ttl: int,
    *,
    dry_run: bool = False,
) -> list[CompactResult]:
    """Collapse every ref's chain into one full bundle of its head."""
    listing = list_all_bundles(repo)
    return [
        compact_ref(repo, ref, bundles, git_repo, lock_ttl, dry_run=dry_run)
        for ref, bundles in sorted(listing.items())
    ]
