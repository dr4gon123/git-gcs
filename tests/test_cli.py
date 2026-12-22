import argparse
from datetime import UTC, datetime
from pathlib import Path

import pytest
from google.api_core import exceptions as gcs_exceptions
from helpers import (
    SHA_A,
    SHA_B,
    SHA_C,
    SHA_D,
    FakeBucket,
    age_object,
    make_bundle,
    plant,
    upload_chain,
)

from git_gcs import cli, gcs, workflows
from git_gcs.chain import Bundle, ChainHealth
from git_gcs.local_git import LocalGit

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _fake_bucket(repo: gcs.Repo) -> FakeBucket:
    assert isinstance(repo.bucket, FakeBucket)
    return repo.bucket


def _bundle(
    sha: str,
    base: str | None = None,
    size: int = 100,
    ref: str = "refs/heads/main",
) -> Bundle:
    filename = f"{base}-{sha}.bundle" if base else f"{sha}.bundle"
    return Bundle(
        ref=ref,
        sha=sha,
        kind="delta" if base else "full",
        base=base,
        key=f"repo/{ref}/{filename}",
        updated=T0,
        size=size,
    )


def _stale_lock(repo: gcs.Repo) -> gcs.Lock:
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert lock is not None
    age_object(repo, lock.key, 120)
    return lock


def test_format_shape() -> None:
    assert cli.format_shape([]) == "0 fulls + 0 deltas"
    assert cli.format_shape([_bundle(SHA_A)]) == "1 full + 0 deltas"
    assert cli.format_shape([_bundle(SHA_A), _bundle(SHA_B, base=SHA_A)]) == "1 full + 1 delta"
    assert (
        cli.format_shape(
            [_bundle(SHA_A), _bundle(SHA_B), _bundle(SHA_C, base=SHA_B), _bundle(SHA_D, base=SHA_C)]
        )
        == "2 fulls + 2 deltas"
    )


