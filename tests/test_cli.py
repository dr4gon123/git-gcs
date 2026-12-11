# pyright: basic

from datetime import timedelta

import pytest
from conftest import commit, run_git

from git_gcs import cli, gcs

ORPHAN = "0" * 40  # 40-hex but never planted: no bundle provides it


def _stale_lock(repo):
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    repo.bucket.objects[lock.key].time_created -= timedelta(seconds=120)
    return lock


def _bundle(work_dir, name, *revs):
    path = work_dir / name
    run_git(work_dir, "bundle", "create", str(path), *revs)
    return path


def _plant(repo, ref, tip, base=None):
    """Plant a bundle key: a full for tip, or a delta link base->tip when base is given."""
    name = f"{tip}.bundle" if base is None else f"{base}-{tip}.bundle"
    key = repo.key(ref, name)
    repo.bucket.blob(key).upload_from_string("")
    return key


def _age(repo, key, seconds):
    obj = repo.bucket.objects[key]
    obj.time_created -= timedelta(seconds=seconds)
    obj.updated -= timedelta(seconds=seconds)


def _upload_chain(repo, ref, work_dir, names):
    """Commit names in order on main and upload the resulting chain (full + deltas) to ref."""
    shas, files = [], {}
    for i, name in enumerate(names):
        shas.append(commit(work_dir, name))
        prefix = "" if i == 0 else f"{shas[i - 1]}-"
        files[f"{prefix}{shas[-1]}.bundle"] = _bundle(
            work_dir, f"chain-{i}.bundle", "main" if i == 0 else f"{shas[i - 1]}..main"
        )
    for filename, path in files.items():
        repo.bucket.blob(repo.key(ref, filename)).upload_from_filename(str(path))
    return shas, files


def _health(repo, ref="refs/heads/main"):
    return cli.chain_health(gcs.list_ref_bundles(repo, ref))


def test_chain_health_healthy(repo):
    _plant(repo, "refs/heads/main", "a" * 40)
    _plant(repo, "refs/heads/main", "b" * 40, base="a" * 40)
    _plant(repo, "refs/heads/main", "c" * 40, base="b" * 40)

    health = _health(repo)

    assert health.state == "healthy"
    assert health.winner.sha == "c" * 40
    assert [(b.kind, b.sha) for b in health.chain] == [
        ("full", "a" * 40),
        ("delta", "b" * 40),
        ("delta", "c" * 40),
    ]
    assert health.extra == []


def test_chain_health_redundant_full(repo):
    # mid-compaction leftover: a full of the head plus the links it supersedes
    a, b = _plant(repo, "refs/heads/main", "a" * 40), _plant(repo, "refs/heads/main", "b" * 40, base="a" * 40)
    _plant(repo, "refs/heads/main", "b" * 40)

    health = _health(repo)

    assert health.state == "redundant"
    assert health.winner.sha == "b" * 40
    assert [b.key for b in health.extra] == sorted([a, b])


def test_chain_health_fork(repo):
    _plant(repo, "refs/heads/main", "a" * 40)
    _plant(repo, "refs/heads/main", "b" * 40, base="a" * 40)
    _age(repo, repo.key("refs/heads/main", f"{'a' * 40}-{'b' * 40}.bundle"), 30)
    _plant(repo, "refs/heads/main", "d" * 40)  # a freshly reset full: the newest head

    health = _health(repo)

    assert health.state == "fork"
    assert health.winner.sha == "d" * 40  # clients see pick_newest's winner
    assert sorted(b.sha for b in health.extra) == ["a" * 40, "b" * 40]  # the loser chain


def test_chain_health_gap(repo):
    c, d = (
        _plant(repo, "refs/heads/main", "c" * 40, base=ORPHAN),
        _plant(repo, "refs/heads/main", "d" * 40, base="c" * 40),
    )

    health = _health(repo)

    assert health.state == "gap"  # clients see d, but fetching fails mid-walk
    assert health.winner.sha == "d" * 40
    assert [b.key for b in health.chain] == sorted([c, d])  # the broken chain itself
    assert health.extra == []  # nothing to delete: the head's broken chain is kept


def test_chain_health_garbage(repo):
    _plant(repo, "refs/heads/main", "a" * 40)
    _plant(repo, "refs/heads/main", "b" * 40, base="a" * 40)
    _plant(repo, "refs/heads/main", "c" * 40, base="b" * 40)
    orphan = _plant(repo, "refs/heads/main", "c" * 40, base=ORPHAN)  # a crashed side upload

    health = _health(repo)

    assert health.state == "garbage"
    assert health.winner.sha == "c" * 40
    assert [b.key for b in health.extra] == [orphan]


