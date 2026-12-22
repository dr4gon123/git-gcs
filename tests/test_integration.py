import os
import subprocess
import sys
import uuid

import pytest
from google.api_core import exceptions as gcs_exceptions
from helpers import commit, run_git

from git_gcs import chain, gcs

pytestmark = pytest.mark.integration


@pytest.fixture
def repo(bucket, run_prefix) -> gcs.Repo:
    # the per-run repo this suite pushes to; tests may inspect its chain directly
    return gcs.Repo(bucket=bucket, prefix=f"{run_prefix}/{uuid.uuid4().hex}")


@pytest.fixture
def uri(repo, bucket, git_env, monkeypatch) -> str:
    # git looks up git-remote-gcs on PATH, use the one installed in this venv
    monkeypatch.setenv("PATH", f"{os.path.dirname(sys.executable)}{os.pathsep}{os.environ['PATH']}")
    return f"gcs://{bucket.name}/{repo.prefix}"


@pytest.fixture
def integration_work_dir(tmp_path, uri):
    path = tmp_path / "work"
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    run_git(path, "remote", "add", "origin", uri)
    return path


def _git_status(cwd, *args) -> int:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False).returncode


def _remote_refs(cwd) -> dict[str, str]:
    lines = run_git(cwd, "ls-remote", "origin").splitlines()
    return {ref: sha for sha, ref in (line.split("\t") for line in lines) if ref != "HEAD"}


def test_push_and_clone(integration_work_dir, uri, tmp_path):
    sha = commit(integration_work_dir, "a")
    run_git(integration_work_dir, "tag", "v1")
    run_git(integration_work_dir, "push", "-q", "origin", "main", "v1")

    run_git(tmp_path, "clone", "-q", uri, "clone")

    clone = tmp_path / "clone"
    assert run_git(clone, "rev-parse", "HEAD") == sha
    assert (clone / "a").read_text() == "a"
    assert run_git(clone, "rev-parse", "v1") == sha


@pytest.mark.usefixtures("uri")
def test_push_and_clone_with_spaces_in_prefix(bucket, run_prefix, tmp_path):
    spaced_uri = f"gcs://{bucket.name}/{run_prefix}/MY CLIENT.git"
    work = tmp_path / "work"
    work.mkdir()
    run_git(work, "init", "-q", "-b", "main")
    run_git(work, "remote", "add", "origin", spaced_uri)

    commit(work, "a")
    run_git(work, "push", "-q", "origin", "main")
    second = commit(work, "b")
    run_git(work, "push", "-q", "origin", "main")

    run_git(tmp_path, "clone", "-q", spaced_uri, "clone")

    clone = tmp_path / "clone"
    assert run_git(clone, "rev-parse", "HEAD") == second
    assert (clone / "a").read_text() == "a"
    assert (clone / "b").read_text() == "b"

    res = subprocess.run(
        ["git-gcs", "doctor", spaced_uri], cwd=work, capture_output=True, text=True, check=True
    )
    assert "All chains healthy." in res.stdout


def test_incremental_push_then_clone(integration_work_dir, uri, repo, tmp_path):
    first = commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    second = commit(integration_work_dir, "b")
    run_git(integration_work_dir, "push", "-q", "origin", "main")

    # the second push appended a delta link instead of re-uploading the full history
    bundles = {b.sha: b for b in gcs.list_ref_bundles(repo, "refs/heads/main")}
    assert (bundles[first].kind, bundles[second].kind) == ("full", "delta")
    assert bundles[second].base == first

    run_git(tmp_path, "clone", "-q", uri, "clone")  # fresh clone reconstructs the chain
    clone = tmp_path / "clone"
    assert run_git(clone, "rev-parse", "HEAD") == second
    assert (clone / "b").read_text() == "b"