def test_check_head_skips_input_when_refs_empty(
    repo: gcs.Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("input() must not be called when refs is empty")

    monkeypatch.setattr("builtins.input", fail_input)
    cli.check_head(repo, "refs/heads/missing", {})

    out = capsys.readouterr().out
    assert "HEAD -> refs/heads/missing" in out
    assert "WARNING: HEAD points to non-existent ref 'refs/heads/missing'" in out
    assert "Select new HEAD" not in out


def test_check_head_prompts_and_updates_when_refs_present(
    repo: gcs.Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")
    cli.check_head(repo, "refs/heads/missing", {"refs/heads/main": SHA_A, "refs/heads/dev": SHA_B})

    out = capsys.readouterr().out
    assert "[0] refs/heads/dev" in out
    assert "[1] refs/heads/main" in out
    assert "HEAD updated to refs/heads/main" in out
    assert gcs.get_head(repo) == "refs/heads/main"


@pytest.mark.parametrize("raw_input", ["", "not-a-number", "99"])
def test_check_head_skips_cleanly_on_invalid_or_empty_input(
    repo: gcs.Repo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_input: str,
) -> None:
    monkeypatch.setattr("builtins.input", lambda _prompt="": raw_input)
    cli.check_head(repo, "refs/heads/missing", {"refs/heads/main": SHA_A})

    out = capsys.readouterr().out
    assert "HEAD updated" not in out
    assert gcs.get_head(repo) is None


def test_check_head_skips_cleanly_on_eof(
    repo: gcs.Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def raise_eof(_prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", raise_eof)
    cli.check_head(repo, "refs/heads/missing", {"refs/heads/main": SHA_A})

    assert "HEAD updated" not in capsys.readouterr().out
    assert gcs.get_head(repo) is None


def test_render_compact_variants(capsys: pytest.CaptureFixture[str]) -> None:
    ref = "refs/heads/main"
    b_a = _bundle(SHA_A, size=500)
    b_ab = _bundle(SHA_B, base=SHA_A, size=50)
    b_full_b = _bundle(SHA_B, size=520)

    # CompactDryRun with leftover full uses chain_bundles for shape, deletes for count/bytes
    cli._render_compact(
        workflows.CompactDryRun(
            ref=ref,
            head_sha=SHA_B,
            chain_bundles=[b_a, b_ab, b_full_b],
            deletes=[b_a, b_ab],
        )
    )
    assert (
        capsys.readouterr().out.strip()
        == f"{ref}: 2 fulls + 1 delta, would compact 2 bundles (550 bytes) into full {SHA_B[:12]}"
    )

    # AlreadyCompact renders actual shape instead of hardcoded (1 full, 0 deltas)
    cli._render_compact(workflows.AlreadyCompact(ref=ref, head_sha=SHA_B, bundles=[b_full_b, b_full_b]))
    assert capsys.readouterr().out.strip() == f"{ref}: already compact (2 fulls + 0 deltas)"

    # Compacted includes delete_bytes
    cli._render_compact(workflows.Compacted(ref=ref, head_sha=SHA_B, deletes=[b_a, b_ab]))
    assert capsys.readouterr().out.strip() == f"{ref}: compacted 2 bundles (550 bytes) into full {SHA_B[:12]}"

    # HeadMoved shows explicit SHA and (none)
    cli._render_compact(workflows.HeadMoved(ref=ref, expected_sha=SHA_A, new_head_sha=SHA_C))
    assert (
        capsys.readouterr().out.strip()
        == f"{ref}: skipped, head moved during compaction (now {SHA_C[:12]}); re-run to finish"
    )
    cli._render_compact(workflows.HeadMoved(ref=ref, expected_sha=SHA_A, new_head_sha=None))
    assert (
        capsys.readouterr().out.strip()
        == f"{ref}: skipped, head moved during compaction (now (none)); re-run to finish"
    )

    # Remaining outcome variants
    cli._render_compact(workflows.NoHead(ref=ref))
    assert "skipped, no head found" in capsys.readouterr().out

    cli._render_compact(workflows.ForkSkipped(ref=ref, head_sha=SHA_B, heads_count=3))
    assert "skipped, fork (3 heads); run git-gcs doctor" in capsys.readouterr().out

    cli._render_compact(workflows.MissingLocally(ref=ref, head_sha=SHA_B))
    assert f"local repo lacks tip {SHA_B[:12]}; skipping" in capsys.readouterr().out

    cli._render_compact(workflows.CompactLockLost(ref=ref, head_sha=SHA_B))
    assert "lock lost during upload" in capsys.readouterr().out

    cli._render_compact(workflows.CompactSkipped(ref=ref, head_sha=SHA_B, reason="boom"))
    assert "skipped, boom" in capsys.readouterr().out


def test_render_repair_and_chains_pure(capsys: pytest.CaptureFixture[str]) -> None:
    ref = "refs/heads/main"
    b_a = _bundle(SHA_A)
    b_b = _bundle(SHA_B, base=SHA_A)
    b_gap = _bundle(SHA_C, base=SHA_D)

    # GapRemaining with deleted keys
    gap_health = ChainHealth(state="gap", winner=b_gap, chain=[b_gap], heads_count=1)
    cli._render_repair(workflows.GapRemaining(ref=ref, health=gap_health, deleted_keys=["k1"]))
    out = capsys.readouterr().out
    assert "Deleting: k1" in out
    assert "Deleted 1 broken bundle(s); next push self-heals" in out
    assert f"Head {SHA_C[:12]} is unreachable (gap), not fixable; next push self-heals" in out

    # GapRemaining without deleted keys
    cli._render_repair(workflows.GapRemaining(ref=ref, health=gap_health, deleted_keys=[]))
    out = capsys.readouterr().out
    assert "Deleted " not in out
    assert f"Head {SHA_C[:12]} is unreachable (gap), not fixable; next push self-heals" in out

    # NothingToRepair, RepairLockLost, RepairSkipped, un-headed Repaired
    healthy = ChainHealth(state="healthy", winner=b_b, chain=[b_a, b_b], heads_count=1)
    cli._render_repair(workflows.NothingToRepair(ref=ref, health=healthy))
    assert "Nothing to repair" in capsys.readouterr().out

    cli._render_repair(workflows.RepairLockLost(ref=ref, health=healthy))
    assert "Lock lost during repair" in capsys.readouterr().out

    cli._render_repair(workflows.RepairSkipped(ref=ref, reason="busy"))
    assert "Skipped: busy" in capsys.readouterr().out

    unheaded = ChainHealth(state="garbage", winner=None, extra=[b_a], heads_count=0)
    cli._render_repair(workflows.Repaired(ref=ref, health=unheaded, deleted_keys=[b_a.key]))
    assert "Deleted 1 garbage bundle(s); next push self-heals" in capsys.readouterr().out

    # Fork message uses health.heads_count directly
    fork_health = ChainHealth(state="fork", winner=b_b, chain=[b_a, b_b], extra=[b_gap], heads_count=2)
    report = workflows.RefReport(ref=ref, health=fork_health, protected=False, deep_bad={"bad": "mismatch"})
    cli._render_chains(
        [report],
        {ref: workflows.Repaired(ref=ref, health=fork_health, deleted_keys=[b_gap.key])},
    )
    out = capsys.readouterr().out
    assert f"FORK: {ref} has 2 heads, clients see {SHA_B[:12]}" in out
    assert "DEEP MISMATCH: bad (mismatch)" in out
    assert f"Kept fork winner {SHA_B[:12]}, deleted 1 other bundle(s)" in out


def test_compact_cmd_empty_repo_prints_empty_message(
    repo: gcs.Repo, work_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(
        ["compact", "gcs://bucket/my-repo"],
        repo_factory=lambda _uri: repo,
        git_repo=LocalGit(work_dir),
    )
    assert "No refs found. Repository appears empty." in capsys.readouterr().out


def test_compact_cmd_honors_env_lock_ttl_and_flag_override(
    repo: gcs.Repo, work_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=3600)
    assert lock is not None
    age_object(repo, lock.key, 300)  # stale for 60s, fresh for 600s
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", "600")
    local = LocalGit(work_dir)

    cli.main(
        ["compact", "gcs://bucket/my-repo"],
        repo_factory=lambda _uri: repo,
        git_repo=local,
    )
    out = capsys.readouterr().out
    assert "skipped, failed to acquire ref lock" in out
    assert "compacted" not in out

    cli.main(
        ["compact", "gcs://bucket/my-repo", "--lock-ttl", "60"],
        repo_factory=lambda _uri: repo,
        git_repo=local,
    )
    assert "compacted 3 bundles (" in capsys.readouterr().out


def test_doctor_report_lines_are_chain_aware(repo: gcs.Repo, capsys: pytest.CaptureFixture[str]) -> None:
    plant(repo, "refs/heads/main", SHA_A)
    plant(repo, "refs/heads/main", SHA_B, base=SHA_A)
    plant(repo, "refs/heads/main", SHA_C, base=SHA_B)
    plant(repo, "refs/heads/wip", SHA_D)
    gcs.protect_ref(repo, "refs/heads/main")
    gcs.set_head(repo, "refs/heads/main")

    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=False)

    out = capsys.readouterr().out
    assert f"  refs/heads/main -> {SHA_C[:12]} [chain: 1 full + 2 deltas] [PROTECTED]" in out
    assert f"  refs/heads/wip -> {SHA_D[:12]} [chain: 1 full + 0 deltas]" in out
    assert "All chains healthy." in out
    assert "No stale locks found." in out
    assert "HEAD -> refs/heads/main" in out


def test_doctor_report_line_names_fork_winner(repo: gcs.Repo, capsys: pytest.CaptureFixture[str]) -> None:
    plant(repo, "refs/heads/main", SHA_A)
    plant(repo, "refs/heads/main", SHA_B, base=SHA_A)
    age_object(repo, repo.key("refs/heads/main", f"{SHA_A}-{SHA_B}.bundle"), 30)
    plant(repo, "refs/heads/main", SHA_D)

    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=False)

    out = capsys.readouterr().out
    expected = f"  refs/heads/main -> {SHA_D[:12]} [chain: 1 full + 0 deltas] [fork: clients see {SHA_D[:12]}]"
    assert expected in out
    assert "FORK:" in out and "has 2 heads" in out


def test_doctor_empty_repo_and_stale_lock_clearing(repo: gcs.Repo, capsys: pytest.CaptureFixture[str]) -> None:
    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=False)
    out = capsys.readouterr().out
    assert "No refs found. Repository appears empty." in out
    assert "No stale locks found." in out

    # Empty repo with stale lock: still visible and clearable!
    lock = _stale_lock(repo)
    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=True, deep=False)
    out = capsys.readouterr().out
    assert "No refs found. Repository appears empty." in out
    assert f"STALE LOCK: {lock.key}" in out
    assert "Removed." in out
    assert not _fake_bucket(repo).has_key(lock.key)


def test_doctor_keeps_stale_locks_by_default(repo: gcs.Repo, capsys: pytest.CaptureFixture[str]) -> None:
    plant(repo, "refs/heads/main", SHA_A)
    lock = _stale_lock(repo)

    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=False)

    out = capsys.readouterr().out
    assert gcs.holds_lock(repo, lock)
    assert f"STALE LOCK: {lock.key}" in out
    assert "Run with --clear-locks to remove them." in out


