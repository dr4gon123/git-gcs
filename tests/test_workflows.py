from datetime import datetime
from pathlib import Path

import pytest
from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError
from helpers import (
    ORPHAN,
    SHA_A,
    SHA_B,
    SHA_C,
    SHA_D,
    age_object,
    commit,
    plant,
    run_git,
    upload_chain,
)
from helpers import fake_bucket as _fake_bucket

from git_gcs import gcs, workflows
from git_gcs.chain import Bundle
from git_gcs.infra import Config
from git_gcs.local_git import GitError, LocalGit


def _valid_full_header(sha: str, ref: str = "refs/heads/main") -> bytes:
    return f"# v2 git bundle\n{sha} {ref}\n\nPACK".encode()


def _valid_delta_header(base: str, sha: str, ref: str = "refs/heads/main") -> bytes:
    return f"# v2 git bundle\n-{base} subject\n{sha} {ref}\n\nPACK".encode()


def _upload_header(repo: gcs.Repo, ref: str, sha: str, body: bytes, base: str | None = None) -> str:
    name = f"{base}-{sha}.bundle" if base else f"{sha}.bundle"
    key = repo.key(ref, name)
    repo.bucket.blob(key).upload_from_string(body)
    return key


def test_inspect_repo_basic_and_stale_locks(repo: gcs.Repo) -> None:
    plant(repo, "refs/heads/main", SHA_A)
    plant(repo, "refs/heads/main", SHA_B, base=SHA_A)
    plant(repo, "refs/heads/other", SHA_C)
    gcs.protect_ref(repo, "refs/heads/main")
    gcs.set_head(repo, "refs/heads/main")

    stale = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert stale is not None
    age_object(repo, stale.key, 120)
    fresh = gcs.acquire_lock(repo, "refs/heads/other", ttl=60)
    assert fresh is not None

    report = workflows.inspect_repo(repo, lock_ttl=60)

    assert report.head == "refs/heads/main"
    assert report.refs == {"refs/heads/main": SHA_B, "refs/heads/other": SHA_C}
    assert [r.ref for r in report.ref_reports] == ["refs/heads/main", "refs/heads/other"]
    assert report.ref_reports[0].protected is True
    assert report.ref_reports[0].health.state == "healthy"
    assert report.ref_reports[0].health.heads_count == 1
    assert report.ref_reports[1].protected is False
    assert [lock.key for lock in report.stale_locks] == [stale.key]


