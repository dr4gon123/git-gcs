# pyright: basic

import argparse
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError

from git_gcs import gcs
from git_gcs.infra import Config, ConfigLoadError, init_logging
from git_gcs.remote import git, has_object


@dataclass(frozen=True)
class ChainHealth:
    """Listing-only health verdict for one ref's bundle graph (spec §7)."""

    state: str  # healthy | redundant | fork | gap | garbage
    winner: gcs.Bundle | None  # what clients see: the head (pick_newest tie-break)
    chain: list[gcs.Bundle] = field(default_factory=list)  # the winner's chain, oldest first
    extra: list[gcs.Bundle] = field(default_factory=list)  # bundles --repair deletes


def chain_health(bundles: list[gcs.Bundle], deep_bad: dict[str, str] | None = None) -> ChainHealth:
    """Classify one ref's bundles per spec §7: fork > gap > garbage > redundant-full > healthy.

    deep_bad maps keys to header-vs-key mismatch reasons (--deep); flagged bundles are garbage and
    are taken out of the graph before classifying, so links they covered become the live chain.
    """
    deep_bad = deep_bad or {}
    bad = [b for b in bundles if b.key in deep_bad]
    effective = [b for b in bundles if b.key not in deep_bad]
    winner = gcs.pick_head(effective)
    if winner is None:  # every bundle flagged (or a base/tip cycle): nothing valid remains
        return ChainHealth(state="garbage", winner=None)
    chain = gcs.bundle_chain(effective, winner.sha)
    heads = {b.sha for b in gcs.head_bundles(effective)}
    garbage = gcs.chain_garbage(effective)
    if len(heads) > 1:
        return ChainHealth("fork", winner, chain, _off_chain(effective, chain))
    if chain[0].kind == "delta":  # the walk stopped at a missing base: fetching fails mid-walk
        return ChainHealth("gap", winner, chain, _off_chain(effective, chain))
    if not deep_bad and not garbage:
        return ChainHealth("healthy", winner, chain)
    if not deep_bad and _covered_links(effective, winner.sha, garbage):
        return ChainHealth("redundant", winner, chain, garbage)
    return ChainHealth("garbage", winner, chain, [*_off_chain(effective, chain), *bad])


def _off_chain(bundles: list[gcs.Bundle], chain: list[gcs.Bundle]) -> list[gcs.Bundle]:
    """Bundles on no head's chain: garbage, loser chains, broken sub-chains."""
    keep = {b.key for b in chain}
    return [b for b in bundles if b.key not in keep]


def _covered_links(bundles: list[gcs.Bundle], head_sha: str, garbage: list[gcs.Bundle]) -> bool:
    """Whether every garbage bundle is an old-chain link a full of the head supersedes (the
    mid-compaction leftover shape): tips covered by the head, broken deltas are not links."""
    tips = {b.sha for b in bundles}
    covered = _covered_shas(bundles, head_sha)
    links = all(b.sha in covered and (b.kind == "full" or b.base in tips) for b in garbage)
    return links and any(b.kind == "full" and b.sha == head_sha for b in bundles)


def check_head(repo: gcs.Repo, refs: dict[str, str]) -> None:
    head = gcs.get_head(repo)
    if head is None:
        print("WARNING: no HEAD set")
        return
    print(f"HEAD -> {head}")
    if head in refs:
        return

    print(f"\nWARNING: HEAD points to non-existent ref '{head}'")
    choices = sorted(refs)
    for i, ref in enumerate(choices):
        print(f"  [{i}] {ref}")
    try:
        choice = input("Select new HEAD ref number (or Enter to skip): ").strip()
        if choice:
            gcs.set_head(repo, choices[int(choice)])
            print(f"HEAD updated to {choices[int(choice)]}")
    except (ValueError, IndexError, EOFError):
        pass


def _shape(bundles: list[gcs.Bundle]) -> str:
    """`N full(s) + M delta(s)` — a chain's shape, as report lines spell it (spec §5, §7)."""
    fulls = sum(b.kind == "full" for b in bundles)
    deltas = len(bundles) - fulls
    return f"{fulls} full{'s' if fulls != 1 else ''} + {deltas} delta{'s' if deltas != 1 else ''}"


