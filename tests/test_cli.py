# pyright: basic

from datetime import timedelta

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
        f"refs/heads/main: would compact 3 bundles ({expected_bytes} bytes) into full {shas[-1][:12]}" in out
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


def test_doctor_keeps_stale_locks_by_default(repo):
    lock = _stale_lock(repo)

    cli.check_locks(repo, lock_ttl=60, clear=False)

    assert gcs.holds_lock(repo, lock)


def test_doctor_clears_stale_locks(repo):
    lock = _stale_lock(repo)

    cli.check_locks(repo, lock_ttl=60, clear=True)

    assert not gcs.holds_lock(repo, lock)


def test_doctor_delete_bundle_keeps_what_clients_see(repo):
    older, newer = "a" * 40, "b" * 40
    repo.bucket.blob(f"my-repo/refs/heads/main/{newer}.bundle").upload_from_string("")
    repo.bucket.blob(f"my-repo/refs/heads/main/{older}.bundle").upload_from_string("")
    repo.bucket.objects[f"my-repo/refs/heads/main/{older}.bundle"].updated -= timedelta(seconds=10)
    assert gcs.list_refs(repo) == {"refs/heads/main": newer}

    cli.check_conflicts(repo, delete_extra=True, lock_ttl=60)

    assert [b.sha for b in gcs.list_ref_bundles(repo, "refs/heads/main")] == [newer]