def test_chain_health_deep_mismatch_is_garbage(repo):
    _plant(repo, "refs/heads/main", "a" * 40)
    key = _plant(repo, "refs/heads/main", "b" * 40, base="a" * 40)

    health = cli.chain_health(gcs.list_ref_bundles(repo, "refs/heads/main"), {key: "prerequisite mismatch"})

    assert health.state == "garbage"
    assert [b.key for b in health.extra] == [key]  # flagged bundles are what --repair deletes
    assert health.winner.sha == "a" * 40  # the flagged bundle is out of the graph


def test_compact_collapses_all_refs_and_keeps_heads(repo, work_dir, capsys):
    shas, files = _upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    for filename, path in files.items():
        repo.bucket.blob(repo.key("refs/heads/other", filename)).upload_from_filename(str(path))
    heads = {"refs/heads/main": shas[-1], "refs/heads/other": shas[-1]}
    assert gcs.list_refs(repo) == heads

    cli.compact_repo(repo, lock_ttl=60)

    out = capsys.readouterr().out
    assert f"refs/heads/main: compacted 3 bundles into full {shas[-1][:12]}" in out
    assert f"refs/heads/other: compacted 3 bundles into full {shas[-1][:12]}" in out
    for ref in heads:
        assert [(b.kind, b.sha) for b in gcs.list_ref_bundles(repo, ref)] == [("full", shas[-1])]
    assert gcs.list_refs(repo) == heads  # compact never forks: the heads are identical before/after
    assert "my-repo/HEAD" not in repo.bucket.objects  # HEAD bookkeeping untouched
    assert run_git(work_dir, "for-each-ref", "refs/gcs-temp") == ""  # the pinned temp ref never leaks


def test_compact_dry_run_reports_without_mutating(repo, work_dir, capsys):
    shas, files = _upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    # a chain this clone knows nothing about: dry-run reports the skip with its reason too
    repo.bucket.blob(repo.key("refs/heads/ghost", f"{'e' * 40}.bundle")).upload_from_string("")
    repo.bucket.blob(repo.key("refs/heads/ghost", f"{'e' * 40}-{'f' * 40}.bundle")).upload_from_string("")
    before = dict(repo.bucket.objects)
    expected_bytes = sum(path.stat().st_size for path in files.values())

    cli.compact_repo(repo, lock_ttl=60, dry_run=True)

    out = capsys.readouterr().out
    assert (
        f"refs/heads/main: 1 full + 2 deltas, would compact 3 bundles ({expected_bytes} bytes) into full {shas[-1][:12]}"
        in out
    )
    assert "refs/heads/ghost: local repo lacks tip" in out
    assert repo.bucket.objects == before  # nothing uploaded, nothing deleted


def test_compact_finishes_crash_leftovers(repo, work_dir, capsys):
    shas, _ = _upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    tip = shas[-1]
    head_full = _bundle(work_dir, "head.bundle", "main")
    # a crashed compaction uploaded its full-of-head but died before deleting the old chain
    repo.bucket.blob(repo.key("refs/heads/main", f"{tip}.bundle")).upload_from_filename(str(head_full))

    cli.compact_repo(repo, lock_ttl=60)

    assert [b.key.rpartition("/")[2] for b in gcs.list_ref_bundles(repo, "refs/heads/main")] == [
        f"{tip}.bundle"
    ]
    assert gcs.list_refs(repo) == {"refs/heads/main": tip}
    assert "compacted 3 bundles into full" in capsys.readouterr().out


def test_compact_skips_ref_missing_locally(repo, work_dir, capsys):
    # a chain pushed by another client; this clone's local repo lacks the tip
    repo.bucket.blob(repo.key("refs/heads/remote-only", f"{'e' * 40}.bundle")).upload_from_string("")
    repo.bucket.blob(repo.key("refs/heads/remote-only", f"{'e' * 40}-{'f' * 40}.bundle")).upload_from_string(
        ""
    )
    before = set(repo.bucket.objects)

    cli.compact_repo(repo, lock_ttl=60)

    out = capsys.readouterr().out
    assert "refs/heads/remote-only: local repo lacks tip" in out
    assert set(repo.bucket.objects) == before  # untouched; the run stays re-runnable