def _chain_line(ref: str, health: ChainHealth) -> str:
    """Report line per spec §7: `ref -> head [chain: N full(s) + M delta(s)]`; a fork names the
    winner explicitly, since what clients see is a pick_newest decision, not a structural given."""
    sha = health.winner.sha[:12] if health.winner else "(none)"
    line = f"  {ref} -> {sha} [chain: {_shape(health.chain)}]"
    if health.state == "fork":
        line += f" [fork: clients see {sha}]"
    return line


def check_chains(
    repo: gcs.Repo, listing: dict[str, list[gcs.Bundle]], repair: bool, lock_ttl: int, deep: bool
) -> None:
    """Listing-only health analysis per ref (no object reads); --repair fixes each unhealthy ref."""
    print("\nChecking bundle chains...")
    if not listing:
        print("  No bundles found.")
        return
    deep_bad = _deep_check(repo, listing) if deep else {}
    unhealthy = False
    for ref, bundles in sorted(listing.items()):
        bad = deep_bad.get(ref, {})
        health = chain_health(bundles, bad)
        if health.state == "healthy" and not bad:
            continue
        unhealthy = True
        sha = health.winner.sha[:12] if health.winner else "(none)"
        match health.state:
            case "fork":
                heads = len({b.sha for b in gcs.head_bundles(bundles)})
                print(f"  FORK: {ref} has {heads} heads, clients see {sha}; --repair keeps the winner's chain")
            case "gap":
                print(
                    f"  GAP: {ref} is broken at {health.chain[0].base[:12]}, fetch fails mid-walk; --repair cleans up"
                )
            case "redundant":
                print(
                    f"  {ref}: a full of head {sha} covers {len(health.extra)} old link(s); --repair finishes the compaction"
                )
            case _:
                # health.extra already folds deep-mismatch bundles into the garbage count
                print(
                    f"  GARBAGE: {ref} has {len(health.extra)} bundle(s) on no head's chain; --repair deletes them"
                )
        for key, reason in sorted(bad.items()):
            print(f"    DEEP MISMATCH: {key} ({reason})")
        if repair:
            _repair_ref(repo, ref, lock_ttl, deep)
    if not unhealthy:
        print("  All chains healthy.")


def _repair_ref(repo: gcs.Repo, ref: str, lock_ttl: int, deep: bool) -> None:
    """Repair one ref to one healthy minimal chain under the ref lock: keep the winner's chain,
    delete loser chains, garbage, broken sub-chains and covered links (an uncovered link is the
    live chain and stays). Gap heads are reported, not fixable: a push self-heals them."""
    try:
        with gcs.ref_lock(repo, ref, lock_ttl) as lock:
            fresh = gcs.list_ref_bundles(repo, ref)
            bad = _deep_check(repo, {ref: fresh}).get(ref, {}) if deep else {}
            effective = [b for b in fresh if b.key not in bad]
            winner = gcs.pick_head(effective)
            keep = {b.key for b in gcs.bundle_chain(effective, winner.sha)} if winner else set()
            deletes = [b for b in fresh if b.key not in keep]
            if deletes and not gcs.holds_lock(repo, lock):
                print("    Lock lost during repair; deletes skipped, re-run to finish")
                return
            for bundle in deletes:
                print(f"    Deleting: {bundle.key}")
                gcs.delete_blob(repo, bundle.key)
            health = chain_health(effective, bad)
            sha = winner.sha[:12] if winner else "(none)"
            match health.state:
                case "healthy":
                    print("    Nothing to repair")
                case "fork":
                    print(f"    Kept fork winner {sha}, deleted {len(deletes)} other bundle(s)")
                case "gap":
                    if deletes:
                        print(f"    Deleted {len(deletes)} broken bundle(s); next push self-heals")
                    print(f"    Head {sha} is unreachable (gap), not fixable; next push self-heals")
                case "redundant":
                    print(f"    Finished the compaction: deleted {len(deletes)} covered link(s)")
                case _:
                    tail = "; next push self-heals" if winner is None else ""
                    print(f"    Deleted {len(deletes)} garbage bundle(s){tail}")
    except gcs.RefLockError as ex:
        print(f"    Skipped: {ex}")


