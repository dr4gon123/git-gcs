"""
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
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from google.api_core import exceptions as gcs_exceptions
from google.cloud import storage

logger = logging.getLogger(__name__)

SHA_RE = re.compile(r"[0-9a-f]{40}")
BUNDLE_KEY_RE = re.compile(r"^([0-9a-f]{40})(?:-([0-9a-f]{40}))?\.bundle$")
LOCK_NAME = "LOCK.lock"
PROTECTED_NAME = "PROTECTED"


class RefLockError(Exception):
    pass


@dataclass(frozen=True)
class Repo:
    bucket: storage.Bucket
    prefix: str

    @classmethod
    def from_uri(cls, uri: str) -> "Repo":
        bucket, prefix = parse_uri(uri)
        return cls(bucket=storage.Client().bucket(bucket), prefix=prefix)

    def key(self, *parts: str) -> str:
        return "/".join(p for p in (self.prefix, *parts) if p)


@dataclass(frozen=True)
class Bundle:
    ref: str
    sha: str  # the tip
    kind: Literal["full", "delta"]
    base: str | None  # fulls are chain roots (base=None), deltas extend their base
    key: str
    updated: datetime
    size: int  # object size in bytes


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


def parse_uri(uri: str) -> tuple[str, str]:
    match = re.fullmatch(r"gcs://([^/]+)(?:/(.+))?", uri.rstrip("/"))
    if not match:
        raise ValueError(f"invalid GCS URI: {uri}")
    return match.group(1), match.group(2) or ""


def is_valid_ref(ref: str) -> bool:
    """Subset of git check-ref-format rules, enough to reject anything git or our layout would trip on"""
    if not ref.startswith("refs/") or ref.endswith(("/", ".", ".lock")):
        return False
    if any(ord(c) < 0x20 or c in " ~^:?*[\\\x7f" for c in ref) or ".." in ref or "@{" in ref or "//" in ref:
        return False
    return not any(part.startswith(".") or part.endswith(".lock") for part in ref.split("/"))


def is_nested(a: str, b: str) -> bool:
    return a.startswith(b + "/") or b.startswith(a + "/")


def _rel(repo: Repo, key: str) -> str:
    return key[len(repo.prefix) + 1 :] if repo.prefix else key


def _parse_bundle(repo: Repo, blob: storage.Blob) -> Bundle | None:
    ref, _, filename = _rel(repo, blob.name).rpartition("/")
    match = BUNDLE_KEY_RE.fullmatch(filename) if is_valid_ref(ref) else None
    if not match:
        return None
    # <base>-<tip>.bundle: the delta's sha is its tip; a full key has no base group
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


def pick_newest(bundles: list[Bundle]) -> Bundle:
    """Newest bundle by updated — the fork tie-breaker for pick_head, nothing else."""
    return max(bundles, key=lambda b: b.updated)


def head_bundles(bundles: list[Bundle]) -> list[Bundle]:
    """Bundles whose tip no delta on the ref uses as a base — the structural heads.

    Bundles sharing one tip are one head, not a fork: a full-of-head plus a delta ending at it
    (e.g. a mid-compaction leftover) reconstruct the same head.
    """
    bases = {b.base for b in bundles if b.kind == "delta"}
    return [b for b in bundles if b.sha not in bases]


def pick_head(bundles: list[Bundle]) -> Bundle | None:
    """A ref's head: the tip no delta uses as a base; on a fork (>= 2 heads) pick_newest decides."""
    if heads := head_bundles(bundles):
        return pick_newest(heads)
    return None  # unreachable for real data: a base/tip cycle would be needed to hide every head


def bundle_chain(bundles: list[Bundle], tip: str) -> list[Bundle]:
    """The chain ending at tip, walked back to its root full and returned oldest bundle first.

    Each step prefers a full of the tip, then a delta whose base the ref provides; a gap ends the
    walk with the delta whose base is missing included. A tip no bundle provides yields [].
    """
    by_tip: dict[str, list[Bundle]] = {}
    for bundle in bundles:
        by_tip.setdefault(bundle.sha, []).append(bundle)
    chain: list[Bundle] = []
    seen: set[str] = set()
    while tip not in seen and tip in by_tip:
        seen.add(tip)
        candidates = by_tip[tip]
        link = (
            next((b for b in candidates if b.kind == "full"), None)  # a chain root ends the walk
            or next((b for b in candidates if b.kind == "delta" and b.base in by_tip), None)  # provided link
            or next((b for b in candidates if b.kind == "delta"), None)  # else the gap itself, walk ends
        )
        if link is None:
            break
        chain.append(link)
        if link.kind == "delta":
            tip = link.base
    chain.reverse()
    return chain


def chain_gaps(bundles: list[Bundle]) -> list[Bundle]:
    """Deltas whose base no bundle on the ref provides — a broken chain (glossary: gap)."""
    tips = {b.sha for b in bundles}
    return [b for b in bundles if b.kind == "delta" and b.base not in tips]


def chain_garbage(bundles: list[Bundle]) -> list[Bundle]:
    """Bundles on no head's chain (glossary: garbage) — invisible to clients, safe to delete."""
    reachable = {b.key for head in head_bundles(bundles) for b in bundle_chain(bundles, head.sha)}
    return [b for b in bundles if b.key not in reachable]


