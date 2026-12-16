"""Local git subprocess seam and git bundle v2 header parsing.

Encapsulates working directory, option-injection guards, stderr surfacing, pinned temp-ref
lifecycles, batched object checks, and pure bundle-header inspection.
"""

import logging
import re
import subprocess
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from git_gcs.chain import Bundle

logger = logging.getLogger(__name__)

SHA_RE = re.compile(r"[0-9a-f]{40}")


class GitError(Exception):
    """A local git command failed; preserves git's stderr diagnostic."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        self.args_list = tuple(args)
        self.returncode = returncode
        self.stderr = stderr.strip()
        cmd = "git " + " ".join(args)
        detail = f": {self.stderr}" if self.stderr else f" (exit {returncode})"
        super().__init__(f"{cmd} failed{detail}")


class BundleApplyError(Exception):
    """A specific link in a bundle chain failed verification or unbundling."""

    def __init__(self, sha: str, cause: GitError) -> None:
        self.sha = sha
        self.cause = cause
        super().__init__(f"bundle {sha[:12]} failed: {cause}")


def parse_bundle_header(raw: bytes) -> tuple[list[str], list[str]]:
    """Parse (prerequisite shas, ref shas) from a git bundle v2 plain-text header.

    Reads only lines before the blank line separating the header from the binary PACK;
    the ref *name* is not returned (pinned temp refs make it cosmetic).
    """
    prereqs: list[str] = []
    ref_shas: list[str] = []
    for raw_line in raw.split(b"\n"):
        if not raw_line.strip() or raw_line.startswith(b"PACK"):
            break
        line = raw_line.decode("ascii", errors="ignore")
        if line.startswith("-"):
            prereqs.append(line[1:41])
        elif SHA_RE.fullmatch(line[:40]):
            ref_shas.append(line[:40])
    return prereqs, ref_shas


def header_mismatch(bundle: Bundle, prereqs: list[str], ref_shas: list[str]) -> str | None:
    """Return why a bundle's header contradicts its key (spec §7 --deep), or None if valid."""
    if bundle.kind == "delta" and prereqs != [bundle.base]:
        base = (bundle.base or "(none)")[:12]
        return f"prerequisite(s) {prereqs or ['none']} != base {base}"
    if bundle.sha not in ref_shas:
        return f"ref line(s) {ref_shas or ['none']} don't name tip {bundle.sha[:12]}"
    return None


class LocalGit:
    """Deep module for local git repository operations."""

    def __init__(self, cwd: Path | None = None) -> None:
        self.cwd = cwd

    def run(self, *args: str, input_text: str | None = None) -> str:
        logger.debug("running git %s", " ".join(args))
        res = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=self.cwd,
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise GitError(args, res.returncode, res.stderr)
        return res.stdout.strip()

    def rev_parse(self, rev: str) -> str:
        if not rev or rev.startswith("-"):
            raise GitError(("rev-parse", "--verify", rev), 128, f"invalid revision '{rev}'")
        return self.run("rev-parse", "--verify", "--end-of-options", rev)

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        if not SHA_RE.fullmatch(ancestor) or not SHA_RE.fullmatch(descendant):
            return False
        logger.debug("running git merge-base --is-ancestor %s %s", ancestor[:12], descendant[:12])
        res = subprocess.run(  # noqa: S603
            ["git", "merge-base", "--is-ancestor", ancestor, descendant],  # noqa: S607
            cwd=self.cwd,
            capture_output=True,
            check=False,
        )
        return res.returncode == 0

    def has_object(self, sha: str) -> bool:
        if not SHA_RE.fullmatch(sha):
            return False
        logger.debug("running git cat-file -e %s", sha[:12])
        res = subprocess.run(  # noqa: S603
            ["git", "cat-file", "-e", sha],  # noqa: S607
            cwd=self.cwd,
            capture_output=True,
            check=False,
        )
        return res.returncode == 0

    def missing_objects(self, shas: Sequence[str]) -> set[str]:
        """Return the subset of `shas` absent from the local object database in one subprocess."""
        valid = [s for s in shas if SHA_RE.fullmatch(s)]
        missing: set[str] = {s for s in shas if not SHA_RE.fullmatch(s)}
        if not valid:
            return missing
        logger.debug("running git cat-file --batch-check for %d object(s)", len(valid))
        res = subprocess.run(  # noqa: S603
            ["git", "cat-file", "--batch-check=%(objectname)"],  # noqa: S607
            cwd=self.cwd,
            input="\n".join(valid) + "\n",
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise GitError(("cat-file", "--batch-check"), res.returncode, res.stderr)
        for sha, line in zip(valid, res.stdout.splitlines(), strict=False):
            if line.endswith(" missing"):
                missing.add(sha)
        return missing

    @contextmanager
    def _temp_ref(self, kind: str, sha: str | None = None) -> Iterator[str]:
        """Create (optionally) and guarantee best-effort deletion of a `refs/gcs-temp/<kind>-*` ref.

        Cleanup failures are logged at WARNING rather than masking the primary exception.
        """
        ref = f"refs/gcs-temp/{kind}-{uuid.uuid4().hex}"
        if sha is not None:
            self.run("update-ref", ref, sha)
        try:
            yield ref
        finally:
            try:
                self.run("update-ref", "-d", ref)
            except GitError as ex:
                logger.warning("failed to clean up temp ref %s: %s", ref, ex)

    def create_full_bundle(self, sha: str, dest: Path) -> Path:
        """Create a self-contained full bundle for `sha` using a pinned temp ref."""
        with self._temp_ref("push", sha) as pin:
            self.run("bundle", "create", str(dest), pin)
        return dest

    def create_delta_bundle(self, base: str, tip: str, dest: Path) -> Path:
        """Create a delta bundle `base..tip` using a pinned temp ref."""
        with self._temp_ref("push", tip) as pin:
            self.run("bundle", "create", str(dest), f"{base}..{pin}")
        return dest

    def apply_bundles(self, links: Sequence[tuple[str, Path]]) -> None:
        """Verify and unbundle `(sha, path)` links in order using a scratch ref for connectedness.

        Plain `git bundle unbundle` writes no refs; git >= 2.40 fails the next link's verify
        connectedness walk without updating a scratch ref between links.
        """
        with self._temp_ref("fetch") as scratch:
            for sha, path in links:
                try:
                    self.run("bundle", "verify", str(path))
                    self.run("bundle", "unbundle", str(path))
                    self.run("update-ref", scratch, sha)
                except GitError as ex:
                    raise BundleApplyError(sha, ex) from ex