def _deep_check(repo: gcs.Repo, listing: dict[str, list[gcs.Bundle]]) -> dict[str, dict[str, str]]:
    """Per ref, key -> reason for every bundle whose header contradicts its key (one GET per object)."""
    bad: dict[str, dict[str, str]] = {}
    for ref, bundles in listing.items():
        for bundle in bundles:
            if reason := _header_mismatch(repo, bundle):
                bad.setdefault(ref, {})[bundle.key] = reason
    return bad


def _header_mismatch(repo: gcs.Repo, bundle: gcs.Bundle) -> str | None:
    """Why a bundle's header contradicts its key (spec §7 --deep), or None if it matches. The ref
    *name* in the header is never compared: temp refs make it cosmetic."""
    try:
        prereqs, ref_shas = gcs.read_bundle_header(repo, bundle.key)
    except gcs_exceptions.GoogleAPIError as ex:
        return f"unreadable ({ex})"
    if bundle.kind == "delta" and prereqs != [bundle.base]:
        return f"prerequisite(s) {prereqs or ['none']} != base {bundle.base[:12]}"
    if bundle.sha not in ref_shas:
        return f"ref line(s) {ref_shas or ['none']} don't name tip {bundle.sha[:12]}"
    return None


def check_locks(repo: gcs.Repo, lock_ttl: int, clear: bool) -> None:
    print("\nChecking for stale locks...")
    stale = [lock for lock in gcs.list_locks(repo) if lock.age > lock_ttl]
    if not stale:
        print("  No stale locks found.")
        return
    for lock in stale:
        print(f"  STALE LOCK: {lock.key} (age: {lock.age:.0f}s, host: {lock.host})")
        if clear:
            removed = gcs.delete_lock(repo, lock)
            print("    Removed." if removed else "    Not removed, lock changed in the meantime.")
    if not clear:
        print("  Run with --clear-locks to remove them.")


def doctor(repo: gcs.Repo, repair: bool, lock_ttl: int, clear_locks: bool, deep: bool) -> None:
    """Chain-aware doctor: one listing for the whole run (spec §7), health report lines per ref,
    then the chain, lock and HEAD sections."""
    listing = gcs.list_all_bundles(repo)
    refs = gcs.head_refs(listing)
    check_head(repo, refs)
    if not refs:
        print("No refs found. Repository appears empty.")
        return

    print(f"\nFound {len(refs)} ref(s):")
    for ref, bundles in sorted(listing.items()):
        line = _chain_line(ref, chain_health(bundles))
        if gcs.is_protected(repo, ref):
            line += " [PROTECTED]"
        print(line)

    check_chains(repo, listing, repair=repair, lock_ttl=lock_ttl, deep=deep)
    check_locks(repo, lock_ttl, clear_locks)
    print("\nDone.")


def doctor_cmd(args: argparse.Namespace) -> None:
    repo = gcs.Repo.from_uri(args.uri)
    print(f"Analyzing repository at {args.uri}\n")
    doctor(
        repo,
        repair=args.repair,
        lock_ttl=args.lock_ttl,
        clear_locks=args.clear_locks,
        deep=args.deep,
    )


def protect_cmd(args: argparse.Namespace) -> None:
    gcs.protect_ref(gcs.Repo.from_uri(args.uri), f"refs/heads/{args.branch}")
    print(f"Protected branch: {args.branch}")


def unprotect_cmd(args: argparse.Namespace) -> None:
    gcs.unprotect_ref(gcs.Repo.from_uri(args.uri), f"refs/heads/{args.branch}")
    print(f"Unprotected branch: {args.branch}")


def delete_branch(repo: gcs.Repo, ref: str, lock_ttl: int) -> None:
    """Delete a remote branch: the ref's whole bundle chain, under the ref lock."""
    with gcs.ref_lock(repo, ref, lock_ttl):
        if gcs.is_protected(repo, ref):
            sys.exit(f"Error: branch '{ref.removeprefix('refs/heads/')}' is protected. Unprotect it first.")
        if not gcs.list_ref_bundles(repo, ref):
            sys.exit(f"Branch '{ref.removeprefix('refs/heads/')}' not found on remote.")
        gcs.delete_ref(repo, ref)
    print(f"Deleted branch: {ref.removeprefix('refs/heads/')}")