def test_second_client_fetches_incrementally(integration_work_dir, uri, tmp_path):
    commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    run_git(tmp_path, "clone", "-q", uri, "client")
    client = tmp_path / "client"

    pushed = commit(integration_work_dir, "b")  # pushed by another client while `client` stays behind
    run_git(integration_work_dir, "push", "-q", "origin", "main")

    run_git(client, "fetch", "-q", "origin")
    assert run_git(client, "rev-parse", "origin/main") == pushed
    assert run_git(client, "cat-file", "-t", pushed) == "commit"


def test_push_bare_sha(integration_work_dir):
    sha = commit(integration_work_dir, "a")

    run_git(integration_work_dir, "push", "-q", "origin", f"{sha}:refs/heads/from-sha")

    assert _remote_refs(integration_work_dir) == {"refs/heads/from-sha": sha}


def test_non_fast_forward_needs_force(integration_work_dir, uri, tmp_path):
    commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    run_git(tmp_path, "clone", "-q", uri, "other")
    other = tmp_path / "other"

    pushed = commit(integration_work_dir, "b")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    diverged = commit(other, "c")

    assert _git_status(other, "push", "origin", "main") != 0
    assert _remote_refs(integration_work_dir) == {"refs/heads/main": pushed}

    run_git(other, "push", "-q", "--force", "origin", "main")
    assert _remote_refs(integration_work_dir) == {"refs/heads/main": diverged}


def test_delete_branch(integration_work_dir):
    commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main", "main:feature")

    run_git(integration_work_dir, "push", "-q", "origin", ":feature")

    assert list(_remote_refs(integration_work_dir)) == ["refs/heads/main"]


def test_protected_branch(integration_work_dir, uri):
    sha = commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    subprocess.run(["git-gcs", "protect", uri, "main"], check=True, capture_output=True)
    run_git(integration_work_dir, "commit", "-q", "--amend", "-m", "amended")

    assert _git_status(integration_work_dir, "push", "--force", "origin", "main") != 0
    assert _git_status(integration_work_dir, "push", "origin", ":main") != 0
    assert _remote_refs(integration_work_dir) == {"refs/heads/main": sha}


def test_compact_then_clone(integration_work_dir, uri, repo, tmp_path):
    commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    commit(integration_work_dir, "b")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    run_git(tmp_path, "clone", "-q", uri, "early")  # a client stuck on the old head
    third = commit(integration_work_dir, "c")
    run_git(integration_work_dir, "push", "-q", "origin", "main")

    subprocess.run(["git-gcs", "compact", uri], cwd=integration_work_dir, check=True, capture_output=True)

    # the chain collapsed to one full of the head: a fetching client can only download that full
    bundles = gcs.list_ref_bundles(repo, "refs/heads/main")
    assert [(b.kind, b.sha) for b in bundles] == [("full", third)]

    run_git(tmp_path, "clone", "-q", uri, "fresh")  # fresh clone: fetch prefers the full
    assert run_git(tmp_path / "fresh", "rev-parse", "HEAD") == third

    run_git(tmp_path / "early", "fetch", "-q", "origin")  # stale client: downloads the full of the head
    assert run_git(tmp_path / "early", "rev-parse", "origin/main") == third


def test_clone_fanout_bounded_by_max_chain(integration_work_dir, uri, repo, tmp_path, monkeypatch):
    # auto-compaction keeps the delta count under the threshold, bounding a fresh clone's
    # fan-out at GIT_REMOTE_GCS_MAX_CHAIN + 1 downloads per ref (spec §5)
    monkeypatch.setenv("GIT_REMOTE_GCS_MAX_CHAIN", "2")
    shas = [commit(integration_work_dir, n) for n in "abcd"]
    for _sha in shas:
        run_git(integration_work_dir, "push", "-q", "origin", "main")

    bundles = gcs.list_ref_bundles(repo, "refs/heads/main")
    chain_links = chain.bundle_chain(bundles, gcs.list_refs(repo)["refs/heads/main"])
    assert len(chain_links) <= 3  # MAX_CHAIN + 1
    assert len([b for b in bundles if b.kind == "delta"]) < 2

    run_git(tmp_path, "clone", "-q", uri, "clone")
    assert run_git(tmp_path / "clone", "rev-parse", "HEAD") == shas[-1]


