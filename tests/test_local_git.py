import pytest
from conftest import commit

from git_gcs.local_git import GitError, LocalGit, parse_bundle_header

SHA_A = "a" * 40
SHA_B = "b" * 40


def test_local_git_operates_with_explicit_cwd(tmp_path):
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    git = LocalGit(repo_dir)
    git.run("init", "-q", "-b", "main")
    git.run("config", "user.email", "test@example.com")
    git.run("config", "user.name", "Test")
    sha = commit(repo_dir, "first")

    assert git.rev_parse("HEAD") == sha
    assert git.has_object(sha)
    assert git.missing_objects([sha, SHA_A]) == {SHA_A}


def test_rev_parse_rejects_option_injection(work_dir):
    git = LocalGit(work_dir)
    for evil in ["--all", "--branches", "-n", ""]:
        with pytest.raises(GitError):
            git.rev_parse(evil)


def test_git_error_preserves_stderr(work_dir):
    git = LocalGit(work_dir)
    with pytest.raises(GitError) as exc_info:
        git.run("rev-parse", "--verify", "refs/heads/does-not-exist")
    assert exc_info.value.stderr
    assert exc_info.value.stderr in str(exc_info.value)


def test_parse_bundle_header_pure_bytes():
    raw = f"# v2 git bundle\n-{SHA_A} base\n{SHA_B} refs/heads/main\n\nPACK\x00\xff".encode()
    assert parse_bundle_header(raw) == ([SHA_A], [SHA_B])