def test_compact_skips_forks(repo, work_dir, capsys):
    _upload_chain(repo, "refs/heads/main", work_dir, ["a", "b"])
    repo.bucket.blob(repo.key("refs/heads/main", f"{'e' * 40}.bundle")).upload_from_string("")  # fork head
    before = set(repo.bucket.objects)

    cli.compact_repo(repo, lock_ttl=60)

    assert "refs/heads/main: skipped, fork (2 heads); run git-gcs doctor" in capsys.readouterr().out
    assert set(repo.bucket.objects) == before  # fork losers are doctor's business, not compaction's


def test_compact_cmd_honors_env_lock_ttl_when_flag_absent(repo, work_dir, monkeypatch, capsys):
    """compact defaults to the same Config.lock_ttl a push uses (spec §5): GIT_REMOTE_GCS_LOCK_TTL."""
    _upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=3600)
    _age(repo, lock.key, 300)  # stale for the 60s default, fresh for the env TTL
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", "600")
    monkeypatch.setattr(gcs.Repo, "from_uri", classmethod(lambda cls, uri: repo))

    args = cli.create_parser().parse_args(["compact", "gcs://bucket/my-repo"])
    assert args.lock_ttl is None  # the env decides only when the flag is absent
    cli.compact_cmd(args)

    # the env TTL keeps the 300s lock fresh: compact skips instead of stealing it
    assert "skipped, failed to acquire ref lock" in capsys.readouterr().out
    assert "compacted" not in capsys.readouterr().out


def test_compact_cmd_lock_ttl_flag_overrides_env(repo, work_dir, monkeypatch, capsys):
    _upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=3600)
    _age(repo, lock.key, 300)  # stale for the explicit flag, fresh for the env TTL
    monkeypatch.setenv("GIT_REMOTE_GCS_LOCK_TTL", "600")
    monkeypatch.setattr(gcs.Repo, "from_uri", classmethod(lambda cls, uri: repo))

    args = cli.create_parser().parse_args(["compact", "gcs://bucket/my-repo", "--lock-ttl", "60"])
    cli.compact_cmd(args)

    assert "compacted 3 bundles into full" in capsys.readouterr().out  # the flag won: lock taken


def test_doctor_report_lines_are_chain_aware(repo, capsys):
    _plant(repo, "refs/heads/main", "a" * 40)
    _plant(repo, "refs/heads/main", "b" * 40, base="a" * 40)
    _plant(repo, "refs/heads/main", "c" * 40, base="b" * 40)
    _plant(repo, "refs/heads/wip", "e" * 40)
    gcs.protect_ref(repo, "refs/heads/main")
    gcs.set_head(repo, "refs/heads/main")

    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=False)

    out = capsys.readouterr().out
    assert f"  refs/heads/main -> {'c' * 12} [chain: 1 full + 2 deltas] [PROTECTED]" in out
    assert f"  refs/heads/wip -> {'e' * 12} [chain: 1 full + 0 deltas]" in out
    assert "All chains healthy." in out
    assert "No stale locks found." in out  # check_head/check_locks sections unchanged
    assert "HEAD -> refs/heads/main" in out


def test_doctor_report_line_names_fork_winner(repo, capsys):
    _plant(repo, "refs/heads/main", "a" * 40)
    _plant(repo, "refs/heads/main", "b" * 40, base="a" * 40)
    _age(repo, repo.key("refs/heads/main", f"{'a' * 40}-{'b' * 40}.bundle"), 30)
    _plant(repo, "refs/heads/main", "d" * 40)  # the newest head: what clients see

    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=False)

    out = capsys.readouterr().out
    assert f"  refs/heads/main -> {'d' * 12} [chain: 1 full + 0 deltas] [fork: clients see {'d' * 12}]" in out
    assert "FORK:" in out and "has 2 heads" in out


def test_doctor_empty_repo(repo, capsys):
    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=False)

    out = capsys.readouterr().out
    assert "No refs found. Repository appears empty." in out


def test_doctor_keeps_stale_locks_by_default(repo):
    lock = _stale_lock(repo)

    cli.check_locks(repo, lock_ttl=60, clear=False)

    assert gcs.holds_lock(repo, lock)


def test_doctor_clears_stale_locks(repo):
    lock = _stale_lock(repo)

    cli.check_locks(repo, lock_ttl=60, clear=True)

    assert not gcs.holds_lock(repo, lock)


def test_repair_fork_keeps_pick_newest_winner_and_deletes_loser_chain(repo, capsys):
    ref = "refs/heads/main"
    _plant(repo, ref, "a" * 40)
    _plant(repo, ref, "b" * 40, base="a" * 40)
    _age(repo, repo.key(ref, f"{'a' * 40}-{'b' * 40}.bundle"), 30)
    d = _plant(repo, ref, "d" * 40)  # newest head: the winner clients already see

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=False)

    assert [b.key for b in gcs.list_ref_bundles(repo, ref)] == [d]  # only the winner's chain stays
    assert f"Kept fork winner {'d' * 12}" in capsys.readouterr().out
    assert gcs.list_refs(repo) == {ref: "d" * 40}  # the head never moved