def delete_branch_cmd(args: argparse.Namespace) -> None:
    delete_branch(gcs.Repo.from_uri(args.uri), f"refs/heads/{args.branch}", args.lock_ttl)


def _covered_shas(bundles: list[gcs.Bundle], head_sha: str) -> set[str]:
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


def _compaction_deletes(bundles: list[gcs.Bundle], head_sha: str, new_key: str) -> list[gcs.Bundle]:
    """Bundles a compaction to full(head_sha) may delete: the head's chain (its links and old
    fulls) plus garbage whose tip the new full covers. Fork losers and anything another head's
    chain needs are left for doctor --repair."""
    chain = gcs.bundle_chain(bundles, head_sha)
    needed_elsewhere = {
        b.key
        for other in gcs.head_bundles(bundles)
        if other.sha != head_sha
        for b in gcs.bundle_chain(bundles, other.sha)
    }
    covered = _covered_shas(bundles, head_sha)
    garbage = {b.key: b for b in gcs.chain_garbage(bundles)}
    deletes = {b.key: b for b in chain if b.key != new_key and b.key not in needed_elsewhere}
    deletes.update({key: b for key, b in garbage.items() if key != new_key and b.sha in covered})
    return list(deletes.values())


def _compact_ref(repo: gcs.Repo, ref: str, bundles: list[gcs.Bundle], lock_ttl: int, dry_run: bool) -> None:
    head = gcs.pick_head(bundles)
    if head is None:  # unreachable for real data: hiding every head would need a base/tip cycle
        print(f"{ref}: skipped, no head found")
        return
    if len(bundles) == 1 and head.kind == "full":
        print(f"{ref}: already compact (1 full, 0 deltas)")
        return
    heads = {b.sha for b in gcs.head_bundles(bundles)}
    if len(heads) > 1:
        print(f"{ref}: skipped, fork ({len(heads)} heads); run git-gcs doctor")
        return
    if not has_object(head.sha):
        print(f"{ref}: local repo lacks tip {head.sha[:12]}; skipping")
        return
    if dry_run:
        deletes = _compaction_deletes(bundles, head.sha, repo.key(ref, f"{head.sha}.bundle"))
        size = sum(b.size for b in deletes)
        print(
            f"{ref}: {_shape(deletes)}, would compact {len(deletes)} bundles ({size} bytes) "
            f"into full {head.sha[:12]}"
        )
        return
    # Build the full from this clone exactly like a push does (pinned temp ref trick), then
    # upload-then-delete under the lock: never moves the head, crash-safe, a re-run finishes.
    pin = f"refs/gcs-temp/compact-{uuid.uuid4().hex}"
    git("update-ref", pin, head.sha)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / f"{head.sha}.bundle"
            git("bundle", "create", str(path), pin)
            with gcs.ref_lock(repo, ref, lock_ttl) as lock:
                fresh = gcs.list_ref_bundles(repo, ref)
                fresh_head = gcs.pick_head(fresh)
                if fresh_head is None or fresh_head.sha != head.sha:
                    now = fresh_head.sha[:12] if fresh_head else "(none)"
                    print(f"{ref}: skipped, head moved during compaction (now {now}); re-run to finish")
                    return
                deletes = _compaction_deletes(fresh, head.sha, repo.key(ref, f"{head.sha}.bundle"))
                if not deletes:
                    print(f"{ref}: already compact (1 full, 0 deltas)")
                    return
                gcs.upload_bundle(repo, ref, head.sha, path)
                if not gcs.holds_lock(repo, lock):
                    print(f"{ref}: lock lost during upload; deletes skipped, re-run to finish")
                    return
                for bundle in deletes:
                    gcs.delete_blob(repo, bundle.key)
                print(f"{ref}: compacted {len(deletes)} bundles into full {head.sha[:12]}")
    finally:
        git("update-ref", "-d", pin)  # no-op if the pin was never created


