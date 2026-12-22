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
from typing import TextIO

from git_gcs import gcs, workflows
from git_gcs.infra import Config, ConfigLoadError, init_logging
from git_gcs.local_git import GitError, LocalGit

logger = logging.getLogger(__name__)

CAPABILITIES = ("push", "fetch", "option")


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
    refs, head = workflows.list_remote_refs(repo)
    lines = [f"{sha} {ref}" for ref, sha in refs.items()]
    if head in refs:
        lines.append(f"@{head} HEAD")
    elif refs:
        lines.append(f"@{next(iter(refs))} HEAD")
    return lines


def push_refspec(
    repo: gcs.Repo,
    local: LocalGit,
    conf: Config,
    uri: str,
    refspec: str,
) -> str:
    force = refspec.startswith("+")
    src, sep, dst = refspec.removeprefix("+").partition(":")
    if not sep or not gcs.is_valid_ref(dst):
        raw_target = dst or refspec
        target = to_one_line(raw_target) if raw_target else ""
        return f"error {target} invalid refspec" if target else "error invalid refspec"

    try:
        if src:
            workflows.push_ref(repo, local, conf, src, dst, force=force)
        else:
            logger.debug("deleting remote ref %s", dst)
            workflows.delete_ref(repo, dst, conf.lock_ttl)
    except gcs.RefLockError as ex:
        msg = to_one_line(
            f"{ex}. Another client may be pushing. If this persists beyond "
            f"{conf.lock_ttl}s, run git-gcs doctor {uri} --clear-locks --lock-ttl {conf.lock_ttl}"
        )
        return f'error {dst} "{msg}"'
    except gcs.ProtectedRefError:
        return f"error {dst} branch is protected"
    except (
        workflows.PushRejectedError,
        GitError,
        gcs.StorageError,
        OSError,
    ) as ex:
        logger.debug("push of %s failed", dst, exc_info=ex)
        return f"error {dst} {to_one_line(ex)}"
    return f"ok {dst}"


def option_cmd(line: str) -> str:
    _, name, value = (line.split(" ", 2) + ["", ""])[:3]
    if name != "verbosity" or not (value.isascii() and value.isdigit()):
        return "unsupported"
    init_logging(verbose=int(value) >= 2)
    return "ok"


def reply(out: TextIO, lines: list[str]) -> None:
    out.write("".join(f"{line}\n" for line in lines))
    out.flush()


def run(
    repo: gcs.Repo,
    local: LocalGit,
    conf: Config,
    uri: str,
    stdin: TextIO,
    stdout: TextIO,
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
                    workflows.fetch_ref(repo, local, ref, sha, bundles.get(ref, []), uri)
                reply(stdout, [""])
            case "push":
                refspecs = [
                    push_line.split(" ", 1)[1] if " " in push_line else ""
                    for push_line in read_batch(line, stdin)
                ]
                reply(stdout, [*(push_refspec(repo, local, conf, uri, r) for r in refspecs), ""])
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
        run(repo, LocalGit(), conf, uri, sys.stdin, sys.stdout)
    except (
        ConfigLoadError,
        ValueError,
        workflows.FetchError,
        gcs.StorageError,
        GitError,
        OSError,
    ) as ex:
        logger.debug("remote helper failed", exc_info=ex)
        sys.exit(f"git-remote-gcs: {ex}")


if __name__ == "__main__":
    main()
