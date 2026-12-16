import argparse
import logging
import sys

from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError

from git_gcs import chain, gcs
from git_gcs.infra import ConfigLoadError, env_verbose, init_logging, resolve_lock_ttl
from git_gcs.local_git import GitError, LocalGit

logger = logging.getLogger(__name__)


def _chain_line(ref: str, health: chain.ChainHealth) -> str:
    """Report line per spec §7: `ref -> head [chain: N full(s) + M delta(s)]`; a fork names the
    winner explicitly, since what clients see is a pick_newest decision, not a structural given."""
    sha = health.winner.sha[:12] if health.winner else "(none)"
    line = f"  {ref} -> {sha} [chain: {chain.format_shape(health.chain)}]"
    if health.state == "fork":
        line += f" [fork: clients see {sha}]"
    return line


def check_head(repo: gcs.Repo, head: str | None, refs: dict[str, str]) -> None:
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


def _render_repair(result: gcs.RepairResult) -> None:
    if result.status == "skipped":
        print(f"    Skipped: {result.reason}")
        return
    if result.status == "lock_lost":
        print("    Lock lost during repair; deletes skipped, re-run to finish")
        return
    for key in result.deleted_keys:
        print(f"    Deleting: {key}")
    health = result.health
    if result.status == "nothing_to_repair" or health is None:
        print("    Nothing to repair")
        return
    sha = health.winner.sha[:12] if health.winner else "(none)"
    deleted = len(result.deleted_keys)
    match health.state:
        case "fork":
            print(f"    Kept fork winner {sha}, deleted {deleted} other bundle(s)")
        case "gap":
            if deleted:
                print(f"    Deleted {deleted} broken bundle(s); next push self-heals")
            print(f"    Head {sha} is unreachable (gap), not fixable; next push self-heals")
        case "redundant":
            print(f"    Finished the compaction: deleted {deleted} covered link(s)")
        case _:
            tail = "; next push self-heals" if health.winner is None else ""
            print(f"    Deleted {deleted} garbage bundle(s){tail}")


def _render_chains(
    repo: gcs.Repo, reports: list[gcs.RefReport], repair: bool, lock_ttl: int, deep: bool
) -> None:
    print("\nChecking bundle chains...")
    if not reports:
        print("  No bundles found.")
        return
    unhealthy = False
    for report in reports:
        health = report.health
        if health.state == "healthy" and not report.deep_bad:
            continue
        unhealthy = True
        sha = health.winner.sha[:12] if health.winner else "(none)"
        match health.state:
            case "fork":
                print(
                    f"  FORK: {report.ref} has {report.heads_count} heads, "
                    f"clients see {sha}; --repair keeps the winner's chain"
                )
            case "gap":
                base = (health.chain[0].base or "(none)")[:12]
                print(f"  GAP: {report.ref} is broken at {base}, fetch fails mid-walk; --repair cleans up")
            case "redundant":
                print(
                    f"  {report.ref}: a full of head {sha} covers {len(health.extra)} old link(s); "
                    "--repair finishes the compaction"
                )
            case _:
                print(
                    f"  GARBAGE: {report.ref} has {len(health.extra)} bundle(s) on no head's chain; "
                    "--repair deletes them"
                )
        for key, reason in sorted(report.deep_bad.items()):
            print(f"    DEEP MISMATCH: {key} ({reason})")
        if repair:
            _render_repair(gcs.repair_ref(repo, report.ref, lock_ttl, deep=deep))
    if not unhealthy:
        print("  All chains healthy.")


def _render_locks(repo: gcs.Repo, stale_locks: list[gcs.LockInfo], clear: bool) -> None:
    print("\nChecking for stale locks...")
    if not stale_locks:
        print("  No stale locks found.")
        return
    for lock in stale_locks:
        print(f"  STALE LOCK: {lock.key} (age: {lock.age:.0f}s, host: {lock.host})")
        if clear:
            removed = gcs.delete_lock(repo, lock)
            print("    Removed." if removed else "    Not removed, lock changed in the meantime.")
    if not clear:
        print("  Run with --clear-locks to remove them.")


def doctor(repo: gcs.Repo, repair: bool, lock_ttl: int, clear_locks: bool, deep: bool) -> None:
    """Chain-aware doctor: single-pass repo snapshot, health report lines, then repair and lock sections."""
    report = gcs.inspect_repo(repo, lock_ttl, deep=deep)
    check_head(repo, report.head, report.refs)
    if not report.refs:
        print("No refs found. Repository appears empty.")
        return

    print(f"\nFound {len(report.refs)} ref(s):")
    for ref_report in report.ref_reports:
        line = _chain_line(ref_report.ref, ref_report.health)
        if ref_report.protected:
            line += " [PROTECTED]"
        print(line)

    _render_chains(repo, report.ref_reports, repair=repair, lock_ttl=lock_ttl, deep=deep)
    _render_locks(repo, report.stale_locks, clear=clear_locks)
    print("\nDone.")


