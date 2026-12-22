import argparse
import logging
import sys
from collections.abc import Callable, Mapping, Sequence

from git_gcs import gcs, workflows
from git_gcs.chain import Bundle, ChainHealth
from git_gcs.infra import (
    ConfigLoadError,
    env_verbose,
    init_logging,
    parse_positive_int,
    resolve_lock_ttl,
)
from git_gcs.local_git import GitError, LocalGit

logger = logging.getLogger(__name__)


def _branch_ref(branch: str) -> str:
    return f"refs/heads/{branch}"


def format_shape(bundles: Sequence[Bundle]) -> str:
    """`N full(s) + M delta(s)` — a chain's shape, as report lines spell it (spec §5, §7)."""
    fulls = sum(b.kind == "full" for b in bundles)
    deltas = len(bundles) - fulls
    return f"{fulls} full{'s' if fulls != 1 else ''} + {deltas} delta{'s' if deltas != 1 else ''}"


def _short_sha(sha: str | None) -> str:
    return sha[:12] if sha else "(none)"


def _chain_line(ref: str, health: ChainHealth) -> str:
    """Report line per spec §7: `ref -> head [chain: N full(s) + M delta(s)]`; a fork names the
    winner explicitly, since what clients see is a pick_newest decision, not a structural given."""
    sha = _short_sha(health.winner.sha if health.winner else None)
    line = f"  {ref} -> {sha} [chain: {format_shape(health.chain)}]"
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
    if not refs:
        return
    choices = sorted(refs)
    for i, ref in enumerate(choices):
        print(f"  [{i}] {ref}")
    try:
        choice = input("Select new HEAD ref number (or Enter to skip): ").strip()
        if choice:
            selected = choices[int(choice)]
            gcs.set_head(repo, selected)
            print(f"HEAD updated to {selected}")
    except (ValueError, IndexError, EOFError):
        pass


def _render_repair(outcome: workflows.RepairOutcome) -> None:
    match outcome:
        case workflows.RepairSkipped(reason=reason):
            print(f"    Skipped: {reason}")
        case workflows.RepairLockLost():
            print("    Lock lost during repair; deletes skipped, re-run to finish")
        case workflows.NothingToRepair():
            print("    Nothing to repair")
        case workflows.GapRemaining(health=health, deleted_keys=deleted_keys):
            for key in deleted_keys:
                print(f"    Deleting: {key}")
            if deleted_keys:
                print(f"    Deleted {len(deleted_keys)} broken bundle(s); next push self-heals")
            sha = _short_sha(health.winner.sha if health.winner else None)
            print(f"    Head {sha} is unreachable (gap), not fixable; next push self-heals")
        case workflows.Repaired(health=health, deleted_keys=deleted_keys):
            for key in deleted_keys:
                print(f"    Deleting: {key}")
            sha = _short_sha(health.winner.sha if health.winner else None)
            deleted = len(deleted_keys)
            match health.state:
                case "fork":
                    print(f"    Kept fork winner {sha}, deleted {deleted} other bundle(s)")
                case "redundant":
                    print(f"    Finished the compaction: deleted {deleted} covered link(s)")
                case _:
                    tail = "; next push self-heals" if health.winner is None else ""
                    print(f"    Deleted {deleted} garbage bundle(s){tail}")


def _unhealthy_message(report: workflows.RefReport) -> str:
    health = report.health
    sha = _short_sha(health.winner.sha if health.winner else None)
    match health.state:
        case "fork":
            return (
                f"  FORK: {report.ref} has {health.heads_count} heads, "
                f"clients see {sha}; --repair keeps the winner's chain"
            )
        case "gap":
            base = _short_sha(health.gap_base)
            return f"  GAP: {report.ref} is broken at {base}, fetch fails mid-walk; --repair cleans up"
        case "redundant":
            return (
                f"  {report.ref}: a full of head {sha} covers {len(health.extra)} old link(s); "
                "--repair finishes the compaction"
            )
        case _:
            return (
                f"  GARBAGE: {report.ref} has {len(health.extra)} bundle(s) on no head's chain; "
                "--repair deletes them"
            )


def _render_chains(
    reports: Sequence[workflows.RefReport],
    repairs: Mapping[str, workflows.RepairOutcome],
) -> None:
    print("\nChecking bundle chains...")
    if not reports:
        print("  No bundles found.")
        return
    unhealthy = False
    for report in reports:
        if report.health.state == "healthy":
            continue
        unhealthy = True
        print(_unhealthy_message(report))
        for key, reason in sorted(report.deep_bad.items()):
            print(f"    DEEP MISMATCH: {key} ({reason})")
        if report.ref in repairs:
            _render_repair(repairs[report.ref])
    if not unhealthy:
        print("  All chains healthy.")


