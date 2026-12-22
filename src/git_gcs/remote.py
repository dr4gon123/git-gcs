"""
Git remote helper for Google Cloud Storage.

Implements the gitremote-helpers(7) protocol:
    capabilities  -> push, fetch, option
    option        -> verbosity
    list          -> list remote refs and HEAD
    fetch         -> download and unbundle a ref's bundle chain
    push          -> bundle and upload refs (delta on fast-forward, full on reset/auto-compaction)
"""

import logging
import sys
import tempfile
from pathlib import Path
from typing import TextIO

from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError

from git_gcs import chain, gcs
from git_gcs.chain import Bundle
from git_gcs.infra import Config, ConfigLoadError, init_logging
from git_gcs.local_git import BundleApplyError, GitError, LocalGit

logger = logging.getLogger(__name__)

CAPABILITIES = ("push", "fetch", "option")


class PushRejectedError(Exception):
    pass


class FetchError(Exception):
    pass


def to_one_line(value: BaseException | str) -> str:
    # git reads one status line per ref; multi-line messages or raw quotes break protocol framing
    text = str(value)
    cleaned = " ".join(text.replace('"', "'").split())
    return cleaned or (type(value).__name__ if isinstance(value, BaseException) else "error")


def read_batch(first_line: str, stdin: TextIO) -> list[str]:
    lines = [first_line]
    while line := stdin.readline().strip():
        lines.append(line)
    return lines


def list_cmd(repo: gcs.Repo) -> list[str]:
    refs = gcs.list_refs(repo)
    head = gcs.get_head(repo)
    lines = [f"{sha} {ref}" for ref, sha in refs.items()]
    if head in refs:
        lines.append(f"@{head} HEAD")
    elif refs:
        lines.append(f"@{next(iter(refs))} HEAD")
    return lines


def fetch_ref(
    repo: gcs.Repo,
    ref: str,
    sha: str,
    bundles: list[Bundle],
    uri: str,
    git_repo: LocalGit | None = None,
) -> None:
    """Make the objects for `sha` available locally; git updates the real refs after the batch."""
    if not gcs.is_valid_ref(ref) or not chain.SHA_RE.fullmatch(sha):
        raise FetchError(f"refusing to fetch invalid ref '{ref}' ({sha})")
    local = git_repo or LocalGit()
    logger.debug("fetching %s (%s)", ref, sha)
    if local.has_object(sha):  # fast path: head present => the whole chain's history is present
        return
    links = chain.bundle_chain(bundles, sha)  # oldest -> newest; a full of the head beats the links
    if not links:  # e.g. a concurrent force push moved the head between listing and fetch
        raise FetchError(f"chain for {ref} is broken at {sha}; run git-gcs doctor {uri}")
    missing_shas = local.missing_objects([link.sha for link in links])
    first_missing = next((i for i, link in enumerate(links) if link.sha in missing_shas), len(links))
    needed = links[first_missing:]  # object-based: history shared with other fetched refs skips for free

    with tempfile.TemporaryDirectory() as tmpdir:
        staged = [(link, Path(tmpdir) / f"{link.sha}.bundle") for link in needed]
        key_to_sha = {link.key: link.sha for link, _ in staged}
        try:
            gcs.download_blobs(repo, [(link.key, path) for link, path in staged])
        except gcs.BlobDownloadError as ex:
            bad_sha = key_to_sha.get(ex.key, sha)
            raise FetchError(f"chain for {ref} is broken at {bad_sha}; run git-gcs doctor {uri}") from ex

        try:
            local.apply_bundles([(link.sha, path) for link, path in staged])
        except BundleApplyError as ex:
            logger.debug("fetch of %s failed", ref, exc_info=ex)
            raise FetchError(f"chain for {ref} is broken at {ex.sha}; run git-gcs doctor {uri}") from ex