def doctor_cmd(args: argparse.Namespace) -> None:
    repo = gcs.Repo.from_uri(args.uri)
    print(f"Analyzing repository at {args.uri}\n")
    doctor(
        repo,
        repair=args.repair,
        lock_ttl=resolve_lock_ttl(args.lock_ttl),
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
    branch = ref.removeprefix("refs/heads/")
    try:
        gcs.delete_ref_guarded(repo, ref, lock_ttl, require_exists=True)
    except gcs.ProtectedRefError:
        sys.exit(f"Error: branch '{branch}' is protected. Unprotect it first.")
    except gcs.RefNotFoundError:
        sys.exit(f"Branch '{branch}' not found on remote.")
    print(f"Deleted branch: {branch}")


def delete_branch_cmd(args: argparse.Namespace) -> None:
    delete_branch(gcs.Repo.from_uri(args.uri), f"refs/heads/{args.branch}", resolve_lock_ttl(args.lock_ttl))


def _render_compact(result: gcs.CompactResult) -> None:
    sha = result.head_sha[:12] if result.head_sha else "(none)"
    match result.status:
        case "no_head":
            print(f"{result.ref}: skipped, no head found")
        case "already_compact":
            print(f"{result.ref}: already compact (1 full, 0 deltas)")
        case "fork":
            print(f"{result.ref}: skipped, fork ({result.heads_count} heads); run git-gcs doctor")
        case "missing_locally":
            print(f"{result.ref}: local repo lacks tip {sha}; skipping")
        case "dry_run":
            print(
                f"{result.ref}: {chain.format_shape(result.deletes)}, would compact "
                f"{len(result.deletes)} bundles ({result.delete_bytes} bytes) into full {sha}"
            )
        case "head_moved":
            print(
                f"{result.ref}: skipped, head moved during compaction (now {result.reason}); re-run to finish"
            )
        case "lock_lost":
            print(f"{result.ref}: lock lost during upload; deletes skipped, re-run to finish")
        case "compacted":
            print(f"{result.ref}: compacted {len(result.deletes)} bundles into full {sha}")
        case "skipped":
            print(f"{result.ref}: skipped, {result.reason}")


def compact_repo(
    repo: gcs.Repo,
    lock_ttl: int,
    dry_run: bool = False,
    git_repo: LocalGit | None = None,
) -> None:
    """Collapse every ref's chain into one full bundle of its head; never moves a head."""
    results = gcs.compact_repo(repo, git_repo or LocalGit(), lock_ttl, dry_run=dry_run)
    if not results:
        print("No refs found. Repository appears empty.")
        return
    for result in results:
        _render_compact(result)


def compact_cmd(args: argparse.Namespace) -> None:
    repo = gcs.Repo.from_uri(args.uri)
    compact_repo(repo, lock_ttl=resolve_lock_ttl(args.lock_ttl), dry_run=args.dry_run)


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as ex:
        raise argparse.ArgumentTypeError(f"must be an integer, got '{value}'") from ex
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"must be positive, got {parsed}")
    return parsed


def branch_name(value: str) -> str:
    if not gcs.is_valid_ref(f"refs/heads/{value}"):
        raise argparse.ArgumentTypeError(f"invalid branch name '{value}'")
    return value


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-gcs", description="Management tools for git-remote-gcs repositories"
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging to stderr (also via GIT_REMOTE_GCS_VERBOSE=1)",
    )
    subparsers = parser.add_subparsers(required=True)

    doctor_parser = subparsers.add_parser("doctor", help="Diagnose and fix repository issues")
    doctor_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    doctor_parser.add_argument(
        "--repair",
        action="store_true",
        help=(
            "Repair each ref to one healthy minimal chain "
            "(fork winner kept, garbage and broken sub-chains deleted)"
        ),
    )
    doctor_parser.add_argument(
        "--deep",
        action="store_true",
        help="Also cross-check each bundle's header against its key (one range-read per object)",
    )
    doctor_parser.add_argument("--clear-locks", action="store_true", help="Remove locks older than --lock-ttl")
    doctor_parser.add_argument(
        "--lock-ttl",
        type=positive_int,
        default=None,
        help="Lock TTL in seconds for stale lock detection (default: GIT_REMOTE_GCS_LOCK_TTL, or 60)",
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
        "--lock-ttl",
        type=positive_int,
        default=None,
        help="Lock TTL in seconds (default: GIT_REMOTE_GCS_LOCK_TTL, or 60)",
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
    delete_parser.add_argument(
        "--lock-ttl",
        type=positive_int,
        default=None,
        help="Lock TTL in seconds (default: GIT_REMOTE_GCS_LOCK_TTL, or 60)",
    )
    delete_parser.set_defaults(func=delete_branch_cmd)

    return parser


def main() -> None:
    args = create_parser().parse_args()
    init_logging(verbose=args.verbose or env_verbose())
    try:
        args.func(args)
    except (
        ValueError,
        ConfigLoadError,
        gcs.RefLockError,
        GoogleAuthError,
        gcs_exceptions.GoogleAPIError,
        GitError,
        OSError,
    ) as ex:
        logger.debug("command failed", exc_info=ex)
        sys.exit(f"Error: {ex}")


if __name__ == "__main__":
    main()