def _render_locks(
    stale_locks: Sequence[gcs.LockInfo],
    cleared_locks: Sequence[workflows.LockClearResult],
    *,
    clear: bool,
) -> None:
    print("\nChecking for stale locks...")
    if not stale_locks:
        print("  No stale locks found.")
        return
    cleared_by_key = {item.lock.key: item.removed for item in cleared_locks}
    for lock in stale_locks:
        print(f"  STALE LOCK: {lock.key} (age: {lock.age:.0f}s, host: {lock.host})")
        if clear:
            removed = cleared_by_key.get(lock.key, False)
            print("    Removed." if removed else "    Not removed, lock changed in the meantime.")
    if not clear:
        print("  Run with --clear-locks to remove them.")


def doctor(repo: gcs.Repo, repair: bool, lock_ttl: int, clear_locks: bool, deep: bool) -> None:
    """Chain-aware doctor: single-pass repo snapshot, health report lines, then repair and lock sections."""
    run = workflows.run_doctor(repo, lock_ttl, repair=repair, clear_locks=clear_locks, deep=deep)
    check_head(repo, run.report.head, run.report.refs)
    if not run.report.ref_reports:
        print("No refs found. Repository appears empty.")
    else:
        print(f"\nFound {len(run.report.ref_reports)} ref(s):")
        for ref_report in run.report.ref_reports:
            line = _chain_line(ref_report.ref, ref_report.health)
            if ref_report.protected:
                line += " [PROTECTED]"
            print(line)
        _render_chains(run.report.ref_reports, run.repairs)

    _render_locks(run.report.stale_locks, run.cleared_locks, clear=clear_locks)
    print("\nDone.")


def doctor_cmd(
    args: argparse.Namespace,
    repo_factory: Callable[[str], gcs.Repo] = gcs.Repo.from_uri,
) -> None:
    lock_ttl = resolve_lock_ttl(args.lock_ttl)
    repo = repo_factory(args.uri)
    print(f"Analyzing repository at {args.uri}\n")
    doctor(
        repo,
        repair=args.repair,
        lock_ttl=lock_ttl,
        clear_locks=args.clear_locks,
        deep=args.deep,
    )


def protect_cmd(
    args: argparse.Namespace,
    repo_factory: Callable[[str], gcs.Repo] = gcs.Repo.from_uri,
) -> None:
    gcs.protect_ref(repo_factory(args.uri), _branch_ref(args.branch))
    print(f"Protected branch: {args.branch}")


def unprotect_cmd(
    args: argparse.Namespace,
    repo_factory: Callable[[str], gcs.Repo] = gcs.Repo.from_uri,
) -> None:
    gcs.unprotect_ref(repo_factory(args.uri), _branch_ref(args.branch))
    print(f"Unprotected branch: {args.branch}")


def delete_branch(repo: gcs.Repo, branch: str, lock_ttl: int) -> None:
    """Delete a remote branch: the ref's whole bundle chain, under the ref lock."""
    workflows.delete_ref(repo, _branch_ref(branch), lock_ttl, require_exists=True)
    print(f"Deleted branch: {branch}")


def delete_branch_cmd(
    args: argparse.Namespace,
    repo_factory: Callable[[str], gcs.Repo] = gcs.Repo.from_uri,
) -> None:
    lock_ttl = resolve_lock_ttl(args.lock_ttl)
    delete_branch(repo_factory(args.uri), args.branch, lock_ttl)


def _render_compact(outcome: workflows.CompactOutcome) -> None:
    match outcome:
        case workflows.NoHead(ref=ref):
            print(f"{ref}: skipped, no head found")
        case workflows.AlreadyCompact(ref=ref, bundles=bundles):
            print(f"{ref}: already compact ({format_shape(bundles)})")
        case workflows.ForkSkipped(ref=ref, heads_count=heads_count):
            print(f"{ref}: skipped, fork ({heads_count} heads); run git-gcs doctor")
        case workflows.MissingLocally(ref=ref, head_sha=head_sha):
            print(f"{ref}: local repo lacks tip {head_sha[:12]}; skipping")
        case workflows.CompactDryRun(
            ref=ref,
            head_sha=head_sha,
            chain_bundles=chain_bundles,
            deletes=deletes,
        ):
            print(
                f"{ref}: {format_shape(chain_bundles)}, would compact "
                f"{len(deletes)} bundles ({outcome.delete_bytes} bytes) into full {head_sha[:12]}"
            )
        case workflows.HeadMoved(ref=ref, new_head_sha=new_head_sha):
            new_sha = _short_sha(new_head_sha)
            print(f"{ref}: skipped, head moved during compaction (now {new_sha}); re-run to finish")
        case workflows.CompactLockLost(ref=ref):
            print(f"{ref}: lock lost during upload; deletes skipped, re-run to finish")
        case workflows.Compacted(ref=ref, head_sha=head_sha, deletes=deletes):
            print(
                f"{ref}: compacted {len(deletes)} bundles "
                f"({outcome.delete_bytes} bytes) into full {head_sha[:12]}"
            )
        case workflows.CompactSkipped(ref=ref, reason=reason):
            print(f"{ref}: skipped, {reason}")