def test_inspect_repo_deep_batches_once_and_reports_effective_heads_count(
    repo: gcs.Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_fork = "refs/heads/forked"
    ref_two = "refs/heads/collapsed"
    _upload_header(repo, ref_fork, SHA_A, _valid_full_header(SHA_A, ref_fork))
    _upload_header(repo, ref_fork, SHA_B, _valid_full_header(SHA_B, ref_fork))
    bad_fork_key = _upload_header(repo, ref_fork, SHA_C, b"", base=None)

    _upload_header(repo, ref_two, SHA_A, _valid_full_header(SHA_A, ref_two))
    bad_two_key = _upload_header(repo, ref_two, SHA_D, b"")

    calls: list[list[str]] = []
    real_deep_check = workflows.deep_check_bundles

    def spy_deep_check(
        r: gcs.Repo,
        bundles: list[Bundle],
        *,
        cached: dict[tuple[str, datetime], str | None] | None = None,
    ) -> dict[str, str]:
        calls.append([b.key for b in bundles])
        return real_deep_check(r, bundles, cached=cached)

    monkeypatch.setattr(workflows, "deep_check_bundles", spy_deep_check)

    report = workflows.inspect_repo(repo, lock_ttl=60, deep=True)

    assert len(calls) == 1
    assert len(calls[0]) == 5

    by_ref = {r.ref: r for r in report.ref_reports}
    # Three planted heads minus one deep_bad => 2 effective heads (still a fork)
    assert by_ref[ref_fork].health.state == "fork"
    assert by_ref[ref_fork].health.heads_count == 2
    assert set(by_ref[ref_fork].deep_bad) == {bad_fork_key}

    # Two planted heads minus one deep_bad => 1 effective head (garbage, not fork)
    assert by_ref[ref_two].health.state == "garbage"
    assert by_ref[ref_two].health.heads_count == 1
    assert set(by_ref[ref_two].deep_bad) == {bad_two_key}


def test_repair_ref_outcomes(repo: gcs.Repo) -> None:
    # Nothing to repair (healthy)
    healthy_ref = "refs/heads/healthy"
    plant(repo, healthy_ref, SHA_A)
    plant(repo, healthy_ref, SHA_B, base=SHA_A)
    outcome = workflows.repair_ref(repo, healthy_ref, lock_ttl=60)
    assert isinstance(outcome, workflows.NothingToRepair)
    assert outcome.ref == healthy_ref
    assert outcome.health.state == "healthy"

    # Repaired redundant full
    redundant_ref = "refs/heads/redundant"
    old_a = plant(repo, redundant_ref, SHA_A)
    old_ab = plant(repo, redundant_ref, SHA_B, base=SHA_A)
    plant(repo, redundant_ref, SHA_B)
    outcome = workflows.repair_ref(repo, redundant_ref, lock_ttl=60)
    assert isinstance(outcome, workflows.Repaired)
    assert outcome.health.state == "redundant"
    assert set(outcome.deleted_keys) == {old_a, old_ab}

    # Repaired fork keeps winner
    fork_ref = "refs/heads/fork"
    loser = plant(repo, fork_ref, SHA_A)
    age_object(repo, loser, 10)
    winner = plant(repo, fork_ref, SHA_B)
    outcome = workflows.repair_ref(repo, fork_ref, lock_ttl=60)
    assert isinstance(outcome, workflows.Repaired)
    assert outcome.health.state == "fork"
    assert outcome.deleted_keys == [loser]
    assert _fake_bucket(repo).has_key(winner)

    # Gap remaining (with off-chain garbage sharing the tip deleted)
    gap_ref = "refs/heads/gap"
    gap_head = plant(repo, gap_ref, SHA_D, base=SHA_C)
    orphan_delta = plant(repo, gap_ref, SHA_D, base=ORPHAN)
    age_object(repo, orphan_delta, 10)
    outcome = workflows.repair_ref(repo, gap_ref, lock_ttl=60)
    assert isinstance(outcome, workflows.GapRemaining)
    assert outcome.health.state == "gap"
    assert outcome.deleted_keys == [orphan_delta]
    assert _fake_bucket(repo).has_key(gap_head)

    # Repair skipped when lock already held
    locked_ref = "refs/heads/locked"
    plant(repo, locked_ref, SHA_A)
    assert gcs.acquire_lock(repo, locked_ref, ttl=60) is not None
    outcome = workflows.repair_ref(repo, locked_ref, lock_ttl=60)
    assert isinstance(outcome, workflows.RepairSkipped)
    assert outcome.ref == locked_ref
    assert "lock" in outcome.reason


def test_repair_ref_lock_lost_and_all_deep_bad(repo: gcs.Repo) -> None:
    bucket = _fake_bucket(repo)
    ref = "refs/heads/lost"
    old_a = plant(repo, ref, SHA_A)
    age_object(repo, old_a, 10)
    plant(repo, ref, SHA_B)

    def steal_on_delete(key: str) -> None:
        if key == old_a:
            raise AssertionError("must not delete after losing lock")

    bucket.on_delete = steal_on_delete
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(gcs, "holds_lock", lambda _r, _l: False)
        outcome = workflows.repair_ref(repo, ref, lock_ttl=60)
    bucket.on_delete = None
    assert isinstance(outcome, workflows.RepairLockLost)
    assert outcome.ref == ref
    assert outcome.health.state == "fork"
    assert bucket.has_key(old_a)

    # Un-headed ref where ALL bundles are deep_bad
    bad_ref = "refs/heads/allbad"
    bad_a = _upload_header(repo, bad_ref, SHA_A, b"")
    bad_b = _upload_header(repo, bad_ref, SHA_B, b"not-a-bundle", base=SHA_A)
    outcome = workflows.repair_ref(repo, bad_ref, lock_ttl=60, deep=True)
    assert isinstance(outcome, workflows.Repaired)
    assert outcome.health.winner is None
    assert set(outcome.deleted_keys) == {bad_a, bad_b}
    assert gcs.list_ref_bundles(repo, bad_ref) == []


def test_run_doctor_clears_stale_locks_on_empty_repo(repo: gcs.Repo) -> None:
    stale = gcs.acquire_lock(repo, "refs/heads/abandoned", ttl=60)
    assert stale is not None
    age_object(repo, stale.key, 120)

    run = workflows.run_doctor(repo, lock_ttl=60, repair=True, clear_locks=True, deep=True)

    assert run.report.ref_reports == []
    assert run.repairs == {}
    assert len(run.cleared_locks) == 1
    assert run.cleared_locks[0].lock.key == stale.key
    assert run.cleared_locks[0].removed is True
    assert not _fake_bucket(repo).has_key(stale.key)


def test_run_doctor_repair_deep_reuses_deep_cache(repo: gcs.Repo) -> None:
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    good_key = _upload_header(repo, ref, SHA_A, _valid_full_header(SHA_A, ref))
    bad_key = _upload_header(repo, ref, SHA_B, b"")
    healthy_ref = "refs/heads/ok"
    ok_key = _upload_header(repo, healthy_ref, SHA_C, _valid_full_header(SHA_C, healthy_ref))

    bucket.clear_records()
    run = workflows.run_doctor(repo, lock_ttl=60, repair=True, deep=True)

    range_keys = [k for k, _s, _e in bucket.range_reads if k.endswith(".bundle")]
    # Each bundle header read exactly once across inspect_repo + repair_ref
    assert sorted(range_keys) == sorted([good_key, bad_key, ok_key])
    assert set(run.repairs) == {ref}
    repaired = run.repairs[ref]
    assert isinstance(repaired, workflows.Repaired)
    assert repaired.deleted_keys == [bad_key]


def test_compact_ref_outcomes(repo: gcs.Repo, work_dir: Path) -> None:
    local = LocalGit(work_dir)
    ref = "refs/heads/main"

    # NoHead
    assert isinstance(workflows.compact_ref(repo, ref, [], local, lock_ttl=60), workflows.NoHead)

    # ForkSkipped
    fork_a = plant(repo, "refs/heads/fork", SHA_A)
    age_object(repo, fork_a, 10)
    plant(repo, "refs/heads/fork", SHA_B)
    fork_out = workflows.compact_ref(
        repo, "refs/heads/fork", gcs.list_ref_bundles(repo, "refs/heads/fork"), local, lock_ttl=60
    )
    assert isinstance(fork_out, workflows.ForkSkipped)
    assert fork_out.head_sha == SHA_B
    assert fork_out.heads_count == 2

    # MissingLocally
    plant(repo, "refs/heads/remoteonly", SHA_A)
    plant(repo, "refs/heads/remoteonly", SHA_B, base=SHA_A)
    miss_out = workflows.compact_ref(
        repo,
        "refs/heads/remoteonly",
        gcs.list_ref_bundles(repo, "refs/heads/remoteonly"),
        local,
        lock_ttl=60,
    )
    assert isinstance(miss_out, workflows.MissingLocally)
    assert miss_out.head_sha == SHA_B

    # Real chain for dry_run (with leftover full), already_compact, compacted
    shas, _files = upload_chain(repo, ref, work_dir, ["a", "b", "c"])
    tip = shas[-1]
    # Add a mid-compaction leftover full of tip
    tip_full = local.create_full_bundle(tip, work_dir / "tip.bundle")
    gcs.upload_bundle(repo, ref, tip, tip_full)
    bundles = gcs.list_ref_bundles(repo, ref)

    dry = workflows.compact_ref(repo, ref, bundles, local, lock_ttl=60, dry_run=True)
    assert isinstance(dry, workflows.CompactDryRun)
    assert dry.head_sha == tip
    assert len(dry.chain_bundles) == 4  # all bundles including leftover full
    assert len(dry.deletes) == 3  # old full + 2 deltas; target full kept
    assert dry.delete_bytes == sum(b.size for b in dry.deletes)

    # Compacted
    compacted = workflows.compact_ref(repo, ref, bundles, local, lock_ttl=60)
    assert isinstance(compacted, workflows.Compacted)
    assert compacted.head_sha == tip
    assert len(compacted.deletes) == 3
    assert compacted.delete_bytes == sum(b.size for b in compacted.deletes)

    # AlreadyCompact
    remaining = gcs.list_ref_bundles(repo, ref)
    already = workflows.compact_ref(repo, ref, remaining, local, lock_ttl=60)
    assert isinstance(already, workflows.AlreadyCompact)
    assert already.head_sha == tip
    assert len(already.bundles) == 1


def test_compact_ref_head_moved_lock_lost_skipped(
    repo: gcs.Repo, work_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalGit(work_dir)
    ref = "refs/heads/main"
    shas, _ = upload_chain(repo, ref, work_dir, ["a", "b"])
    bundles = gcs.list_ref_bundles(repo, ref)

    # HeadMoved to new SHA
    orig_create = local.create_full_bundle

    def move_head(sha: str, dest: Path) -> Path:
        path = orig_create(sha, dest)
        plant(repo, ref, SHA_D, base=sha)
        return path

    monkeypatch.setattr(local, "create_full_bundle", move_head)
    moved = workflows.compact_ref(repo, ref, bundles, local, lock_ttl=60)
    assert isinstance(moved, workflows.HeadMoved)
    assert moved.expected_sha == shas[-1]
    assert moved.new_head_sha == SHA_D

    # CompactLockLost
    monkeypatch.setattr(local, "create_full_bundle", orig_create)
    ref_lost = "refs/heads/lost"
    shas_lost, _ = upload_chain(repo, ref_lost, work_dir, ["c"])
    # Plant a second commit delta so compaction actually runs
    c_new = commit(work_dir, "d")
    delta_path = local.create_delta_bundle(shas_lost[-1], c_new, work_dir / "d.bundle")
    gcs.upload_bundle(repo, ref_lost, c_new, delta_path, base=shas_lost[-1])
    lost_bundles = gcs.list_ref_bundles(repo, ref_lost)
    monkeypatch.setattr(gcs, "holds_lock", lambda _r, _l: False)
    lock_lost = workflows.compact_ref(repo, ref_lost, lost_bundles, local, lock_ttl=60)
    assert isinstance(lock_lost, workflows.CompactLockLost)
    assert lock_lost.head_sha == c_new
    monkeypatch.undo()

    # CompactSkipped on lock contention
    assert gcs.acquire_lock(repo, ref_lost, ttl=60) is not None
    skipped_lock = workflows.compact_ref(repo, ref_lost, lost_bundles, local, lock_ttl=60)
    assert isinstance(skipped_lock, workflows.CompactSkipped)
    assert skipped_lock.head_sha == c_new

    # CompactSkipped on GitError
    ref_err = "refs/heads/giterr"
    plant(repo, ref_err, shas_lost[-1])
    plant(repo, ref_err, c_new, base=shas_lost[-1])

    def fail_bundle(sha: str, dest: Path) -> Path:
        raise GitError(("bundle", "create"), 128, "boom")

    monkeypatch.setattr(local, "create_full_bundle", fail_bundle)
    skipped_git = workflows.compact_ref(repo, ref_err, gcs.list_ref_bundles(repo, ref_err), local, lock_ttl=60)
    assert isinstance(skipped_git, workflows.CompactSkipped)
    assert "boom" in skipped_git.reason

    # AlreadyCompact discovered under lock when another client compacted concurrently
    ref_race = "refs/heads/raced"
    shas_race, _ = upload_chain(repo, ref_race, work_dir, ["r1", "r2"])
    race_bundles = gcs.list_ref_bundles(repo, ref_race)

    def compact_concurrently(sha: str, dest: Path) -> Path:
        path = orig_create(sha, dest)
        old = gcs.list_ref_bundles(repo, ref_race)
        new_key = gcs.upload_bundle(repo, ref_race, sha, path)
        gcs.delete_blobs(repo, [b.key for b in old if b.key != new_key])
        return path

    monkeypatch.setattr(local, "create_full_bundle", compact_concurrently)
    already_race = workflows.compact_ref(repo, ref_race, race_bundles, local, lock_ttl=60)
    assert isinstance(already_race, workflows.AlreadyCompact)
    assert already_race.head_sha == shas_race[-1]
    assert len(already_race.bundles) == 1


def test_compact_repo_empty_and_sorts_refs(repo: gcs.Repo, work_dir: Path) -> None:
    local = LocalGit(work_dir)
    assert workflows.compact_repo(repo, local, lock_ttl=60) == []

    c1 = commit(work_dir, "one")
    full = local.create_full_bundle(c1, work_dir / "one.bundle")
    gcs.upload_bundle(repo, "refs/heads/z", c1, full)
    gcs.upload_bundle(repo, "refs/heads/a", c1, full)

    outcomes = workflows.compact_repo(repo, local, lock_ttl=60, dry_run=True)
    assert [o.ref for o in outcomes] == ["refs/heads/a", "refs/heads/z"]
    assert all(isinstance(o, workflows.AlreadyCompact) for o in outcomes)


def test_push_ref_variants(
    repo: gcs.Repo, work_dir: Path, conf: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = LocalGit(work_dir)
    ref = "refs/heads/main"
    c1 = commit(work_dir, "c1")

    # New branch pushes full and sets HEAD
    workflows.push_ref(repo, local, conf, "main", ref, force=False)
    assert workflows.list_remote_refs(repo) == ({ref: c1}, ref)
    assert len(gcs.list_ref_bundles(repo, ref)) == 1
    assert gcs.list_ref_bundles(repo, ref)[0].kind == "full"

    # Fast-forward pushes delta
    c2 = commit(work_dir, "c2")
    workflows.push_ref(repo, local, conf, "main", ref, force=False)
    bundles = gcs.list_ref_bundles(repo, ref)
    assert sorted((b.kind, b.sha) for b in bundles) == [("delta", c2), ("full", c1)]

    # No-op at max_chain builds NO full bundle
    full_calls: list[str] = []
    real_create_full = local.create_full_bundle

    def spy_full(sha: str, dest: Path) -> Path:
        full_calls.append(sha)
        return real_create_full(sha, dest)

    monkeypatch.setattr(local, "create_full_bundle", spy_full)
    tight_conf = Config(verbose=False, lock_ttl=60, max_chain=1)
    workflows.push_ref(repo, local, tight_conf, "main", ref, force=False)
    assert full_calls == []

    # Protected force push rejected BEFORE building full bundle
    gcs.protect_ref(repo, ref)
    c3 = commit(work_dir, "c3")
    with pytest.raises(workflows.PushRejectedError, match="protected"):
        workflows.push_ref(repo, local, conf, "main", ref, force=True)
    assert full_calls == []
    gcs.unprotect_ref(repo, ref)

    # Off-chain garbage stays delta (does NOT trigger full)
    plant(repo, ref, SHA_D, base=ORPHAN)
    age_object(repo, repo.key(ref, f"{ORPHAN}-{SHA_D}.bundle"), 60)
    workflows.push_ref(repo, local, conf, "main", ref, force=False)
    assert full_calls == []
    assert any(b.kind == "delta" and b.sha == c3 for b in gcs.list_ref_bundles(repo, ref))

    # Winner gap builds full pre-lock and heals chain
    gap_ref = "refs/heads/gappy"
    plant(repo, gap_ref, c2, base=ORPHAN)
    saw_lock_during_full: list[bool] = []

    def spy_full_lock_check(sha: str, dest: Path) -> Path:
        full_calls.append(sha)
        saw_lock_during_full.append(_fake_bucket(repo).has_key(repo.key(gap_ref, gcs.LOCK_NAME)))
        return real_create_full(sha, dest)

    monkeypatch.setattr(local, "create_full_bundle", spy_full_lock_check)
    workflows.push_ref(repo, local, conf, "main", gap_ref, force=False)
    assert saw_lock_during_full == [False]
    gap_bundles = gcs.list_ref_bundles(repo, gap_ref)
    assert [(b.kind, b.sha) for b in gap_bundles] == [("full", c3)]

    # Non-fast-forward without force raises PushRejectedError
    run_git(work_dir, "checkout", "-q", "-B", "diverged", c1)
    commit(work_dir, "div")
    with pytest.raises(workflows.PushRejectedError, match="non-fast-forward"):
        workflows.push_ref(repo, local, conf, "diverged", ref, force=False)

    # Nested ref conflict raises PushRejectedError
    with pytest.raises(workflows.PushRejectedError, match="conflicts with existing ref"):
        workflows.push_ref(repo, local, conf, "diverged", f"{ref}/nested", force=False)

    # Pre-lock delta decision that flips to full under lock builds full under lock
    race_ref = "refs/heads/race-full"
    run_git(work_dir, "checkout", "-q", "-B", "race", c1)
    workflows.push_ref(repo, local, conf, "race", race_ref, force=False)
    race_c2 = commit(work_dir, "race-c2")
    bucket = _fake_bucket(repo)
    saw_lock_on_fallback: list[bool] = []

    def vanish_ref_under_lock(prefix: str | None) -> None:
        if prefix == repo.key("refs/"):
            bucket.on_list = None
            bucket.blob(repo.key(race_ref, f"{c1}.bundle")).delete()

    def spy_fallback_full(sha: str, dest: Path) -> Path:
        saw_lock_on_fallback.append(bucket.has_key(repo.key(race_ref, gcs.LOCK_NAME)))
        return real_create_full(sha, dest)

    bucket.on_list = vanish_ref_under_lock
    monkeypatch.setattr(local, "create_full_bundle", spy_fallback_full)
    workflows.push_ref(repo, local, conf, "race", race_ref, force=False)
    assert saw_lock_on_fallback == [True]
    assert [(b.kind, b.sha) for b in gcs.list_ref_bundles(repo, race_ref)] == [("full", race_c2)]

    # delete_ref delegate
    workflows.delete_ref(repo, gap_ref, lock_ttl=60, require_exists=True)
    assert gcs.list_ref_bundles(repo, gap_ref) == []


def test_fetch_ref_error_mapping_and_happy_path(repo: gcs.Repo, work_dir: Path, clone_dir: Path) -> None:
    src_local = LocalGit(work_dir)
    dst_local = LocalGit(clone_dir)
    ref = "refs/heads/main"
    uri = "gcs://bucket/my-repo"

    with pytest.raises(workflows.FetchError, match="invalid ref"):
        workflows.fetch_ref(repo, dst_local, "bad-ref", SHA_A, [], uri)

    with pytest.raises(workflows.FetchError, match="invalid ref"):
        workflows.fetch_ref(repo, dst_local, ref, "not-a-sha", [], uri)

    with pytest.raises(workflows.FetchError, match="broken at"):
        workflows.fetch_ref(repo, dst_local, ref, SHA_A, [], uri)

    # Upload real chain and delete tip blob -> BlobNotFoundError maps to FetchError
    shas, _ = upload_chain(repo, ref, work_dir, ["one", "two"])
    bundles = gcs.list_ref_bundles(repo, ref)
    missing_key = repo.key(ref, f"{shas[0]}-{shas[1]}.bundle")
    repo.bucket.blob(missing_key).delete()
    with pytest.raises(workflows.FetchError, match=f"broken at {shas[1]}; run git-gcs doctor {uri}"):
        workflows.fetch_ref(repo, dst_local, ref, shas[1], bundles, uri)

    # Re-upload tip blob, inject 503 StorageError -> propagates unmodified (NOT FetchError)
    tip_bundle = src_local.create_delta_bundle(shas[0], shas[1], work_dir / "tip2.bundle")
    gcs.upload_bundle(repo, ref, shas[1], tip_bundle, base=shas[0])

    def fail_503(_key: str) -> None:
        raise gcs_exceptions.ServiceUnavailable("transient 503")

    bucket = _fake_bucket(repo)
    bucket.on_download = fail_503
    with pytest.raises(gcs.StorageError, match="transient 503") as exc_info:
        workflows.fetch_ref(repo, dst_local, ref, shas[1], bundles, uri)
    assert not isinstance(exc_info.value, workflows.FetchError)
    bucket.on_download = None

    # Happy path fetches and applies chain
    workflows.fetch_ref(repo, dst_local, ref, shas[1], bundles, uri)
    assert dst_local.has_object(shas[1])


def test_deep_check_bundles_uses_cache_and_checks_uncached(repo: gcs.Repo) -> None:
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    good_key = repo.key(ref, f"{SHA_A}.bundle")
    bad_key = repo.key(ref, f"{SHA_B}.bundle")
    bucket.blob(good_key).upload_from_string(_valid_full_header(SHA_A, ref))
    bucket.blob(bad_key).upload_from_string(b"")
    bundles = gcs.list_ref_bundles(repo, ref)

    cache: dict[tuple[str, datetime], str | None] = {}
    bucket.clear_records()
    bad = workflows.deep_check_bundles(repo, bundles, cached=cache)
    assert bad_key in bad
    assert good_key not in bad
    assert len(cache) == 2
    assert len(bucket.range_reads) == 2

    bucket.clear_records()
    bad_cached = workflows.deep_check_bundles(repo, bundles, cached=cache)
    assert bad_cached == bad
    assert bucket.range_reads == []


def test_deep_check_bundles_storage_error_and_auth_error(repo: gcs.Repo) -> None:
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    key = repo.key(ref, f"{SHA_A}.bundle")
    bucket.blob(key).upload_from_string(_valid_full_header(SHA_A, ref))
    bundles = gcs.list_ref_bundles(repo, ref)

    def fail_storage(blob_key: str) -> None:
        del blob_key
        raise gcs_exceptions.ServiceUnavailable("backend timeout")

    bucket.on_download = fail_storage
    bad = workflows.deep_check_bundles(repo, bundles)
    assert key in bad
    assert bad[key] == "unreadable (503 backend timeout)"

    def fail_auth(blob_key: str) -> None:
        del blob_key
        raise GoogleAuthError("invalid credentials")

    bucket.on_download = fail_auth
    with pytest.raises(gcs.AuthError, match="invalid credentials"):
        workflows.deep_check_bundles(repo, bundles)


def test_delete_ref_enforces_protection_and_existence(repo: gcs.Repo) -> None:
    with pytest.raises(gcs.RefNotFoundError):
        workflows.delete_ref(repo, "refs/heads/missing", lock_ttl=60, require_exists=True)

    plant(repo, "refs/heads/main", SHA_A)
    gcs.protect_ref(repo, "refs/heads/main")
    with pytest.raises(gcs.ProtectedRefError):
        workflows.delete_ref(repo, "refs/heads/main", lock_ttl=60)


def test_delete_ref_raises_on_lock_loss_before_delete(repo: gcs.Repo) -> None:
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    bundle_key = plant(repo, ref, SHA_A)
    thief_lock: list[gcs.Lock] = []

    def steal_during_list(prefix: str | None) -> None:
        if prefix == repo.key(ref) + "/":
            bucket.on_list = None
            age_object(repo, repo.key(ref, gcs.LOCK_NAME), 120)
            stolen = gcs.acquire_lock(repo, ref, ttl=60)
            assert stolen is not None
            thief_lock.append(stolen)

    bucket.on_list = steal_during_list
    with pytest.raises(gcs.RefLockError):
        workflows.delete_ref(repo, ref, lock_ttl=60)

    assert bucket.has_key(bundle_key)
    assert len(thief_lock) == 1
    assert gcs.holds_lock(repo, thief_lock[0])


def test_push_ref_memoizes_is_ancestor_and_reports_ttl_on_lock_loss(
    repo: gcs.Repo,
    conf: Config,
    work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = LocalGit(work_dir)
    ref = "refs/heads/main"
    commit(work_dir, "c1")
    workflows.push_ref(repo, local, conf, "main", ref, force=False)

    # Fast-forward push (and auto-compaction push) must call is_ancestor at most once when head is unchanged
    ancestor_calls: list[tuple[str, str]] = []
    real_is_ancestor = local.is_ancestor

    def spy_is_ancestor(anc: str, desc: str) -> bool:
        ancestor_calls.append((anc, desc))
        return real_is_ancestor(anc, desc)

    monkeypatch.setattr(local, "is_ancestor", spy_is_ancestor)
    c2 = commit(work_dir, "c2")
    workflows.push_ref(repo, local, conf, "main", ref, force=False)
    assert len(ancestor_calls) == 1

    ancestor_calls.clear()
    commit(work_dir, "c3")
    tight_conf = Config(verbose=False, lock_ttl=45, max_chain=2)
    workflows.push_ref(repo, local, tight_conf, "main", ref, force=False)
    assert len(ancestor_calls) == 1

    # Lock loss during upload includes exact "(ttl Ns)" per spec §3 step 7
    bucket = _fake_bucket(repo)
    c4 = commit(work_dir, "c4")

    def steal_lock(key: str) -> None:
        if key.endswith(f"{c4}.bundle"):
            age_object(repo, repo.key(ref, gcs.LOCK_NAME), 120)
            assert gcs.acquire_lock(repo, ref, ttl=45) is not None

    bucket.on_upload = steal_lock
    with pytest.raises(gcs.RefLockError, match=r"lock expired during upload \(ttl 45s\), keeping old bundles"):
        workflows.push_ref(repo, local, tight_conf, "main", ref, force=False)
    assert c2 != c4


def test_fetch_batch_lists_bundles_once(repo: gcs.Repo, conf: Config, work_dir: Path, clone_dir: Path) -> None:
    src_local = LocalGit(work_dir)
    dst_local = LocalGit(clone_dir)
    sha_a = commit(work_dir, "a")
    workflows.push_ref(repo, src_local, conf, "main", "refs/heads/a", force=False)
    sha_b = commit(work_dir, "b")
    workflows.push_ref(repo, src_local, conf, "main", "refs/heads/b", force=False)

    bucket = _fake_bucket(repo)
    bucket.clear_records()
    workflows.fetch_batch(
        repo,
        dst_local,
        [("refs/heads/a", sha_a), ("refs/heads/b", sha_b)],
        "gcs://my-bucket/my-repo",
    )
    assert bucket.list_calls == 1
    assert dst_local.has_object(sha_a)
    assert dst_local.has_object(sha_b)