def chain_off_winner(bundles: list[Bundle], winner_chain: list[Bundle]) -> list[Bundle]:
    """Bundles not on the winner's chain: garbage, loser chains, broken sub-chains. Unlike
    chain_garbage (which keeps anything ANY head's chain needs), this judges against one chain:
    a fork loser lies on its own head's chain, so chain_garbage keeps it and this drops it."""
    keep = {b.key for b in winner_chain}
    return [b for b in bundles if b.key not in keep]


def covered_shas(bundles: list[Bundle], head_sha: str) -> set[str]:
    """SHAs a full of head_sha provides per the ref's own delta graph: the head tip plus,
    transitively, the bases of deltas ending at covered tips."""
    covered = {head_sha}
    while True:
        bases = {
            b.base
            for b in bundles
            if b.kind == "delta" and b.base is not None and b.sha in covered and b.base not in covered
        }
        if not bases:
            return covered
        covered |= bases


def compaction_deletes(bundles: list[Bundle], head_sha: str, new_key: str) -> list[Bundle]:
    """Bundles a compaction to full(head_sha) may delete: the head's chain (its links and old
    fulls) plus garbage whose tip the new full covers. Fork losers and anything another head's
    chain needs are left for doctor --repair."""
    chain = bundle_chain(bundles, head_sha)
    needed_elsewhere = {
        b.key
        for other in head_bundles(bundles)
        if other.sha != head_sha
        for b in bundle_chain(bundles, other.sha)
    }
    covered = covered_shas(bundles, head_sha)
    garbage = {b.key: b for b in chain_garbage(bundles)}
    deletes = {b.key: b for b in chain if b.key != new_key and b.key not in needed_elsewhere}
    deletes.update({key: b for key, b in garbage.items() if key != new_key and b.sha in covered})
    return list(deletes.values())


def head_refs(listing: dict[str, list[Bundle]]) -> dict[str, str]:
    """ref -> head sha for a listing taken with list_all_bundles; the refs a client sees."""
    return {ref: head.sha for ref, bundles in sorted(listing.items()) if (head := pick_head(bundles))}


def list_refs(repo: Repo) -> dict[str, str]:
    return head_refs(list_all_bundles(repo))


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


def delete_blob(repo: Repo, key: str) -> None:
    with suppress(gcs_exceptions.NotFound):
        repo.bucket.blob(key).delete()
    logger.debug("deleted %s", key)


def read_bundle_header(repo: Repo, key: str) -> tuple[list[str], list[str]]:
    """(prerequisite shas, ref shas) from the bundle at key's plain-text header: lines before the
    blank line, `-<sha> <comment>` prerequisites and `<sha> <refname>` refs. The PACK after the
    blank line is never read; the ref *name* is not returned (temp refs make it cosmetic)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "bundle"
        download_blob(repo, key, path)
        prereqs: list[str] = []
        ref_shas: list[str] = []
        for raw in path.read_bytes().split(b"\n"):
            if not raw.strip() or raw.startswith(b"PACK"):
                break  # the empty line ends the header
            line = raw.decode("ascii", errors="ignore")
            if line.startswith("-"):
                prereqs.append(line[1:41])
            elif SHA_RE.fullmatch(line[:40]):
                ref_shas.append(line[:40])
        return prereqs, ref_shas


def delete_ref(repo: Repo, ref: str) -> None:
    for bundle in list_ref_bundles(repo, ref):
        delete_blob(repo, bundle.key)
    if get_head(repo) == ref:
        delete_blob(repo, repo.key("HEAD"))
    logger.debug("deleted ref %s", ref)


def _age(created: datetime) -> float:
    # time_created is assigned by GCS, so only the local clock can skew this, not the clock of the lock holder
    return (datetime.now(UTC) - created).total_seconds()


def acquire_lock(repo: Repo, ref: str, ttl: int) -> Lock | None:
    key = repo.key(ref, LOCK_NAME)
    blob = repo.bucket.blob(key)
    data = json.dumps(
        {"pid": os.getpid(), "host": os.getenv("COMPUTERNAME", os.getenv("HOSTNAME", "unknown"))}
    )

    try:
        blob.upload_from_string(data, content_type="application/json", if_generation_match=0)
        return Lock(key=key, generation=blob.generation)
    except gcs_exceptions.PreconditionFailed:
        pass

    try:
        blob.reload()
    except gcs_exceptions.NotFound:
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
    try:
        repo.bucket.blob(lock.key).delete(if_generation_match=lock.generation)
    except (gcs_exceptions.NotFound, gcs_exceptions.PreconditionFailed):
        logger.warning("lock %s was lost before release", lock.key)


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
    locks = []
    for blob in repo.bucket.list_blobs(prefix=repo.key("refs/")):
        if not blob.name.endswith("/" + LOCK_NAME):
            continue
        try:
            host = json.loads(blob.download_as_text()).get("host", "unknown")
        except (gcs_exceptions.NotFound, ValueError, AttributeError):
            host = "unknown"
        locks.append(
            LockInfo(key=blob.name, generation=blob.generation, age=_age(blob.time_created), host=host)
        )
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
