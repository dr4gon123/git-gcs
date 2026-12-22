"""Repository workflows coordinating GCS storage, Chain planning, and LocalGit."""

import logging
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from git_gcs import chain, gcs
from git_gcs.chain import Bundle, ChainHealth
from git_gcs.infra import Config
from git_gcs.local_git import BundleApplyError, GitError, LocalGit

type _HeaderCache = dict[tuple[str, datetime], str | None]

logger = logging.getLogger(__name__)


class PushRejectedError(Exception):
    pass


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class RefReport:
    ref: str
    health: ChainHealth
    protected: bool
    deep_bad: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DoctorReport:
    head: str | None
    ref_reports: list[RefReport]
    stale_locks: list[gcs.LockInfo]

    @property
    def refs(self) -> dict[str, str]:
        return {r.ref: r.health.winner.sha for r in self.ref_reports if r.health.winner}


@dataclass(frozen=True)
class Repaired:
    ref: str
    health: ChainHealth
    deleted_keys: list[str]


@dataclass(frozen=True)
class NothingToRepair:
    ref: str
    health: ChainHealth


@dataclass(frozen=True)
class GapRemaining:
    ref: str
    health: ChainHealth
    deleted_keys: list[str]


@dataclass(frozen=True)
class RepairLockLost:
    ref: str
    health: ChainHealth


@dataclass(frozen=True)
class RepairSkipped:
    ref: str
    reason: str


type RepairOutcome = Repaired | NothingToRepair | GapRemaining | RepairLockLost | RepairSkipped


@dataclass(frozen=True)
class LockClearResult:
    lock: gcs.LockInfo
    removed: bool


@dataclass(frozen=True)
class DoctorRun:
    report: DoctorReport
    repairs: dict[str, RepairOutcome]
    cleared_locks: list[LockClearResult]


@dataclass(frozen=True)
class Compacted:
    ref: str
    head_sha: str
    deletes: list[Bundle]

    @property
    def delete_bytes(self) -> int:
        return sum(b.size for b in self.deletes)


@dataclass(frozen=True)
class CompactDryRun:
    ref: str
    head_sha: str
    chain_bundles: list[Bundle]
    deletes: list[Bundle]

    @property
    def delete_bytes(self) -> int:
        return sum(b.size for b in self.deletes)


@dataclass(frozen=True)
class AlreadyCompact:
    ref: str
    head_sha: str
    bundles: list[Bundle]


@dataclass(frozen=True)
class NoHead:
    ref: str


@dataclass(frozen=True)
class ForkSkipped:
    ref: str
    head_sha: str
    heads_count: int


@dataclass(frozen=True)
class MissingLocally:
    ref: str
    head_sha: str


@dataclass(frozen=True)
class HeadMoved:
    ref: str
    expected_sha: str
    new_head_sha: str | None


@dataclass(frozen=True)
class CompactLockLost:
    ref: str
    head_sha: str


@dataclass(frozen=True)
class CompactSkipped:
    ref: str
    head_sha: str
    reason: str


type CompactOutcome = (
    Compacted
    | CompactDryRun
    | AlreadyCompact
    | NoHead
    | ForkSkipped
    | MissingLocally
    | HeadMoved
    | CompactLockLost
    | CompactSkipped
)


def _broken_chain_error(ref: str, bad_sha: str, uri: str) -> FetchError:
    return FetchError(f"chain for {ref} is broken at {bad_sha}; run git-gcs doctor {uri}")


def fetch_ref(
    repo: gcs.Repo,
    local: LocalGit,
    ref: str,
    sha: str,
    bundles: list[Bundle],
    uri: str,
) -> None:
    """Make the objects for `sha` available locally; git updates the real refs after the batch."""
    if not gcs.is_valid_ref(ref) or not chain.SHA_RE.fullmatch(sha):
        raise FetchError(f"refusing to fetch invalid ref '{ref}' ({sha})")
    logger.debug("fetching %s (%s)", ref, sha)
    if local.has_object(sha):
        return
    links = chain.bundle_chain(bundles, sha)
    if not links:
        raise _broken_chain_error(ref, sha, uri)
    missing_shas = local.missing_objects([link.sha for link in links])
    first_missing = next((i for i, link in enumerate(links) if link.sha in missing_shas), len(links))
    needed = links[first_missing:]

    with tempfile.TemporaryDirectory() as tmpdir:
        staged = [(link, Path(tmpdir) / f"{link.sha}.bundle") for link in needed]
        try:
            gcs.download_blobs(repo, [(link.key, path) for link, path in staged])
        except gcs.BlobNotFoundError as ex:
            bad_sha = next((link.sha for link, _ in staged if link.key == ex.key), sha)
            raise _broken_chain_error(ref, bad_sha, uri) from ex

        try:
            local.apply_bundles([(link.sha, path) for link, path in staged])
        except BundleApplyError as ex:
            logger.debug("fetch of %s failed", ref, exc_info=ex)
            raise _broken_chain_error(ref, ex.sha, uri) from ex