def test_doctor_clears_stale_locks(repo: gcs.Repo, capsys: pytest.CaptureFixture[str]) -> None:
    plant(repo, "refs/heads/main", SHA_A)
    lock = _stale_lock(repo)

    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=True, deep=False)

    out = capsys.readouterr().out
    assert not gcs.holds_lock(repo, lock)
    assert "Removed." in out


def test_doctor_unheaded_ref_is_rendered_and_repaired(
    repo: gcs.Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    ref = "refs/heads/allbad"
    bad_key = repo.key(ref, f"{SHA_A}.bundle")
    repo.bucket.blob(bad_key).upload_from_string(b"not-a-bundle")

    cli.doctor(repo, repair=True, lock_ttl=60, clear_locks=False, deep=True)

    out = capsys.readouterr().out
    assert "No refs found. Repository appears empty." not in out
    assert f"  {ref} -> (none) [chain: 0 fulls + 0 deltas]" in out
    assert f"DEEP MISMATCH: {bad_key}" in out
    assert "Deleted 1 garbage bundle(s); next push self-heals" in out
    assert not _fake_bucket(repo).has_key(bad_key)


def test_doctor_deep_flags_and_repairs_bad_bundle(
    repo: gcs.Repo, work_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ref = "refs/heads/main"
    shas, _ = upload_chain(repo, ref, work_dir, ["a", "b", "c"])
    wrong = make_bundle(work_dir, "wrong-base.bundle", f"{shas[0]}..main")
    key = repo.key(ref, f"{shas[1]}-{shas[2]}.bundle")
    repo.bucket.blob(key).upload_from_filename(str(wrong))

    cli.doctor(repo, repair=True, lock_ttl=60, clear_locks=False, deep=True)

    out = capsys.readouterr().out
    assert f"DEEP MISMATCH: {key} (prerequisite(s) ['{shas[0]}'] != base {shas[1][:12]}" in out
    assert f"GARBAGE: {ref} has 1 bundle(s) on no head's chain; --repair deletes them" in out
    remaining = sorted(b.key.rpartition("/")[2] for b in gcs.list_ref_bundles(repo, ref))
    assert remaining == sorted([f"{shas[0]}.bundle", f"{shas[0]}-{shas[1]}.bundle"])


def test_doctor_healthy_ref_is_untouched(repo: gcs.Repo, capsys: pytest.CaptureFixture[str]) -> None:
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    keys = [plant(repo, ref, SHA_A), plant(repo, ref, SHA_B, base=SHA_A)]
    before = bucket.keys()
    bucket.clear_records()

    cli.doctor(repo, repair=True, lock_ttl=60, clear_locks=False, deep=False)

    assert sorted(b.key for b in gcs.list_ref_bundles(repo, ref)) == sorted(keys)
    assert bucket.keys() == before
    assert bucket.uploads == []
    assert bucket.deletes == []
    assert bucket.downloads == []
    assert [k for k, _s, _e in bucket.range_reads if k.endswith(".bundle")] == []
    assert "All chains healthy." in capsys.readouterr().out


def test_doctor_flags_are_repair_and_deep() -> None:
    args = cli.create_parser().parse_args(["-v", "doctor", "gcs://b/p", "--repair", "--deep", "--clear-locks"])
    assert args.verbose and args.repair and args.deep and args.clear_locks
    assert args.lock_ttl is None
    with pytest.raises(SystemExit):
        cli.create_parser().parse_args(["doctor", "gcs://b/p", "--delete-bundle"])


def test_cli_rejects_non_positive_lock_ttl() -> None:
    for cmd in [
        ["doctor", "gcs://b/p", "--lock-ttl", "0"],
        ["doctor", "gcs://b/p", "--lock-ttl", "-10"],
        ["compact", "gcs://b/p", "--lock-ttl", "0"],
        ["delete-branch", "gcs://b/p", "-b", "main", "--lock-ttl", "0"],
    ]:
        with pytest.raises(SystemExit):
            cli.create_parser().parse_args(cmd)


def test_branch_name_rejects_refs_prefix() -> None:
    assert cli.branch_name("main") == "main"
    assert cli.branch_name("feature/foo") == "feature/foo"
    for invalid in [
        "refs/heads/main",
        "refs/tags/v1",
        "refs/foo",
        "a b",
        "feat..ure",
        "a~1",
        "a^2",
        "a:b",
        "a?b",
        "a*b",
        "a[0]",
        "a\\b",
        "a@{1}",
        "a.lock",
        ".hidden",
        "a//b",
        "a/",
        "a\x01b",
    ]:
        with pytest.raises(argparse.ArgumentTypeError, match="invalid branch name"):
            cli.branch_name(invalid)
    with pytest.raises(SystemExit):
        cli.create_parser().parse_args(["protect", "gcs://b/p", "refs/heads/main"])


def test_main_validates_ttl_before_repo_factory(monkeypatch: pytest.MonkeyPatch, work_dir: Path) -> None:
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", "not-an-int")
    called = False

    def fail_factory(_uri: str) -> gcs.Repo:
        nonlocal called
        called = True
        raise AssertionError("repo_factory must not be called before TTL validation")

    local = LocalGit(work_dir)
    for argv in [
        ["doctor", "gcs://b/p"],
        ["compact", "gcs://b/p"],
        ["delete-branch", "gcs://b/p", "-b", "main"],
    ]:
        with pytest.raises(SystemExit) as exc_info:
            cli.main(argv, repo_factory=fail_factory, git_repo=local)
        assert isinstance(exc_info.value.code, str)
        assert exc_info.value.code.startswith("Error: ")
        assert not called


def test_main_dispatch_and_uniform_error_prefix(
    repo: gcs.Repo, work_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    local = LocalGit(work_dir)

    def factory(_uri: str) -> gcs.Repo:
        return repo

    plant(repo, "refs/heads/main", SHA_A)
    plant(repo, "refs/heads/x", SHA_B)
    gcs.set_head(repo, "refs/heads/x")

    # protect & unprotect
    cli.main(["protect", "gcs://b/p", "main"], repo_factory=factory, git_repo=local)
    assert gcs.is_protected(repo, "refs/heads/main")
    assert "Protected branch: main" in capsys.readouterr().out

    # delete-branch on protected -> uniform "Error: " exit
    with pytest.raises(SystemExit) as exc_prot:
        cli.main(["delete-branch", "gcs://b/p", "-b", "main"], repo_factory=factory, git_repo=local)
    assert isinstance(exc_prot.value.code, str)
    assert exc_prot.value.code.startswith("Error: ")
    assert "protected" in exc_prot.value.code

    cli.main(["unprotect", "gcs://b/p", "main"], repo_factory=factory, git_repo=local)
    assert not gcs.is_protected(repo, "refs/heads/main")
    assert "Unprotected branch: main" in capsys.readouterr().out

    # delete-branch on missing -> uniform "Error: " exit
    with pytest.raises(SystemExit) as exc_miss:
        cli.main(["delete-branch", "gcs://b/p", "-b", "missing"], repo_factory=factory, git_repo=local)
    assert isinstance(exc_miss.value.code, str)
    assert exc_miss.value.code.startswith("Error: ")
    assert "not found" in exc_miss.value.code

    # delete-branch on existing branch clears chain and HEAD
    cli.main(["delete-branch", "gcs://b/p", "-b", "x"], repo_factory=factory, git_repo=local)
    assert "Deleted branch: x" in capsys.readouterr().out
    assert gcs.list_ref_bundles(repo, "refs/heads/x") == []
    assert gcs.get_head(repo) is None

    # doctor dispatch
    cli.main(["doctor", "gcs://b/p"], repo_factory=factory, git_repo=local)
    assert "Analyzing repository at gcs://b/p" in capsys.readouterr().out

    # delete-branch with active lock -> RefLockError uniform "Error: " exit
    plant(repo, "refs/heads/locked", SHA_C)
    lock = gcs.acquire_lock(repo, "refs/heads/locked", ttl=60)
    assert lock is not None
    with pytest.raises(SystemExit) as exc_lock:
        cli.main(["delete-branch", "gcs://b/p", "-b", "locked"], repo_factory=factory, git_repo=local)
    assert isinstance(exc_lock.value.code, str)
    assert exc_lock.value.code.startswith("Error: ")
    assert "lock" in exc_lock.value.code.lower()

    # storage failure -> StorageError uniform "Error: " exit
    def fail_list(_prefix: str | None) -> None:
        raise gcs_exceptions.ServiceUnavailable("backend down")

    _fake_bucket(repo).on_list = fail_list
    with pytest.raises(SystemExit) as exc_storage:
        cli.main(["doctor", "gcs://b/p"], repo_factory=factory, git_repo=local)
    assert isinstance(exc_storage.value.code, str)
    assert exc_storage.value.code.startswith("Error: ")
    assert "backend down" in exc_storage.value.code