def _check_lock(repo: gcs.Repo, lock: gcs.Lock, ttl: int) -> None:
    if not gcs.holds_lock(repo, lock):
        raise gcs.RefLockError(f"lock expired during upload (ttl {ttl}s), keeping old bundles")


def _ensure_head(repo: gcs.Repo, dst: str) -> None:
    """HEAD bookkeeping (spec §3 step 8), under the lock: every successful push — no-op, delta
    or full reset — leaves dst as HEAD when HEAD is unset."""
    if gcs.get_head(repo) is None:
        gcs.set_head(repo, dst)


def _needs_pre_lock_full(
    local: LocalGit, bundles: list[Bundle], sha: str, force: bool, max_chain: int
) -> bool:
    pre_head = chain.pick_head(bundles)
    if force or pre_head is None:
        return True
    return chain.reaches_chain_limit(bundles, max_chain) and local.is_ancestor(pre_head.sha, sha)


def _push_under_lock(
    repo: gcs.Repo,
    conf: Config,
    local: LocalGit,
    dst: str,
    sha: str,
    force: bool,
    tmpdir: Path,
    full: Path | None,
) -> None:
    full_path = tmpdir / f"{sha}.bundle"
    with gcs.ref_lock(repo, dst, conf.lock_ttl) as lock:
        # Classified under the lock, otherwise two concurrent pushes both pass and the second wins.
        bundles = gcs.list_all_bundles(repo)  # one listing for the whole classification
        refs = chain.head_refs(bundles)
        head = refs.get(dst)
        if force and gcs.is_protected(repo, dst):
            raise PushRejectedError("branch is protected, force push not allowed")
        if conflict := next((r for r in refs if gcs.is_nested(r, dst)), None):
            raise PushRejectedError(f"conflicts with existing ref {conflict}")
        if head == sha:
            _ensure_head(repo, dst)  # a successful push keeps HEAD bookkeeping exact
            return  # no-op: upload nothing (a forced no-op can't bundle either, empty range)
        if head and not force and not local.is_ancestor(head, sha):
            raise PushRejectedError("non-fast-forward update, use --force to override")
        dst_bundles = bundles.get(dst, [])
        if (
            head is None
            or force
            or chain.chain_gaps(dst_bundles)
            or (full is not None and chain.reaches_chain_limit(dst_bundles, conf.max_chain))
        ):
            if full is None:
                full = local.create_full_bundle(sha, full_path)
            new_key = gcs.upload_bundle(repo, dst, sha, full)
            _check_lock(repo, lock, conf.lock_ttl)
            gcs.delete_blobs(repo, [b.key for b in dst_bundles if b.key != new_key])
        else:  # fast-forward: append one delta link, delete nothing
            delta = local.create_delta_bundle(head, sha, tmpdir / f"{head}-{sha}.bundle")
            gcs.upload_bundle(repo, dst, sha, delta, base=head)
            _check_lock(repo, lock, conf.lock_ttl)
        _ensure_head(repo, dst)


def push_ref(
    repo: gcs.Repo,
    conf: Config,
    src: str,
    dst: str,
    force: bool,
    git_repo: LocalGit | None = None,
) -> None:
    local = git_repo or LocalGit()
    sha = local.rev_parse(src)
    logger.debug("pushing %s -> %s (%s)", src, dst, sha)
    with tempfile.TemporaryDirectory() as tmpdir_name:
        tmpdir = Path(tmpdir_name)
        # Fulls are the slow part and do not depend on remote state: build one pre-lock when the
        # push can already tell it will need one — a chain reset (force, new branch) or an
        # auto-compaction (fast-forward that would reach the chain limit; spec §3 step 3, §5).
        pre_bundles = gcs.list_ref_bundles(repo, dst)
        full = (
            local.create_full_bundle(sha, tmpdir / f"{sha}.bundle")
            if _needs_pre_lock_full(local, pre_bundles, sha, force, conf.max_chain)
            else None
        )
        _push_under_lock(repo, conf, local, dst, sha, force, tmpdir, full)