def fetch_batch(repo: gcs.Repo, local: LocalGit, items: Sequence[tuple[str, str]], uri: str) -> None:
    """Fetch multiple `(ref, sha)` pairs using a single bundle listing."""
    bundles = gcs.list_all_bundles(repo)
    for ref, sha in items:
        fetch_ref(repo, local, ref, sha, bundles.get(ref, []), uri)


def _apply_push_under_lock(
    repo: gcs.Repo,
    local: LocalGit,
    conf: Config,
    dst: str,
    sha: str,
    *,
    force: bool,
    tmpdir: Path,
    full: Path | None,
    is_ancestor: chain.Callable[[str, str], bool],
) -> None:
    full_path = tmpdir / f"{sha}.bundle"
    with gcs.ref_lock(repo, dst, conf.lock_ttl) as lock:
        bundles = gcs.list_all_bundles(repo)
        refs = chain.head_refs(bundles)
        if force and gcs.is_protected(repo, dst):
            raise PushRejectedError("branch is protected, force push not allowed")
        if conflict := next((r for r in refs if gcs.is_nested(r, dst)), None):
            raise PushRejectedError(f"conflicts with existing ref {conflict}")
        dst_bundles = bundles.get(dst, [])
        decision = chain.classify_push(
            dst_bundles,
            sha,
            force=force,
            max_chain=conf.max_chain,
            is_ancestor=is_ancestor,
        )
        match decision:
            case chain.PushNoop():
                gcs.ensure_head(repo, dst)
                return
            case chain.PushRejectNonFF():
                raise PushRejectedError("non-fast-forward update, use --force to override")
            case chain.PushFull():
                bundle_path = full if full is not None else local.create_full_bundle(sha, full_path)
                gcs.replace_bundles_locked(
                    repo,
                    lock,
                    dst,
                    sha,
                    bundle_path,
                    [b.key for b in dst_bundles],
                    ttl=conf.lock_ttl,
                )
            case chain.PushDelta(head=head):
                delta = local.create_delta_bundle(head, sha, tmpdir / f"{head}-{sha}.bundle")
                gcs.replace_bundles_locked(
                    repo,
                    lock,
                    dst,
                    sha,
                    delta,
                    (),
                    base=head,
                    ttl=conf.lock_ttl,
                )
        gcs.ensure_head(repo, dst)


def push_ref(
    repo: gcs.Repo,
    local: LocalGit,
    conf: Config,
    src: str,
    dst: str,
    *,
    force: bool,
) -> None:
    """Push `src` onto remote ref `dst`, classifying pre-lock for full bundling and re-checking under lock."""
    sha = local.rev_parse(src)
    logger.debug("pushing %s -> %s (%s)", src, dst, sha)
    ancestry_cache: dict[tuple[str, str], bool] = {}

    def _is_ancestor(ancestor: str, descendant: str) -> bool:
        pair = (ancestor, descendant)
        if pair not in ancestry_cache:
            ancestry_cache[pair] = local.is_ancestor(ancestor, descendant)
        return ancestry_cache[pair]

    with tempfile.TemporaryDirectory() as tmpdir_name:
        tmpdir = Path(tmpdir_name)
        pre_bundles = gcs.list_ref_bundles(repo, dst)
        pre_decision = chain.classify_push(
            pre_bundles,
            sha,
            force=force,
            max_chain=conf.max_chain,
            is_ancestor=_is_ancestor,
        )
        full: Path | None = None
        if isinstance(pre_decision, chain.PushFull) and not (force and gcs.is_protected(repo, dst)):
            full = local.create_full_bundle(sha, tmpdir / f"{sha}.bundle")
        _apply_push_under_lock(
            repo,
            local,
            conf,
            dst,
            sha,
            force=force,
            tmpdir=tmpdir,
            full=full,
            is_ancestor=_is_ancestor,
        )


