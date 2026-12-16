"""GCS repository store, Ref lock discipline, and structured repository workflows.

Storage layout in GCS:
    <prefix>/HEAD                              - contains the default branch ref
    <prefix>/<ref>/<sha>.bundle                - full bundle (chain root) for a ref, e.g. refs/heads/main
    <prefix>/<ref>/<base>-<sha>.bundle         - delta bundle (chain link), base is its prerequisite
    <prefix>/<ref>/LOCK.lock                   - lock for concurrent push protection
    <prefix>/<ref>/PROTECTED                   - marker for protected branches
"""

import json
import logging
import os
import re
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

from google.api_core import exceptions as gcs_exceptions
from google.cloud import storage

from git_gcs import chain
from git_gcs.chain import Bundle, ChainHealth
from git_gcs.local_git import GitError, LocalGit, header_mismatch, parse_bundle_header

logger = logging.getLogger(__name__)

SHA_RE = re.compile(r"[0-9a-f]{40}")
BUNDLE_KEY_RE = re.compile(r"^([0-9a-f]{40})(?:-([0-9a-f]{40}))?\.bundle$")
LOCK_NAME = "LOCK.lock"
PROTECTED_NAME = "PROTECTED"
HEADER_CHUNK_BYTES = 8192
_MAX_WORKERS = 8


class RefLockError(Exception):
    pass


class ProtectedRefError(Exception):
    pass


class RefNotFoundError(Exception):
    pass


class BlobDownloadError(Exception):
    """Raised when downloading a specific blob key fails."""

    def __init__(self, key: str, cause: gcs_exceptions.GoogleAPIError) -> None:
        self.key = key
        self.cause = cause
        super().__init__(f"failed to download {key}: {cause}")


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

    def download_as_text(self) -> str: ...

    def download_as_bytes(self, *, start: int | None = None, end: int | None = None) -> bytes: ...

    def download_to_filename(self, filename: str) -> None: ...

    def delete(self, *, if_generation_match: int | None = None) -> None: ...

    def exists(self) -> bool: ...

    def reload(self) -> None: ...


class BucketLike(Protocol):
    def blob(self, blob_name: str) -> BlobLike: ...

    def list_blobs(self, *, prefix: str | None = None) -> Iterable[BlobLike]: ...


@dataclass(frozen=True)
class Repo:
    bucket: BucketLike
    prefix: str

    @classmethod
    def from_uri(cls, uri: str) -> "Repo":
        bucket, prefix = parse_uri(uri)
        return cls(bucket=storage.Client().bucket(bucket), prefix=prefix)

    def key(self, *parts: str) -> str:
        return "/".join(p for p in (self.prefix, *parts) if p)


@dataclass(frozen=True)
class Lock:
    key: str
    generation: int


@dataclass(frozen=True)
class LockInfo:
    key: str
    generation: int
    age: float
    host: str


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


def parse_uri(uri: str) -> tuple[str, str]:
    if not uri or any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() or c in "\"'" for c in uri):
        raise ValueError(f"invalid GCS URI: {uri!r}")
    match = re.fullmatch(r"gcs://([^/]+)(?:/(.+))?", uri.rstrip("/"))
    if not match:
        raise ValueError(f"invalid GCS URI: {uri}")
    bucket, prefix = match.group(1), match.group(2) or ""
    if bucket in {".", ".."} or ".." in bucket:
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


def _parse_bundle(repo: Repo, blob: BlobLike) -> Bundle | None:
    if not blob.name or blob.updated is None:
        return None
    ref, _, filename = _rel(repo, blob.name).rpartition("/")
    match = BUNDLE_KEY_RE.fullmatch(filename) if is_valid_ref(ref) else None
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


def _age(created: datetime) -> float:
    # time_created is assigned by GCS, so only the local clock can skew this, not the lock holder's clock
    return (datetime.now(UTC) - created).total_seconds()