def compact_cmd(
    args: argparse.Namespace,
    local: LocalGit,
    repo_factory: Callable[[str], gcs.Repo] = gcs.Repo.from_uri,
) -> None:
    lock_ttl = resolve_lock_ttl(args.lock_ttl)
    outcomes = workflows.compact_repo(repo_factory(args.uri), local, lock_ttl, dry_run=args.dry_run)
    if not outcomes:
        print("No refs found. Repository appears empty.")
        return
    for outcome in outcomes:
        _render_compact(outcome)


def _lock_ttl_arg(value: str) -> int:
    try:
        return parse_positive_int(value, "--lock-ttl")
    except ConfigLoadError as ex:
        raise argparse.ArgumentTypeError(str(ex)) from ex


def branch_name(value: str) -> str:
    if value.startswith("refs/") or not gcs.is_valid_ref(_branch_ref(value)):
        raise argparse.ArgumentTypeError(f"invalid branch name '{value}'")
    return value


def _add_lock_ttl_argument(
    parser: argparse.ArgumentParser,
    help_text: str = "Lock TTL in seconds (default: GIT_REMOTE_GCS_LOCK_TTL, or 60)",
) -> None:
    parser.add_argument("--lock-ttl", type=_lock_ttl_arg, default=None, help=help_text)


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
    subparsers = parser.add_subparsers(required=True, dest="command")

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
    _add_lock_ttl_argument(
        doctor_parser,
        "Lock TTL in seconds for stale lock detection (default: GIT_REMOTE_GCS_LOCK_TTL, or 60)",
    )

    compact_parser = subparsers.add_parser(
        "compact",
        help="Collapse each ref's bundle chain into a single full bundle "
        "(run from a clone that has the refs you want to compact)",
    )
    compact_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    compact_parser.add_argument(
        "--dry-run", action="store_true", help="Report chains without uploading or deleting"
    )
    _add_lock_ttl_argument(compact_parser)

    protect_parser = subparsers.add_parser("protect", help="Protect a branch")
    protect_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    protect_parser.add_argument("branch", type=branch_name, help="Branch name to protect")

    unprotect_parser = subparsers.add_parser("unprotect", help="Unprotect a branch")
    unprotect_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    unprotect_parser.add_argument("branch", type=branch_name, help="Branch name to unprotect")

    delete_parser = subparsers.add_parser("delete-branch", help="Delete a remote branch")
    delete_parser.add_argument("uri", help="GCS URI (gcs://bucket/prefix)")
    delete_parser.add_argument("-b", "--branch", type=branch_name, required=True, help="Branch to delete")
    _add_lock_ttl_argument(delete_parser)

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    repo_factory: Callable[[str], gcs.Repo] = gcs.Repo.from_uri,
    git_repo: LocalGit | None = None,
) -> None:
    args = create_parser().parse_args(argv)
    init_logging(verbose=args.verbose or env_verbose())
    try:
        match args.command:
            case "doctor":
                doctor_cmd(args, repo_factory=repo_factory)
            case "compact":
                local = git_repo if git_repo is not None else LocalGit()
                compact_cmd(args, local, repo_factory=repo_factory)
            case "protect":
                protect_cmd(args, repo_factory=repo_factory)
            case "unprotect":
                unprotect_cmd(args, repo_factory=repo_factory)
            case "delete-branch":
                delete_branch_cmd(args, repo_factory=repo_factory)
    except (
        ValueError,
        ConfigLoadError,
        gcs.RefLockError,
        gcs.ProtectedRefError,
        gcs.RefNotFoundError,
        gcs.StorageError,
        GitError,
        OSError,
    ) as ex:
        logger.debug("command failed", exc_info=ex)
        sys.exit(f"Error: {ex}")


if __name__ == "__main__":
    main()