def delete_remote_ref(repo: gcs.Repo, conf: Config, dst: str) -> None:
    logger.debug("deleting remote ref %s", dst)
    try:
        gcs.delete_ref_guarded(repo, dst, conf.lock_ttl)
    except gcs.ProtectedRefError as ex:
        raise PushRejectedError("branch is protected") from ex


def push_refspec(
    repo: gcs.Repo,
    conf: Config,
    uri: str,
    refspec: str,
    git_repo: LocalGit | None = None,
) -> str:
    force = refspec.startswith("+")
    src, sep, dst = refspec.removeprefix("+").partition(":")
    if not sep or not gcs.is_valid_ref(dst):
        raw_target = dst or refspec
        target = to_one_line(raw_target) if raw_target else ""
        return f"error {target} invalid refspec"

    try:
        if src:
            push_ref(repo, conf, src, dst, force, git_repo=git_repo)
        else:
            delete_remote_ref(repo, conf, dst)
    except gcs.RefLockError as ex:
        msg = to_one_line(
            f"{ex}. Another client may be pushing. If this persists beyond "
            f"{conf.lock_ttl}s, run git-gcs doctor {uri} --clear-locks --lock-ttl {conf.lock_ttl}"
        )
        return f'error {dst} "{msg}"'
    except (
        PushRejectedError,
        GitError,
        gcs_exceptions.GoogleAPIError,
        OSError,
    ) as ex:
        logger.debug("push of %s failed", dst, exc_info=ex)
        return f"error {dst} {to_one_line(ex)}"
    return f"ok {dst}"


def option_cmd(line: str) -> str:
    _, name, value = (line.split(" ", 2) + ["", ""])[:3]
    if name != "verbosity" or not value.isdigit():
        return "unsupported"
    init_logging(verbose=int(value) >= 2)
    return "ok"


def reply(out: TextIO, lines: list[str]) -> None:
    out.write("".join(f"{line}\n" for line in lines))
    out.flush()


def run(
    repo: gcs.Repo,
    conf: Config,
    uri: str,
    stdin: TextIO,
    stdout: TextIO,
    git_repo: LocalGit | None = None,
) -> None:
    while line := stdin.readline().strip():
        logger.debug("command: %s", line)
        match line.split(" ", 1)[0]:
            case "capabilities":
                reply(stdout, [*CAPABILITIES, ""])
            case "option":
                reply(stdout, [option_cmd(line)])
            case "list":
                reply(stdout, [*list_cmd(repo), ""])
            case "fetch":
                bundles = gcs.list_all_bundles(repo)  # one listing per fetch batch, never per-ref re-lists
                for fetch_line in read_batch(line, stdin):
                    _, sha, ref = (fetch_line.split() + ["", ""])[:3]
                    fetch_ref(repo, ref, sha, bundles.get(ref, []), uri, git_repo=git_repo)
                reply(stdout, [""])
            case "push":
                refspecs = [
                    push_line.split(" ", 1)[1] if " " in push_line else ""
                    for push_line in read_batch(line, stdin)
                ]
                reply(stdout, [*(push_refspec(repo, conf, uri, r, git_repo=git_repo) for r in refspecs), ""])
            case _:
                raise ValueError(f"unknown command: {line}")


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit("Usage: git-remote-gcs <remote-name> <url>")
    uri = sys.argv[2]

    try:
        conf = Config.from_env()
        init_logging(conf.verbose)
        repo = gcs.Repo.from_uri(uri)
        run(repo, conf, uri, sys.stdin, sys.stdout)
    except (
        ConfigLoadError,
        ValueError,
        FetchError,
        GoogleAuthError,
        gcs_exceptions.GoogleAPIError,
        GitError,
        OSError,
    ) as ex:
        logger.debug("remote helper failed", exc_info=ex)
        sys.exit(f"git-remote-gcs: {ex}")


if __name__ == "__main__":
    main()