def _parse_lock_info(blob: BlobLike) -> LockInfo | None:
    """Read lock metadata; returns None if the lock vanished mid-read (avoids ghost LockInfo)."""
    if not blob.name or blob.generation is None or blob.time_created is None:
        return None
    try:
        payload = json.loads(blob.download_as_text())
        host = payload.get("host", "unknown") if isinstance(payload, dict) else "unknown"
    except gcs_exceptions.NotFound:
        return None
    except ValueError:
        host = "unknown"
    return LockInfo(key=blob.name, generation=blob.generation, age=_age(blob.time_created), host=host)


def snapshot_repo(repo: Repo) -> RepoSnapshot:
    """Single-pass scan of `refs/` collecting bundles, protected markers, and locks."""
    bundles: dict[str, list[Bundle]] = {}
    protected: set[str] = set()
    locks: list[LockInfo] = []
    for blob in repo.bucket.list_blobs(prefix=repo.key("refs/")):
        if not blob.name:
            continue
        rel = _rel(repo, blob.name)
        ref, _, filename = rel.rpartition("/")
        if filename == PROTECTED_NAME and is_valid_ref(ref):
            protected.add(ref)
        elif filename == LOCK_NAME and is_valid_ref(ref):
            if (info := _parse_lock_info(blob)) is not None:
                locks.append(info)
        elif (bundle := _parse_bundle(repo, blob)) is not None:
            bundles.setdefault(bundle.ref, []).append(bundle)
    return RepoSnapshot(bundles=bundles, protected=protected, locks=locks)


def list_all_bundles(repo: Repo) -> dict[str, list[Bundle]]:
    bundles: dict[str, list[Bundle]] = {}
    for blob in repo.bucket.list_blobs(prefix=repo.key("refs/")):
        if (bundle := _parse_bundle(repo, blob)) is not None:
            bundles.setdefault(bundle.ref, []).append(bundle)
    return bundles


def list_ref_bundles(repo: Repo, ref: str) -> list[Bundle]:
    # The listing prefix also matches nested refs (refs/heads/foo/bar for refs/heads/foo), keep only our own.
    blobs = repo.bucket.list_blobs(prefix=repo.key(ref) + "/")
    return [b for blob in blobs if (b := _parse_bundle(repo, blob)) is not None and b.ref == ref]


def list_refs(repo: Repo) -> dict[str, str]:
    return chain.head_refs(list_all_bundles(repo))


def get_head(repo: Repo) -> str | None:
    try:
        return repo.bucket.blob(repo.key("HEAD")).download_as_text().strip()
    except gcs_exceptions.NotFound:
        return None


def set_head(repo: Repo, ref: str) -> None:
    repo.bucket.blob(repo.key("HEAD")).upload_from_string(ref, content_type="text/plain")
    logger.debug("set HEAD -> %s", ref)


def upload_bundle(repo: Repo, ref: str, sha: str, local_path: Path, base: str | None = None) -> str:
    key = repo.key(ref, f"{base}-{sha}.bundle" if base else f"{sha}.bundle")
    repo.bucket.blob(key).upload_from_filename(str(local_path))
    logger.debug("uploaded bundle %s", key)
    return key


def download_blob(repo: Repo, key: str, local_path: Path) -> None:
    """Download by exact key — delta links carry their base in the key (<base>-<tip>.bundle)."""
    repo.bucket.blob(key).download_to_filename(str(local_path))
    logger.debug("downloaded %s", key)


def download_blobs(repo: Repo, items: Sequence[tuple[str, Path]]) -> None:
    """Download `(key, local_path)` pairs using a bounded thread pool when multiple blobs are needed."""

    def _one(item: tuple[str, Path]) -> None:
        key, path = item
        try:
            download_blob(repo, key, path)
        except gcs_exceptions.GoogleAPIError as ex:
            raise BlobDownloadError(key, ex) from ex

    if len(items) <= 1:
        for item in items:
            _one(item)
        return
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(items))) as pool:
        for _ in pool.map(_one, items):
            pass


def delete_blob(repo: Repo, key: str) -> None:
    with suppress(gcs_exceptions.NotFound):
        repo.bucket.blob(key).delete()
    logger.debug("deleted %s", key)