def test_doctor_repairs_manufactured_fork(integration_work_dir, uri, repo, tmp_path):
    commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    commit(integration_work_dir, "b")
    run_git(integration_work_dir, "push", "-q", "origin", "main")  # chain: full(a) + delta(a->b), head b

    # manufacture the crash-mid-delete fork: a full of an unrelated tip planted next to the chain
    third = commit(integration_work_dir, "c")
    run_git(integration_work_dir, "branch", "forkpoint", third)  # bundle create refuses bare SHAs
    fork_bundle = tmp_path / "fork.bundle"
    run_git(integration_work_dir, "bundle", "create", str(fork_bundle), "forkpoint")
    repo.bucket.blob(repo.key("refs/heads/main", f"{third}.bundle")).upload_from_filename(str(fork_bundle))
    assert gcs.list_refs(repo) == {"refs/heads/main": third}  # pick_newest's winner is what clients see

    res = subprocess.run(
        ["git-gcs", "doctor", uri, "--repair"],
        cwd=integration_work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert f"Kept fork winner {third[:12]}" in res.stdout

    bundles = gcs.list_ref_bundles(repo, "refs/heads/main")
    assert [(b.kind, b.sha) for b in bundles] == [("full", third)]  # one healthy minimal chain
    run_git(integration_work_dir, "branch", "-D", "forkpoint")

    run_git(tmp_path, "clone", "-q", uri, "clone")  # a second client fetches the winner
    assert run_git(tmp_path / "clone", "rev-parse", "HEAD") == third
    assert (tmp_path / "clone" / "c").read_text() == "c"


def test_doctor_deep_checks_real_bundles(integration_work_dir, uri, repo):
    commit(integration_work_dir, "a")
    run_git(integration_work_dir, "push", "-q", "origin", "main")
    commit(integration_work_dir, "b")
    run_git(integration_work_dir, "push", "-q", "origin", "main")  # real git-built full + delta

    res = subprocess.run(
        ["git-gcs", "doctor", uri, "--deep"],
        cwd=integration_work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "All chains healthy." in res.stdout and "DEEP MISMATCH" not in res.stdout

    delta = next(b for b in gcs.list_ref_bundles(repo, "refs/heads/main") if b.kind == "delta")
    repo.bucket.blob(delta.key).upload_from_string(b"corrupt")  # same key, garbage bytes

    res = subprocess.run(
        ["git-gcs", "doctor", uri, "--deep"],
        cwd=integration_work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    assert delta.key in res.stdout and "DEEP MISMATCH" in res.stdout

    subprocess.run(
        ["git-gcs", "doctor", uri, "--deep", "--repair"],
        cwd=integration_work_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    remaining = [b.key for b in gcs.list_ref_bundles(repo, "refs/heads/main")]
    assert delta.key not in remaining and len(remaining) == 1  # the corrupt object is gone


def test_lock_is_exclusive(bucket, run_prefix):
    # The unit tests rely on FakeBucket behaving like GCS here, so check it against the API.
    # Releasing a lock that someone else took over is only covered by the unit tests:
    # fake-gcs-server (1.56) ignores ifGenerationMatch on delete, real GCS does not.
    repo = gcs.Repo(bucket=bucket, prefix=f"{run_prefix}/lock")
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert lock is not None
    assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is None

    gcs.release_lock(repo, lock)
    assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is not None


@pytest.mark.real_gcs_only
def test_delete_precondition_enforced(bucket, run_prefix):
    # Lock-takeover safety (spec §10 layer 3): deleting with a stale generation must fail,
    # or a concurrent writer could delete bundles it never saw.
    blob = bucket.blob(f"{run_prefix}/delete-precondition")
    blob.upload_from_string("probe")
    blob.reload()

    with pytest.raises(gcs_exceptions.PreconditionFailed):
        blob.delete(if_generation_match=blob.generation + 1)

    blob.delete(if_generation_match=blob.generation)
