import logging
from pathlib import Path

import pytest
from conftest import commit

from git_gcs.local_git import BundleApplyError, GitError, LocalGit

SHA_A = "a" * 40
SHA_B = "b" * 40


def _init_repo(path: Path, git_env: None) -> LocalGit:
    _ = git_env
    path.mkdir(exist_ok=True)
    git = LocalGit(path)
    git.run("init", "-q", "-b", "main")
    return git


def test_local_git_operates_with_explicit_cwd(tmp_path: Path, git_env: None):
    repo_dir = tmp_path / "repo"
    git = _init_repo(repo_dir, git_env)
    sha = commit(repo_dir, "first")

    assert git.rev_parse("HEAD") == sha
    assert git.has_object(sha)
    assert git.missing_objects([sha, SHA_A]) == {SHA_A}


def test_create_and_apply_full_and_delta_bundles(tmp_path: Path, git_env: None):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src = _init_repo(src_dir, git_env)
    dst = _init_repo(dst_dir, git_env)

    sha1 = commit(src_dir, "first")
    sha2 = commit(src_dir, "second")

    full_path = src.create_full_bundle(sha1, tmp_path / "full.bundle")
    delta_path = src.create_delta_bundle(sha1, sha2, tmp_path / "delta.bundle")

    dst.apply_bundles([(sha1, full_path), (sha2, delta_path)])

    assert dst.has_object(sha1)
    assert dst.has_object(sha2)
    assert dst.is_ancestor(sha1, sha2)
    assert dst.run("for-each-ref", "refs/gcs-temp/") == ""
    assert src.run("for-each-ref", "refs/gcs-temp/") == ""


def test_apply_bundles_raises_on_missing_prerequisite_and_corrupt_bundle(tmp_path: Path, git_env: None):
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src = _init_repo(src_dir, git_env)
    dst = _init_repo(dst_dir, git_env)

    sha1 = commit(src_dir, "first")
    sha2 = commit(src_dir, "second")

    delta_path = src.create_delta_bundle(sha1, sha2, tmp_path / "delta.bundle")
    with pytest.raises(BundleApplyError) as missing_exc:
        dst.apply_bundles([(sha2, delta_path)])
    assert missing_exc.value.sha == sha2
    assert isinstance(missing_exc.value.cause, GitError)

    corrupt_path = tmp_path / "corrupt.bundle"
    corrupt_path.write_bytes(b"not a git bundle\n")
    with pytest.raises(BundleApplyError) as corrupt_exc:
        dst.apply_bundles([(SHA_A, corrupt_path)])
    assert corrupt_exc.value.sha == SHA_A
    assert isinstance(corrupt_exc.value.cause, GitError)
    assert dst.run("for-each-ref", "refs/gcs-temp/") == ""


def test_is_ancestor(tmp_path: Path, git_env: None):
    repo_dir = tmp_path / "repo"
    git = _init_repo(repo_dir, git_env)
    sha1 = commit(repo_dir, "first")
    sha2 = commit(repo_dir, "second")

    assert git.is_ancestor(sha1, sha2)
    assert not git.is_ancestor(sha2, sha1)
    assert not git.is_ancestor("not-a-sha", sha2)
    assert not git.is_ancestor(sha1, "-bad")


def test_has_object(tmp_path: Path, git_env: None):
    repo_dir = tmp_path / "repo"
    git = _init_repo(repo_dir, git_env)
    sha = commit(repo_dir, "first")

    assert git.has_object(sha)
    assert not git.has_object(SHA_A)
    assert not git.has_object("not-a-sha")
    assert not git.has_object("")


def test_missing_objects_mixed(tmp_path: Path, git_env: None):
    repo_dir = tmp_path / "repo"
    git = _init_repo(repo_dir, git_env)
    sha = commit(repo_dir, "first")

    assert git.missing_objects([sha, SHA_A, "bad-sha", ""]) == {SHA_A, "bad-sha", ""}
    assert git.missing_objects(["bad-sha"]) == {"bad-sha"}
    assert git.missing_objects([sha]) == set()


def test_rev_parse_rejects_option_injection(work_dir: Path):
    git = LocalGit(work_dir)
    for evil in ["-foo", "--all", "--branches", "-n", ""]:
        with pytest.raises(GitError):
            git.rev_parse(evil)


def test_git_error_preserves_stderr(work_dir: Path):
    git = LocalGit(work_dir)
    with pytest.raises(GitError) as exc_info:
        git.run("rev-parse", "--verify", "refs/heads/does-not-exist")
    assert exc_info.value.stderr
    assert exc_info.value.stderr in str(exc_info.value)


def test_temp_ref_cleanup_warning_does_not_mask_primary_exception(
    work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    git = LocalGit(work_dir)
    real_run = git.run

    def fail_delete(*args: str, input_text: str | None = None) -> str:
        if args[:2] == ("update-ref", "-d"):
            raise GitError(args, 1, "cannot delete temp ref")
        return real_run(*args, input_text=input_text)

    monkeypatch.setattr(git, "run", fail_delete)

    with (
        caplog.at_level(logging.WARNING, logger="git_gcs.local_git"),
        pytest.raises(RuntimeError, match="boom"),
        git._temp_ref("test"),
    ):
        raise RuntimeError("boom")

    assert any("failed to clean up temp ref" in rec.message for rec in caplog.records)