def delete_blobs(repo: Repo, keys: Sequence[str]) -> None:
    """Delete multiple blob keys using a bounded thread pool."""
    if len(keys) <= 1:
        for key in keys:
            delete_blob(repo, key)
        return
    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(keys))) as pool:
        for _ in pool.map(lambda k: delete_blob(repo, k), keys):
            pass


def read_bundle_header(repo: Repo, key: str) -> tuple[list[str], list[str]]:
    """Read (prerequisite shas, ref shas) from a bundle's header using an 8 KB range read.

    Only falls back to a full object read if the blank header-terminator line is not present in
    the initial chunk (e.g. a bundle listing hundreds of refs).
    """
    blob = repo.bucket.blob(key)
    chunk = blob.download_as_bytes(start=0, end=HEADER_CHUNK_BYTES - 1)
    if len(chunk) >= HEADER_CHUNK_BYTES and b"\n\n" not in chunk and b"\r\n\r\n" not in chunk:
        chunk = blob.download_as_bytes()
    return parse_bundle_header(chunk)


def delete_ref(repo: Repo, ref: str) -> None:
    delete_blobs(repo, [bundle.key for bundle in list_ref_bundles(repo, ref)])
    if get_head(repo) == ref:
        delete_blob(repo, repo.key("HEAD"))
    logger.debug("deleted ref %s", ref)


def delete_ref_guarded(repo: Repo, ref: str, lock_ttl: int, *, require_exists: bool = False) -> None:
    """Delete a ref under its Ref lock, enforcing Protected ref and lock-ownership checks."""
    with ref_lock(repo, ref, lock_ttl) as lock:
        if is_protected(repo, ref):
            raise ProtectedRefError(f"ref '{ref}' is protected")
        bundles = list_ref_bundles(repo, ref)
        if require_exists and not bundles:
            raise RefNotFoundError(f"ref '{ref}' not found on remote")
        if not holds_lock(repo, lock):
            raise RefLockError(f"lock expired before deleting {ref}")
        delete_blobs(repo, [b.key for b in bundles])
        if get_head(repo) == ref:
            delete_blob(repo, repo.key("HEAD"))
    logger.debug("deleted ref %s", ref)


def acquire_lock(repo: Repo, ref: str, ttl: int) -> Lock | None:
    key = repo.key(ref, LOCK_NAME)
    blob = repo.bucket.blob(key)
    data = json.dumps(
        {"pid": os.getpid(), "host": os.getenv("COMPUTERNAME", os.getenv("HOSTNAME", "unknown"))}
    )

    try:
        blob.upload_from_string(data, content_type="application/json", if_generation_match=0)
        if blob.generation is None:
            raise RefLockError(f"GCS returned no generation for lock {key}")
        return Lock(key=key, generation=blob.generation)
    except gcs_exceptions.PreconditionFailed:
        pass

    try:
        blob.reload()
    except gcs_exceptions.NotFound:
        return None
    if blob.time_created is None:
        return None
    age = _age(blob.time_created)
    if age <= ttl:
        logger.debug("lock %s is fresh (%.0fs)", key, age)
        return None

    logger.debug("replacing stale lock %s (%.0fs)", key, age)
    try:
        blob.delete(if_generation_match=blob.generation)
        blob.upload_from_string(data, content_type="application/json", if_generation_match=0)
    except (gcs_exceptions.PreconditionFailed, gcs_exceptions.NotFound):
        logger.debug("another client acquired lock %s first", key)
        return None
    if blob.generation is None:
        raise RefLockError(f"GCS returned no generation for lock {key}")
    return Lock(key=key, generation=blob.generation)


def holds_lock(repo: Repo, lock: Lock) -> bool:
    blob = repo.bucket.blob(lock.key)
    try:
        blob.reload()
    except gcs_exceptions.NotFound:
        return False
    return blob.generation == lock.generation


def release_lock(repo: Repo, lock: Lock) -> None:
    # If our lock expired and someone else took over, the generation check keeps us from deleting theirs.
    # Swallow any GoogleAPIError so a transient unlock failure never masks the primary operation's outcome.
    try:
        repo.bucket.blob(lock.key).delete(if_generation_match=lock.generation)
    except (gcs_exceptions.NotFound, gcs_exceptions.PreconditionFailed):
        logger.warning("lock %s was lost before release", lock.key)
    except gcs_exceptions.GoogleAPIError as ex:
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