def compact_repo(repo: gcs.Repo, lock_ttl: int, dry_run: bool = False) -> None:
    """Collapse every ref's chain into one full bundle of its head; never moves a head."""
    listing = gcs.list_all_bundles(repo)
    if not listing:
        print("No refs found. Repository appears empty.")
        return
    for ref, bundles in sorted(listing.items()):
        try:
            _compact_ref(repo, ref, bundles, lock_ttl, dry_run)
        except (gcs.RefLockError, subprocess.CalledProcessError) as ex:
            print(f"{ref}: skipped, {ex}")


def compact_lock_ttl(explicit: int | None) -> int:
    """compact's effective lock TTL (spec §5): --lock-ttl when passed, else the same Config.lock_ttl
    a push uses — GIT_REMOTE_GCS_LOCK_TTL is honored via Config.from_env()."""
    return explicit if explicit is not None else Config.from_env().lock_ttl


def compact_cmd(args: argparse.Namespace) -> None:
    repo = gcs.Repo.from_uri(args.uri)
    compact_repo(repo, lock_ttl=compact_lock_ttl(args.lock_ttl), dry_run=args.dry_run)


def branch_name(value: str) -> str:
    if not gcs.is_valid_ref(f"refs/heads/{value}"):
        raise argparse.ArgumentTypeError(f"invalid branch name '{value}'")
    return value


# this approach is taken from the official python docs:
# https://docs.python.org/3/library/argparse.html#sub-commands
def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-gcs", description="Management tools for git-remote-gcs repositories"
    )
    subparsers = parser.add_subparsers(required=True)

    doctor_parser = subparsers.add_parser("doctor", help="Diagnose and fix repository issues")
    doctor_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    doctor_parser.add_argument(
        "--repair",
        action="store_true",
        help="Repair each ref to one healthy minimal chain (fork winner kept, garbage and broken sub-chains deleted)",
    )
    doctor_parser.add_argument(
        "--deep",
        action="store_true",
        help="Also cross-check each bundle's header against its key (one download per object)",
    )
    doctor_parser.add_argument("--clear-locks", action="store_true", help="Remove locks older than --lock-ttl")
    doctor_parser.add_argument(
        "--lock-ttl", type=int, default=60, help="Lock TTL in seconds for stale lock detection (default: 60)"
    )
    doctor_parser.set_defaults(func=doctor_cmd)

    compact_parser = subparsers.add_parser(
        "compact",
        help="Collapse each ref's bundle chain into a single full bundle "
        "(run from a clone that has the refs you want to compact)",
    )
    compact_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    compact_parser.add_argument(
        "--dry-run", action="store_true", help="Report chains without uploading or deleting"
    )
    compact_parser.add_argument(
        "--lock-ttl", type=int, default=None, help="Lock TTL in seconds (default: GIT_REMOTE_GCS_LOCK_TTL, or 60)"
    )
    compact_parser.set_defaults(func=compact_cmd)

    protect_parser = subparsers.add_parser("protect", help="Protect a branch")
    protect_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    protect_parser.add_argument("branch", type=branch_name, help="Branch name to protect")
    protect_parser.set_defaults(func=protect_cmd)

    unprotect_parser = subparsers.add_parser("unprotect", help="Unprotect a branch")
    unprotect_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    unprotect_parser.add_argument("branch", type=branch_name, help="Branch name to unprotect")
    unprotect_parser.set_defaults(func=unprotect_cmd)

    delete_parser = subparsers.add_parser("delete-branch", help="Delete a remote branch")
    delete_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    delete_parser.add_argument("-b", "--branch", type=branch_name, required=True, help="Branch to delete")
    delete_parser.add_argument("--lock-ttl", type=int, default=60, help="Lock TTL in seconds (default: 60)")
    delete_parser.set_defaults(func=delete_branch_cmd)

    return parser


def main() -> None:
    init_logging(verbose=False)
    args = create_parser().parse_args()
    try:
        args.func(args)
    except (ValueError, ConfigLoadError, gcs.RefLockError, GoogleAuthError) as ex:
        sys.exit(f"Error: {ex}")
