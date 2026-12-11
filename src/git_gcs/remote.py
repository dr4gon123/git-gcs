"""
Git remote helper for Google Cloud Storage, see https://git-scm.com/docs/gitremote-helpers

Usage:
    git remote add origin gcs://my-bucket/my-repo
    git push origin main
    git clone gcs://my-bucket/my-repo
"""

import logging
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import TextIO

from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError

from git_gcs import gcs
from git_gcs.infra import Config, ConfigLoadError, init_logging

logger = logging.getLogger(__name__)

CAPABILITIES = ["push", "fetch", "option"]


class PushRejectedError(Exception):
    pass


class FetchError(Exception):
    pass


def git(*args: str) -> str:
    logger.debug("running git %s", " ".join(args))
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


def is_ancestor(ancestor: str, descendant: str) -> bool:
    res = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant], capture_output=True, check=False
    )
    return res.returncode == 0


def has_object(sha: str) -> bool:
    res = subprocess.run(["git", "cat-file", "-e", sha], capture_output=True, check=False)
    return res.returncode == 0


def to_one_line(ex: BaseException) -> str:
    # git reads one status line per ref; a multi-line message would break the protocol
    return " ".join(str(ex).split()) or type(ex).__name__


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


def fetch_ref(repo: gcs.Repo, ref: str, sha: str, bundles: list[gcs.Bundle], uri: str) -> None:
    """Make the objects for `sha` available locally; git updates the real refs after the batch."""
    if not gcs.is_valid_ref(ref) or not gcs.SHA_RE.fullmatch(sha):
        raise FetchError(f"refusing to fetch invalid ref '{ref}' ({sha})")
    logger.debug("fetching %s (%s)", ref, sha)
    if has_object(sha):  # fast path: head present => the whole chain's history is present
        return
    chain = gcs.bundle_chain(bundles, sha)  # oldest -> newest; a full of the head beats the links
    if not chain:  # e.g. a concurrent force push moved the head between listing and fetch
        raise FetchError(f"chain for {ref} is broken at {sha}; run git-gcs doctor {uri}")
    missing = next((i for i, link in enumerate(chain) if not has_object(link.sha)), len(chain))
    needed = chain[missing:]  # object-based: history shared with other fetched refs skips for free

    with tempfile.TemporaryDirectory() as tmpdir:
        paths: list[Path] = []
        for link in needed:  # download oldest -> newest before applying anything
            path = Path(tmpdir) / f"{link.sha}.bundle"
            try:
                gcs.download_blob(repo, link.key, path)
            except gcs_exceptions.GoogleAPIError as ex:
                raise FetchError(f"chain for {ref} is broken at {link.sha}; run git-gcs doctor {uri}") from ex
            paths.append(path)

        # The scratch ref makes the next link's verify connectedness walk pass (plain unbundle
        # writes no refs; git >= 2.40 fails with "not connected" without one).
        scratch = f"refs/gcs-temp/fetch-{uuid.uuid4().hex}"
        try:
            for link, path in zip(needed, paths):  # strictly in order
                try:
                    git("bundle", "verify", str(path))
                    git("bundle", "unbundle", str(path))
                    git("update-ref", scratch, link.sha)
                except subprocess.CalledProcessError as ex:
                    logger.debug("fetch of %s failed", ref, exc_info=ex)
                    raise FetchError(
                        f"chain for {ref} is broken at {link.sha}; run git-gcs doctor {uri}"
                    ) from ex
        finally:
            git("update-ref", "-d", scratch)  # no-op when the failure preceded the first link


def _check_lock(repo: gcs.Repo, lock: gcs.Lock, ttl: int) -> None:
    if not gcs.holds_lock(repo, lock):
        raise gcs.RefLockError(f"lock expired during upload (ttl {ttl}s), keeping old bundles")


def _bundle_full(tmpdir: Path, pin: str, sha: str) -> Path:
    path = Path(tmpdir) / f"{sha}.bundle"
    git("bundle", "create", str(path), pin)
    return path


def _reaches_chain_limit(bundles: list[gcs.Bundle], max_chain: int) -> bool:
    """Whether one more delta would reach the auto-compaction threshold (spec §5, §8).

    The metric is the ref's delta count; max_chain <= 0 disables auto-compaction.
    """
    return max_chain > 0 and sum(1 for b in bundles if b.kind == "delta") + 1 >= max_chain


def _ensure_head(repo: gcs.Repo, dst: str) -> None:
    """HEAD bookkeeping (spec §3 step 8), under the lock: every successful push — no-op, delta
    or full reset — leaves dst as HEAD when HEAD is unset."""
    if gcs.get_head(repo) is None:
        gcs.set_head(repo, dst)