def test_repair_deletes_covered_links_and_keeps_live_chain(repo, capsys):
    ref = "refs/heads/main"
    _plant(repo, ref, "a" * 40)
    ab = _plant(repo, ref, "b" * 40, base="a" * 40)
    _plant(repo, ref, "b" * 40)  # a full of b: covers link a->b, but c extends the chain past it
    c = _plant(repo, ref, "c" * 40, base="b" * 40)  # uncovered link: the live chain, stays

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=False)

    remaining = sorted(b.key for b in gcs.list_ref_bundles(repo, ref))
    assert remaining == sorted([c, repo.key(ref, f"{'b' * 40}.bundle")])  # full of b + live link
    assert ab not in remaining  # the covered link went
    assert "Deleted 2 garbage bundle(s)" in capsys.readouterr().out


def test_repair_redundant_finishes_compaction(repo, capsys):
    ref = "refs/heads/main"
    _plant(repo, ref, "a" * 40)
    _plant(repo, ref, "b" * 40, base="a" * 40)
    _plant(repo, ref, "c" * 40, base="b" * 40)
    _plant(repo, ref, "c" * 40)  # crashed compaction: full of the head, links not yet deleted

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=False)

    keys = [b.key.rpartition("/")[2] for b in gcs.list_ref_bundles(repo, ref)]
    assert keys == [f"{'c' * 40}.bundle"]
    assert "Finished the compaction: deleted 3 covered link(s)" in capsys.readouterr().out


def test_repair_garbage_deletes_orphans(repo, capsys):
    ref = "refs/heads/main"
    _plant(repo, ref, "a" * 40)
    _plant(repo, ref, "b" * 40, base="a" * 40)
    orphan = _plant(repo, ref, "b" * 40, base=ORPHAN)  # invisible to clients

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=False)

    assert orphan not in [b.key for b in gcs.list_ref_bundles(repo, ref)]
    assert "Deleted 1 garbage bundle(s)" in capsys.readouterr().out


def test_repair_gap_reports_unreachable_head_and_self_heal(repo, capsys):
    ref = "refs/heads/main"
    c = _plant(repo, ref, "c" * 40, base=ORPHAN)  # base nothing provides: fetch fails mid-walk
    junk = _plant(repo, ref, "c" * 40, base="b" * 40)  # a broken sub-chain on no head's chain
    d = _plant(repo, ref, "d" * 40, base="c" * 40)  # the head, planted last: pick_newest's winner

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=False)

    keys = sorted(b.key for b in gcs.list_ref_bundles(repo, ref))
    assert keys == sorted([c, d])  # the head's broken chain is kept (reported, not fixable)...
    assert junk not in keys  # ...while the off-chain broken sub-chain went
    out = capsys.readouterr().out
    assert f"Head {'d' * 12} is unreachable (gap), not fixable; next push self-heals" in out
    assert "Deleted 1 broken bundle(s); next push self-heals" in out


def test_repair_skipped_on_lock_error(repo, capsys):
    ref = "refs/heads/main"
    _plant(repo, ref, "a" * 40)
    _plant(repo, ref, "b" * 40, base="a" * 40)
    orphan = _plant(repo, ref, "b" * 40, base=ORPHAN)
    gcs.acquire_lock(repo, ref, ttl=60)  # a fresh foreign lock blocks the repair

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=False)

    assert orphan in [b.key for b in gcs.list_ref_bundles(repo, ref)]  # nothing deleted
    assert "Skipped: failed to acquire ref lock" in capsys.readouterr().out


def test_repair_healthy_ref_is_untouched(repo, capsys):
    ref = "refs/heads/main"
    keys = [_plant(repo, ref, "a" * 40), _plant(repo, ref, "b" * 40, base="a" * 40)]
    before = dict(repo.bucket.objects)

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=False)

    assert sorted(b.key for b in gcs.list_ref_bundles(repo, ref)) == sorted(keys)
    assert repo.bucket.objects == before  # a healthy chain means zero object reads and writes
    assert "All chains healthy." in capsys.readouterr().out