def list_locks(repo: Repo) -> list[LockInfo]:
    locks: list[LockInfo] = []
    for blob in repo.bucket.list_blobs(prefix=repo.key("refs/")):
        if not blob.name or not blob.name.endswith("/" + LOCK_NAME):
            continue
        if (info := _parse_lock_info(blob)) is not None:
            locks.append(info)
    return locks


def delete_lock(repo: Repo, lock: LockInfo) -> bool:
    try:
        repo.bucket.blob(lock.key).delete(if_generation_match=lock.generation)
        return True
    except (gcs_exceptions.NotFound, gcs_exceptions.PreconditionFailed):
        return False


def is_protected(repo: Repo, ref: str) -> bool:
    return repo.bucket.blob(repo.key(ref, PROTECTED_NAME)).exists()


def protect_ref(repo: Repo, ref: str) -> None:
    repo.bucket.blob(repo.key(ref, PROTECTED_NAME)).upload_from_string("", content_type="text/plain")


def unprotect_ref(repo: Repo, ref: str) -> None:
    delete_blob(repo, repo.key(ref, PROTECTED_NAME))


def _check_bundle_header(repo: Repo, bundle: Bundle) -> str | None:
    try:
        prereqs, ref_shas = read_bundle_header(repo, bundle.key)
    except gcs_exceptions.GoogleAPIError as ex:
        return f"unreadable ({ex})"
    return header_mismatch(bundle, prereqs, ref_shas)


def deep_check_bundles(repo: Repo, bundles: Sequence[Bundle]) -> dict[str, str]:
    """Return key -> mismatch reason for every bundle whose header contradicts its key."""
    bad: dict[str, str] = {}
    for bundle in bundles:
        if reason := _check_bundle_header(repo, bundle):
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
            deletes = health.extra
            if deletes and not holds_lock(repo, lock):
                return RepairResult(ref=ref, status="lock_lost", health=health)
            if deletes:
                delete_blobs(repo, [b.key for b in deletes])
            deleted_keys = [b.key for b in deletes]
            if health.state == "healthy":
                return RepairResult(ref=ref, status="nothing_to_repair", health=health)
            if health.state == "gap":
                return RepairResult(ref=ref, status="gap", health=health, deleted_keys=deleted_keys)
            return RepairResult(ref=ref, status="repaired", health=health, deleted_keys=deleted_keys)
    except RefLockError as ex:
        return RepairResult(ref=ref, status="skipped", reason=str(ex))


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
    if plan.status == "no_head":
        return CompactResult(ref=ref, status="no_head")
    if plan.status == "already_compact":
        return CompactResult(ref=ref, status="already_compact", head_sha=plan.head.sha if plan.head else None)
    if plan.status == "fork":
        return CompactResult(
            ref=ref,
            status="fork",
            head_sha=plan.head.sha if plan.head else None,
            heads_count=plan.heads_count,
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
            with ref_lock(repo, ref, lock_ttl) as lock:
                fresh = list_ref_bundles(repo, ref)
                fresh_head = chain.pick_head(fresh)
                if fresh_head is None or fresh_head.sha != head.sha:
                    now = fresh_head.sha[:12] if fresh_head else "(none)"
                    return CompactResult(ref=ref, status="head_moved", head_sha=head.sha, reason=now)
                deletes = chain.compaction_deletes(fresh, head.sha)
                if not deletes:
                    return CompactResult(ref=ref, status="already_compact", head_sha=head.sha)
                upload_bundle(repo, ref, head.sha, path)
                if not holds_lock(repo, lock):
                    return CompactResult(ref=ref, status="lock_lost", head_sha=head.sha)
                delete_blobs(repo, [b.key for b in deletes])
                return CompactResult(
                    ref=ref,
                    status="compacted",
                    head_sha=head.sha,
                    deletes=deletes,
                    delete_bytes=sum(b.size for b in deletes),
                )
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