def push_ref(repo: gcs.Repo, conf: Config, src: str, dst: str, force: bool) -> None:
    sha = git("rev-parse", "--verify", src)
    logger.debug("pushing %s -> %s (%s)", src, dst, sha)
    # Pin the tip before bundling: bundle create refuses bare-SHA positive ends, and the branch
    # could move between rev-parse and bundling (the bundle must match the sha in its key).
    pin = f"refs/gcs-temp/push-{uuid.uuid4().hex}"
    git("update-ref", pin, sha)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            # Fulls are the slow part and do not depend on remote state: build one pre-lock when the
            # push can already tell it will need one — a chain reset (force, new branch) or an
            # auto-compaction (fast-forward that would reach the chain limit; spec §3 step 3, §5).
            # One build serves both. Deltas need the confirmed head and are tiny, so they are
            # bundled under the lock. Reads need no lock.
            pre_bundles = gcs.list_ref_bundles(repo, dst)
            pre_head = gcs.pick_head(pre_bundles)
            if force or pre_head is None:
                full = _bundle_full(tmpdir, pin, sha)
            elif _reaches_chain_limit(pre_bundles, conf.max_chain) and is_ancestor(pre_head.sha, sha):
                full = _bundle_full(tmpdir, pin, sha)  # speculative: the push may become the compaction
            else:
                full = None

            with gcs.ref_lock(repo, dst, conf.lock_ttl) as lock:
                # Classified under the lock, otherwise two concurrent pushes both pass and the second wins.
                bundles = gcs.list_all_bundles(repo)  # one listing for the whole classification
                refs = gcs.head_refs(bundles)
                head = refs.get(dst)
                if force and gcs.is_protected(repo, dst):
                    raise PushRejectedError("branch is protected, force push not allowed")
                if conflict := next((r for r in refs if gcs.is_nested(r, dst)), None):
                    raise PushRejectedError(f"conflicts with existing ref {conflict}")
                if head == sha:
                    _ensure_head(repo, dst)  # a successful push keeps HEAD bookkeeping exact
                    return  # no-op: upload nothing (a forced no-op can't bundle either, empty range)
                if head and not force and not is_ancestor(head, sha):
                    raise PushRejectedError("non-fast-forward update, use --force to override")
                dst_bundles = bundles.get(dst, [])
                # A fast-forward whose speculative full exists and whose threshold still holds
                # against the fresh listing becomes the compaction itself (spec §3 step 6b, §5):
                # the same upload-then-delete as a reset, but no delta is uploaded at all. A stale
                # guess (the chain changed under us) falls through to the normal delta push.
                if (
                    head is None
                    or force
                    or gcs.chain_gaps(dst_bundles)
                    or (full is not None and _reaches_chain_limit(dst_bundles, conf.max_chain))
                ):
                    # full reset or auto-compaction: upload a full, then wipe the rest of the old
                    # chain. The pre-lock read cannot always predict a reset (self-heal, state
                    # changed under us) — rebuild when no full was built pre-lock.
                    if full is None:
                        full = _bundle_full(tmpdir, pin, sha)
                    new_key = gcs.upload_bundle(repo, dst, sha, full)
                    _check_lock(repo, lock, conf.lock_ttl)
                    for bundle in dst_bundles:  # upload-then-delete: a crash leaves a fork, never a gap
                        if bundle.key != new_key:
                            gcs.delete_blob(repo, bundle.key)
                else:  # fast-forward: append one delta link, delete nothing
                    delta = Path(tmpdir) / f"{head}-{sha}.bundle"
                    git("bundle", "create", str(delta), f"{head}..{pin}")
                    gcs.upload_bundle(repo, dst, sha, delta, base=head)
                    _check_lock(repo, lock, conf.lock_ttl)
                _ensure_head(repo, dst)
    finally:
        git("update-ref", "-d", pin)  # no-op if the pin was never created


def delete_remote_ref(repo: gcs.Repo, conf: Config, dst: str) -> None:
    logger.debug("deleting remote ref %s", dst)
    with gcs.ref_lock(repo, dst, conf.lock_ttl):
        if gcs.is_protected(repo, dst):
            raise PushRejectedError("branch is protected")
        gcs.delete_ref(repo, dst)


def push_refspec(repo: gcs.Repo, conf: Config, uri: str, refspec: str) -> str:
    force = refspec.startswith("+")
    src, sep, dst = refspec.removeprefix("+").partition(":")
    if not sep or not gcs.is_valid_ref(dst):
        return f"error {dst or refspec} invalid refspec"

    try:
        if src:
            push_ref(repo, conf, src, dst, force)
        else:
            delete_remote_ref(repo, conf, dst)
    except gcs.RefLockError as ex:
        return (
            f'error {dst} "{to_one_line(ex)}. Another client may be pushing. If this persists beyond '
            f'{conf.lock_ttl}s, run git-gcs doctor {uri} --clear-locks --lock-ttl {conf.lock_ttl}"'
        )
    except (
        PushRejectedError,
        subprocess.CalledProcessError,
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
    if int(value) >= 2:
        init_logging(verbose=True)
    return "ok"


def reply(out: TextIO, lines: list[str]) -> None:
    out.write("".join(f"{line}\n" for line in lines))
    out.flush()


def run(repo: gcs.Repo, conf: Config, uri: str, stdin: TextIO, stdout: TextIO) -> None:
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
                    fetch_ref(repo, ref, sha, bundles.get(ref, []), uri)
                reply(stdout, [""])
            case "push":
                refspecs = [push_line.split(" ", 1)[1] for push_line in read_batch(line, stdin)]
                reply(stdout, [*(push_refspec(repo, conf, uri, r) for r in refspecs), ""])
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
    except (ConfigLoadError, ValueError, FetchError, GoogleAuthError) as ex:
        sys.exit(f"git-remote-gcs: {ex}")


if __name__ == "__main__":
    main()