def test_deep_clean_real_bundles_pass(repo, work_dir, capsys):
    ref = "refs/heads/main"
    shas, _ = _upload_chain(repo, ref, work_dir, ["a", "b"])

    cli.doctor(repo, repair=False, lock_ttl=60, clear_locks=False, deep=True)

    out = capsys.readouterr().out
    assert f"  refs/heads/main -> {shas[-1][:12]} [chain: 1 full + 1 delta]" in out
    assert "All chains healthy." in out and "DEEP MISMATCH" not in out


def test_deep_flags_delta_whose_header_base_differs_from_key(repo, work_dir, capsys):
    ref = "refs/heads/main"
    shas, _files = _upload_chain(repo, ref, work_dir, ["a", "b", "c"])
    # a delta a..c (header prerequisite a, tip c) planted under b-c's key: listing looks healthy,
    # only the header cross-check sees the lie
    wrong = _bundle(work_dir, "wrong-base.bundle", f"{shas[0]}..main")
    key = repo.key(ref, f"{shas[1]}-{shas[2]}.bundle")
    repo.bucket.blob(key).upload_from_filename(str(wrong))

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=True)

    out = capsys.readouterr().out
    assert f"DEEP MISMATCH: {key} (prerequisite(s) ['{shas[0]}'] != base {shas[1][:12]}" in out
    # the flagged bundle is garbage once, not twice: chain_health already folds deep mismatches
    # into extra, so the report must not add the deep-mismatch count again
    assert f"GARBAGE: {ref} has 1 bundle(s) on no head's chain; --repair deletes them" in out
    remaining = sorted(b.key.rpartition("/")[2] for b in gcs.list_ref_bundles(repo, ref))
    assert remaining == sorted([f"{shas[0]}.bundle", f"{shas[0]}-{shas[1]}.bundle"])  # live chain stays


def test_deep_flags_full_whose_ref_sha_differs_from_key_tip(repo, work_dir, capsys):
    ref = "refs/heads/main"
    shas, _ = _upload_chain(repo, ref, work_dir, ["a"])
    commit(work_dir, "other")  # main moves; its full names the new tip
    other_full = _bundle(work_dir, "other.bundle", "main")  # header names the new tip, key says shas[0]
    key = repo.key(ref, f"{shas[0]}.bundle")
    repo.bucket.blob(key).upload_from_filename(str(other_full))

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=True, lock_ttl=60, deep=True)

    out = capsys.readouterr().out
    assert f"DEEP MISMATCH: {key}" in out and f"don't name tip {shas[0][:12]}" in out
    assert key not in [b.key for b in gcs.list_ref_bundles(repo, ref)]  # repair deleted it
    assert "Deleted 1 garbage bundle(s); next push self-heals" in out  # nothing valid remains


def test_deep_never_compares_the_ref_name(repo, work_dir, capsys):
    _, files = _upload_chain(repo, "refs/heads/main", work_dir, ["a"])  # header says refs/heads/main
    # the same bundle content under another ref: a cosmetic name difference must not be flagged
    key = repo.key("refs/heads/feature", next(iter(files)))
    repo.bucket.blob(key).upload_from_filename(str(next(iter(files.values()))))

    cli.check_chains(repo, gcs.list_all_bundles(repo), repair=False, lock_ttl=60, deep=True)

    assert "All chains healthy." in capsys.readouterr().out


def test_doctor_flags_are_repair_and_deep(repo):
    args = cli.create_parser().parse_args(["doctor", "gcs://b/p", "--repair", "--deep", "--clear-locks"])
    assert args.repair and args.deep and args.clear_locks
    with pytest.raises(SystemExit):  # --delete-bundle is gone: clean break (spec §11)
        cli.create_parser().parse_args(["doctor", "gcs://b/p", "--delete-bundle"])


def test_delete_branch_removes_whole_chain(repo):
    ref = "refs/heads/x"
    _plant(repo, ref, "a" * 40)
    _plant(repo, ref, "b" * 40, base="a" * 40)
    _plant(repo, ref, "c" * 40, base="b" * 40)
    gcs.set_head(repo, ref)

    cli.delete_branch(repo, ref, lock_ttl=60)

    assert gcs.list_all_bundles(repo) == {}
    assert gcs.get_head(repo) is None  # deleting the ref HEAD points at also clears HEAD


def test_delete_branch_refuses_protected(repo):
    ref = "refs/heads/main"
    key = _plant(repo, ref, "a" * 40)
    gcs.protect_ref(repo, ref)

    with pytest.raises(SystemExit):
        cli.delete_branch(repo, ref, lock_ttl=60)

    assert key in [b.key for b in gcs.list_ref_bundles(repo, ref)]  # nothing deleted