def delete_ref(repo: gcs.Repo, ref: str, lock_ttl: int, *, require_exists: bool = False) -> None:
    """Delete a ref under its Ref lock, enforcing Protected ref and lock-ownership checks."""
    with gcs.ref_lock(repo, ref, lock_ttl) as lock:
        if gcs.is_protected(repo, ref):
            raise gcs.ProtectedRefError(f"ref '{ref}' is protected")
        bundles = gcs.list_ref_bundles(repo, ref)
        if require_exists and not bundles:
            raise gcs.RefNotFoundError(f"ref '{ref}' not found on remote")
        gcs.delete_blobs_locked(repo, lock, [b.key for b in bundles])
        gcs.clear_head_locked(repo, lock, ref)
    logger.debug("deleted ref %s", ref)


def list_remote_refs(repo: gcs.Repo) -> tuple[dict[str, str], str | None]:
    return gcs.list_refs(repo), gcs.get_head(repo)


def _check_bundle_header(repo: gcs.Repo, bundle: Bundle) -> str | None:
    try:
        prereqs, ref_shas = gcs.read_bundle_header(repo, bundle.key)
    except gcs.AuthError:
        raise
    except (gcs.StorageError, ValueError) as ex:
        return f"unreadable ({ex})"
    return chain.header_mismatch(bundle, prereqs, ref_shas)


def deep_check_bundles(
    repo: gcs.Repo,
    bundles: Sequence[Bundle],
    *,
    cached: _HeaderCache | None = None,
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
    results = gcs.run_bounded(lambda bundle: _check_bundle_header(repo, bundle), to_check)
    for bundle, reason in zip(to_check, results, strict=True):
        if cached is not None:
            cached[(bundle.key, bundle.updated)] = reason
        if reason is not None:
            bad[bundle.key] = reason
    return bad


def _inspect_repo(repo: gcs.Repo, lock_ttl: int, *, deep: bool = False) -> tuple[DoctorReport, _HeaderCache]:
    snapshot = gcs.snapshot_repo(repo)
    head = gcs.get_head(repo)
    deep_cache: _HeaderCache = {}
    if deep:
        all_bundles = [b for bundles in snapshot.bundles.values() for b in bundles]
        all_bad = deep_check_bundles(repo, all_bundles, cached=deep_cache)
    else:
        all_bad = {}
    ref_reports: list[RefReport] = []
    for ref, bundles in sorted(snapshot.bundles.items()):
        bad = {b.key: all_bad[b.key] for b in bundles if b.key in all_bad} if deep else {}
        health = chain.chain_health(bundles, bad)
        ref_reports.append(
            RefReport(
                ref=ref,
                health=health,
                protected=ref in snapshot.protected,
                deep_bad=bad,
            )
        )
    stale_locks = [lock for lock in snapshot.locks if lock.age > lock_ttl]
    return DoctorReport(head=head, ref_reports=ref_reports, stale_locks=stale_locks), deep_cache


def inspect_repo(repo: gcs.Repo, lock_ttl: int, *, deep: bool = False) -> DoctorReport:
    """Single-pass repository inspection for `git-gcs doctor`."""
    report, _ = _inspect_repo(repo, lock_ttl, deep=deep)
    return report


def repair_ref(
    repo: gcs.Repo,
    ref: str,
    lock_ttl: int,
    *,
    deep: bool = False,
    _deep_cache: _HeaderCache | None = None,
) -> RepairOutcome:
    """Repair one ref to one healthy minimal chain under its Ref lock."""
    try:
        with gcs.ref_lock(repo, ref, lock_ttl) as lock:
            fresh = gcs.list_ref_bundles(repo, ref)
            bad = deep_check_bundles(repo, fresh, cached=_deep_cache) if deep else {}
            health = chain.chain_health(fresh, bad)
            deleted_keys = [b.key for b in health.extra]
            if deleted_keys:
                try:
                    gcs.delete_blobs_locked(repo, lock, deleted_keys)
                except gcs.RefLockError:
                    return RepairLockLost(ref=ref, health=health)
            if health.state == "healthy":
                return NothingToRepair(ref=ref, health=health)
            if health.state == "gap":
                return GapRemaining(ref=ref, health=health, deleted_keys=deleted_keys)
            return Repaired(ref=ref, health=health, deleted_keys=deleted_keys)
    except gcs.RefLockError as ex:
        return RepairSkipped(ref=ref, reason=str(ex))


def run_doctor(
    repo: gcs.Repo,
    lock_ttl: int,
    *,
    repair: bool = False,
    clear_locks: bool = False,
    deep: bool = False,
) -> DoctorRun:
    """Inspect the repository, optionally repairing unhealthy refs and clearing stale locks."""
    report, deep_cache = _inspect_repo(repo, lock_ttl, deep=deep)
    repairs = (
        {
            r.ref: repair_ref(repo, r.ref, lock_ttl, deep=deep, _deep_cache=deep_cache)
            for r in report.ref_reports
            if r.health.state != "healthy"
        }
        if repair
        else {}
    )
    cleared_locks = (
        [LockClearResult(lock=lock, removed=gcs.delete_lock(repo, lock)) for lock in report.stale_locks]
        if clear_locks
        else []
    )
    return DoctorRun(report=report, repairs=repairs, cleared_locks=cleared_locks)


def _apply_compaction_under_lock(
    repo: gcs.Repo,
    ref: str,
    head_sha: str,
    bundle_path: Path,
    lock_ttl: int,
) -> CompactOutcome:
    with gcs.ref_lock(repo, ref, lock_ttl) as lock:
        fresh = gcs.list_ref_bundles(repo, ref)
        fresh_head = chain.pick_head(fresh)
        if fresh_head is None or fresh_head.sha != head_sha:
            return HeadMoved(
                ref=ref,
                expected_sha=head_sha,
                new_head_sha=fresh_head.sha if fresh_head else None,
            )
        deletes = chain.compaction_deletes(fresh, head_sha)
        if not deletes:
            return AlreadyCompact(ref=ref, head_sha=head_sha, bundles=fresh)
        try:
            gcs.replace_bundles_locked(
                repo,
                lock,
                ref,
                head_sha,
                bundle_path,
                [b.key for b in deletes],
                ttl=lock_ttl,
            )
        except gcs.RefLockError:
            return CompactLockLost(ref=ref, head_sha=head_sha)
        return Compacted(ref=ref, head_sha=head_sha, deletes=deletes)


def compact_ref(
    repo: gcs.Repo,
    ref: str,
    bundles: list[Bundle],
    local: LocalGit,
    lock_ttl: int,
    *,
    dry_run: bool = False,
) -> CompactOutcome:
    """Collapse one ref's chain into a single full bundle of its head; never moves a head."""
    plan = chain.plan_compaction(bundles)
    match plan:
        case chain.CompactNoHead():
            return NoHead(ref=ref)
        case chain.CompactFork(head=fork_head, heads_count=heads_count):
            return ForkSkipped(ref=ref, head_sha=fork_head.sha, heads_count=heads_count)
        case chain.CompactAlready(head=already_head):
            return AlreadyCompact(ref=ref, head_sha=already_head.sha, bundles=bundles)
        case chain.CompactReady(head=head, deletes=deletes):
            pass

    if not local.has_object(head.sha):
        return MissingLocally(ref=ref, head_sha=head.sha)
    if dry_run:
        return CompactDryRun(ref=ref, head_sha=head.sha, chain_bundles=bundles, deletes=deletes)

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = local.create_full_bundle(head.sha, Path(tmpdir) / f"{head.sha}.bundle")
            return _apply_compaction_under_lock(repo, ref, head.sha, path, lock_ttl)
    except (gcs.RefLockError, GitError) as ex:
        return CompactSkipped(ref=ref, head_sha=head.sha, reason=str(ex))


def compact_repo(
    repo: gcs.Repo,
    local: LocalGit,
    lock_ttl: int,
    *,
    dry_run: bool = False,
) -> list[CompactOutcome]:
    """Collapse every ref's chain into one full bundle of its head."""
    listing = gcs.list_all_bundles(repo)
    return [
        compact_ref(repo, ref, bundles, local, lock_ttl, dry_run=dry_run)
        for ref, bundles in sorted(listing.items())
    ]
