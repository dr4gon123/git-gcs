# pyright: basic

import io
import logging

import pytest
from conftest import FakeBucket, age_object, commit, make_bundle, make_chain, run_git, upload_chain

from git_gcs import chain, gcs, remote
from git_gcs.infra import Config
from git_gcs.local_git import GitError, LocalGit

URI = "gcs://bucket/my-repo"


def _push(repo, conf, refspec):
    return remote.push_refspec(repo, conf, URI, refspec)


def _ref_bundles(repo, ref):
    return gcs.list_all_bundles(repo).get(ref, [])


def _record_downloads(monkeypatch):
    real = gcs.download_blob
    keys: list[str] = []

    def spy(repo, key, path):
        keys.append(key)
        real(repo, key, path)

    monkeypatch.setattr(gcs, "download_blob", spy)
    return keys


def _record_uploads(monkeypatch):
    real = gcs.upload_bundle
    calls: list[tuple[str, str, str | None]] = []

    def spy(repo, ref, sha, path, base=None):
        calls.append((ref, sha, base))
        return real(repo, ref, sha, path, base)

    monkeypatch.setattr(gcs, "upload_bundle", spy)
    return calls


def _upload(repo, ref, filename, path):
    repo.bucket.blob(repo.key(ref, filename)).upload_from_filename(str(path))


def test_push_fetch_roundtrip(repo, conf, work_dir, clone_dir, monkeypatch):
    sha = commit(work_dir, "a")

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    assert remote.list_cmd(repo) == [f"{sha} refs/heads/main", "@refs/heads/main HEAD"]
    assert [k for k in repo.bucket.objects if k.endswith("LOCK.lock")] == []

    monkeypatch.chdir(clone_dir)
    remote.fetch_ref(repo, "refs/heads/main", sha, _ref_bundles(repo, "refs/heads/main"), URI)
    assert run_git(clone_dir, "cat-file", "-t", sha) == "commit"


def test_fetch_fast_path_skips_downloads(repo, conf, work_dir, clone_dir, monkeypatch):
    sha = commit(work_dir, "a")
    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    monkeypatch.chdir(clone_dir)
    remote.fetch_ref(repo, "refs/heads/main", sha, _ref_bundles(repo, "refs/heads/main"), URI)
    assert run_git(clone_dir, "cat-file", "-t", sha) == "commit"

    # the second fetch finds the head locally: zero downloads
    keys = _record_downloads(monkeypatch)
    remote.fetch_ref(repo, "refs/heads/main", sha, _ref_bundles(repo, "refs/heads/main"), URI)
    assert keys == []


def test_non_fast_forward_rejected(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    run_git(work_dir, "checkout", "-q", "--orphan", "other")
    diverged = commit(work_dir, "b")

    status = _push(repo, conf, "refs/heads/other:refs/heads/main")
    assert status.startswith("error refs/heads/main non-fast-forward")

    assert _push(repo, conf, "+refs/heads/other:refs/heads/main") == "ok refs/heads/main"
    assert gcs.list_refs(repo) == {"refs/heads/main": diverged}


def test_force_push_to_protected_rejected(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    gcs.protect_ref(repo, "refs/heads/main")

    assert "protected" in _push(repo, conf, "+refs/heads/main:refs/heads/main")
    assert "protected" in _push(repo, conf, ":refs/heads/main")


def test_push_rejects_nested_ref(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/foo/bar")

    assert "conflicts with existing ref refs/heads/foo/bar" in _push(
        repo, conf, "refs/heads/main:refs/heads/foo"
    )


def test_delete_ref_keeps_nested_protected_ref(repo, conf, work_dir):
    sha = commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/foo/bar")
    gcs.protect_ref(repo, "refs/heads/foo/bar")

    assert _push(repo, conf, ":refs/heads/foo") == "ok refs/heads/foo"
    assert gcs.list_refs(repo) == {"refs/heads/foo/bar": sha}
    assert gcs.is_protected(repo, "refs/heads/foo/bar")


def test_repush_of_stored_sha_keeps_bundle(repo, conf, work_dir):
    sha = commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    # a leftover newer bundle, e.g. from a cleanup that failed
    other = "f" * 40
    repo.bucket.blob(f"my-repo/refs/heads/main/{other}.bundle").upload_from_string("x")
    age_object(repo, f"my-repo/refs/heads/main/{sha}.bundle", 10)

    assert _push(repo, conf, "+refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    assert gcs.list_refs(repo) == {"refs/heads/main": sha}


def test_push_blocked_by_fresh_lock(repo, conf, work_dir):
    commit(work_dir, "a")
    gcs.acquire_lock(repo, "refs/heads/main", ttl=60)

    status = _push(repo, conf, "refs/heads/main:refs/heads/main")
    assert status.startswith('error refs/heads/main "failed to acquire ref lock')
    assert "\n" not in status


def test_push_bare_sha_refspec(repo, conf, work_dir):
    sha = commit(work_dir, "a")

    assert _push(repo, conf, f"{sha}:refs/heads/x") == "ok refs/heads/x"
    assert gcs.list_refs(repo) == {"refs/heads/x": sha}


def test_push_cleans_up_temp_refs(repo, conf, work_dir):
    commit(work_dir, "a")
    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    commit(work_dir, "b")
    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    run_git(work_dir, "checkout", "-q", "--orphan", "other")
    commit(work_dir, "c")
    assert _push(repo, conf, "+refs/heads/other:refs/heads/main") == "ok refs/heads/main"

    # the pinned temp ref (refs/gcs-temp/push-<uuid>) never outlives the push, any outcome
    assert run_git(work_dir, "for-each-ref", "refs/gcs-temp") == ""


def test_push_cleans_up_temp_refs_after_bundle_failure(repo, conf, work_dir, monkeypatch):
    real_run = LocalGit.run

    def failing_run(self, *args, input_text=None):
        if args[:2] == ("bundle", "create"):
            raise GitError(args, 128, "simulated bundle failure")
        return real_run(self, *args, input_text=input_text)

    monkeypatch.setattr(LocalGit, "run", failing_run)
    commit(work_dir, "a")

    status = _push(repo, conf, "refs/heads/main:refs/heads/main")
    assert status.startswith("error") and "simulated bundle failure" in status
    assert run_git(work_dir, "for-each-ref", "refs/gcs-temp") == ""


def test_push_fails_if_lock_lost_during_upload(repo, conf, work_dir, monkeypatch):
    commit(work_dir, "a")
    upload = gcs.upload_bundle

    def _upload_and_lose_lock(repo, ref, sha, path):
        key = upload(repo, ref, sha, path)
        del repo.bucket.objects[repo.key(ref, gcs.LOCK_NAME)]
        gcs.acquire_lock(repo, ref, ttl=60)
        return key

    monkeypatch.setattr(gcs, "upload_bundle", _upload_and_lose_lock)

    assert "lock expired during upload" in _push(repo, conf, "refs/heads/main:refs/heads/main")
    assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is None


def test_push_lock_lost_during_delta_upload_leaves_fork(repo, conf, work_dir, monkeypatch):
    commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    base = commit(work_dir, "b")
    _push(repo, conf, "refs/heads/main:refs/heads/main")  # chain: full(a) + delta(a-b)
    commit(work_dir, "c")
    fake = "e" * 40  # where the client that took over the lock pushed from the same base

    upload = gcs.upload_bundle

    def _upload_and_lose_lock(repo, ref, sha, path, base=None):
        repo.bucket.blob(repo.key(ref, f"{base}-{fake}.bundle")).upload_from_string("x")
        key = upload(repo, ref, sha, path, base)
        del repo.bucket.objects[repo.key(ref, gcs.LOCK_NAME)]
        gcs.acquire_lock(repo, ref, ttl=60)
        return key

    monkeypatch.setattr(gcs, "upload_bundle", _upload_and_lose_lock)

    assert "lock expired during upload" in _push(repo, conf, "refs/heads/main:refs/heads/main")
    # the disowned delta stays (kept bundles): it forked the chain; doctor resolves it later
    bundles = _ref_bundles(repo, "refs/heads/main")
    assert f"{base}-{fake}.bundle" in {b.key.rpartition("/")[2] for b in bundles}
    assert len(chain.head_bundles(bundles)) == 2
    assert chain.chain_gaps(bundles) == []


def test_invalid_refspec(repo, conf):
    assert _push(repo, conf, "refs/heads/main") == "error refs/heads/main invalid refspec"
    assert _push(repo, conf, "refs/heads/main:refs/heads/../x") == "error refs/heads/../x invalid refspec"


def test_push_no_op_at_head(repo, conf, work_dir, monkeypatch):
    commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    before = set(repo.bucket.objects)
    uploads = _record_uploads(monkeypatch)

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    assert _push(repo, conf, "+refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    # nothing uploaded for a head-equal push, forced or not (git bundle create refuses empty
    # ranges); the lock is taken and released, leaving the stored bundles untouched
    assert uploads == []
    assert set(repo.bucket.objects) == before


def test_push_no_op_sets_head_when_unset(repo, conf, work_dir):
    """Every successful push leaves HEAD pointing at dst (spec §3 step 8), no-op or not."""
    commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    del repo.bucket.objects["my-repo/HEAD"]  # HEAD lost, e.g. wiped by another client's cleanup
    assert gcs.get_head(repo) is None

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    assert gcs.get_head(repo) == "refs/heads/main"  # the no-op still leaves HEAD pointing at main


def test_push_fast_forward_appends_delta(repo, conf, work_dir):
    first = commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    second = commit(work_dir, "b")
    before = set(repo.bucket.objects)

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    bundles = {b.sha: b for b in _ref_bundles(repo, "refs/heads/main")}
    assert set(bundles) == {first, second}
    assert (bundles[first].kind, bundles[first].base) == ("full", None)
    assert (bundles[second].kind, bundles[second].base) == ("delta", first)
    # append-only: exactly the delta link was added, nothing deleted
    assert set(repo.bucket.objects) == before | {repo.key("refs/heads/main", f"{first}-{second}.bundle")}


def test_push_at_chain_threshold_becomes_compaction(repo, work_dir, monkeypatch):
    conf = Config(verbose=False, lock_ttl=60, max_chain=3)
    shas = []
    for n in "abc":
        shas.append(commit(work_dir, n))
        _push(repo, conf, "refs/heads/main:refs/heads/main")
    first, second, third = shas
    assert {(b.kind, b.sha) for b in _ref_bundles(repo, "refs/heads/main")} == {
        ("full", first),
        ("delta", second),
        ("delta", third),
    }
    uploads = _record_uploads(monkeypatch)
    fourth = commit(work_dir, "d")

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    # the push that would reach the threshold IS the compaction (spec §5): one full uploaded,
    # no delta at all, the entire old chain deleted
    assert uploads == [("refs/heads/main", fourth, None)]
    assert [(b.kind, b.sha) for b in _ref_bundles(repo, "refs/heads/main")] == [("full", fourth)]
    assert gcs.list_refs(repo) == {"refs/heads/main": fourth}


def test_push_one_below_threshold_appends_delta(repo, work_dir, monkeypatch):
    conf = Config(verbose=False, lock_ttl=60, max_chain=3)
    first = commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    second = commit(work_dir, "b")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    uploads = _record_uploads(monkeypatch)
    third = commit(work_dir, "c")

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    # one delta below the threshold: a plain delta append, no compaction
    assert uploads == [("refs/heads/main", third, second)]
    assert {(b.kind, b.sha) for b in _ref_bundles(repo, "refs/heads/main")} == {
        ("full", first),
        ("delta", second),
        ("delta", third),
    }


def test_push_zero_max_chain_keeps_appending_deltas(repo, work_dir):
    conf = Config(verbose=False, lock_ttl=60, max_chain=0)
    shas = []
    for n in "abcde":
        shas.append(commit(work_dir, n))
        _push(repo, conf, "refs/heads/main:refs/heads/main")

    # 0 disables auto-compaction: deltas accumulate past any threshold
    assert {(b.kind, b.sha) for b in _ref_bundles(repo, "refs/heads/main")} == {
        ("full", shas[0]),
        *[("delta", s) for s in shas[1:]],
    }
    assert gcs.list_refs(repo) == {"refs/heads/main": shas[-1]}


def test_push_stale_compaction_guess_falls_back_to_delta(repo, work_dir, monkeypatch):
    conf = Config(verbose=False, lock_ttl=60, max_chain=3)
    shas = []
    for n in "abc":
        shas.append(commit(work_dir, n))
        _push(repo, conf, "refs/heads/main:refs/heads/main")
    third = shas[-1]
    compacted = make_bundle(work_dir, "compacted.bundle", "main")  # another client's full of the head
    fourth = commit(work_dir, "d")

    real_list = gcs.list_ref_bundles

    def list_then_compact(r, ref):
        # a concurrent client compacts right after our pre-lock read; we still see the stale listing
        bundles = real_list(r, ref)
        key = gcs.upload_bundle(r, ref, third, compacted)
        for old in bundles:
            if old.key != key:
                gcs.delete_blob(r, old.key)
        return bundles

    monkeypatch.setattr(gcs, "list_ref_bundles", list_then_compact)

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    # the stale guess fell back to a plain delta on top of the compacted chain
    assert {(b.kind, b.sha) for b in _ref_bundles(repo, "refs/heads/main")} == {
        ("full", third),
        ("delta", fourth),
    }


def test_push_force_resets_chain(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    commit(work_dir, "b")
    _push(repo, conf, "refs/heads/main:refs/heads/main")  # chain: full(a) + delta(a-b)
    run_git(work_dir, "checkout", "-q", "--orphan", "other")
    diverged = commit(work_dir, "c")

    assert _push(repo, conf, "+refs/heads/other:refs/heads/main") == "ok refs/heads/main"
    assert gcs.list_refs(repo) == {"refs/heads/main": diverged}
    # upload-then-delete: the old chain's fulls and deltas are wiped, one fresh full remains
    assert [b.key for b in _ref_bundles(repo, "refs/heads/main")] == [
        repo.key("refs/heads/main", f"{diverged}.bundle")
    ]


def test_push_self_heals_broken_chain(repo, conf, work_dir):
    first = commit(work_dir, "a")
    _push(repo, conf, "refs/heads/main:refs/heads/main")
    # a delta whose base nothing provides, e.g. from a crash mid-delete on a force reset
    orphan = "f" * 40
    repo.bucket.blob(repo.key("refs/heads/main", f"{orphan}-{first}.bundle")).upload_from_string("x")
    second = commit(work_dir, "b")

    assert _push(repo, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    # the gapped chain is never extended by a delta: the push resets it to one fresh full
    assert [b.key for b in _ref_bundles(repo, "refs/heads/main")] == [
        repo.key("refs/heads/main", f"{second}.bundle")
    ]
    assert gcs.list_refs(repo) == {"refs/heads/main": second}


def test_fetch_prefers_full_of_head(repo, work_dir, clone_dir, monkeypatch):
    shas, _ = upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    full = make_bundle(work_dir, "head.bundle", "main")  # e.g. a compaction leftover full of the head
    _upload(repo, "refs/heads/main", f"{shas[-1]}.bundle", full)

    monkeypatch.chdir(clone_dir)
    keys = _record_downloads(monkeypatch)
    remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)

    # one download replaces the whole chain walk
    assert keys == [repo.key("refs/heads/main", f"{shas[-1]}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", shas[-1]) == "commit"


def test_fetch_skips_present_prefix(repo, work_dir, clone_dir, monkeypatch):
    shas, files = make_chain(work_dir, ["a", "b", "c"])
    _upload(repo, "refs/heads/main", f"{shas[0]}.bundle", files[f"{shas[0]}.bundle"])
    _upload(repo, "refs/heads/main", f"{shas[0]}-{shas[1]}.bundle", files[f"{shas[0]}-{shas[1]}.bundle"])
    monkeypatch.chdir(clone_dir)
    remote.fetch_ref(repo, "refs/heads/main", shas[1], _ref_bundles(repo, "refs/heads/main"), URI)
    assert run_git(clone_dir, "for-each-ref", "refs/gcs-temp") == ""  # scratch refs never leak

    _upload(repo, "refs/heads/main", f"{shas[1]}-{shas[2]}.bundle", files[f"{shas[1]}-{shas[2]}.bundle"])
    keys = _record_downloads(monkeypatch)
    remote.fetch_ref(repo, "refs/heads/main", shas[2], _ref_bundles(repo, "refs/heads/main"), URI)

    # only the link the client is missing is downloaded
    assert keys == [repo.key("refs/heads/main", f"{shas[1]}-{shas[2]}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", shas[2]) == "commit"


def test_fetch_shares_history_across_refs(repo, work_dir, clone_dir, monkeypatch):
    shas, files = upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    monkeypatch.chdir(clone_dir)
    remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)

    tip = commit(work_dir, "d")
    link = make_bundle(work_dir, "d.bundle", f"{shas[-1]}..main")
    for filename, path in files.items():
        _upload(repo, "refs/heads/other", filename, path)
    _upload(repo, "refs/heads/other", f"{shas[-1]}-{tip}.bundle", link)

    keys = _record_downloads(monkeypatch)
    remote.fetch_ref(repo, "refs/heads/other", tip, _ref_bundles(repo, "refs/heads/other"), URI)

    # main's objects complete other's chain prefix: only its last link is downloaded
    assert keys == [repo.key("refs/heads/other", f"{shas[-1]}-{tip}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", tip) == "commit"


def test_fetch_reports_gap(repo, work_dir, clone_dir, monkeypatch):
    shas, files = make_chain(work_dir, ["a", "b", "c"])
    _upload(repo, "refs/heads/main", f"{shas[0]}.bundle", files[f"{shas[0]}.bundle"])
    # the middle link is missing: nothing provides shas[1], so the chain cannot be applied
    _upload(repo, "refs/heads/main", f"{shas[1]}-{shas[2]}.bundle", files[f"{shas[1]}-{shas[2]}.bundle"])
    monkeypatch.chdir(clone_dir)

    with pytest.raises(remote.FetchError) as ex:
        remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)
    assert str(ex.value) == f"chain for refs/heads/main is broken at {shas[-1]}; run git-gcs doctor {URI}"


def test_fetch_cleans_up_temp_refs_after_failure(repo, work_dir, tmp_path, monkeypatch):
    shas, _ = upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c", "d"])
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[1]}-{shas[2]}.bundle")).upload_from_string("garbage")

    broken = tmp_path / "broken-clone"
    run_git(tmp_path, "init", "-q", "-b", "main", broken.name)
    monkeypatch.chdir(broken)
    with pytest.raises(remote.FetchError):
        remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)
    # the first two links were applied and left scratch refs; the failure still cleans them up
    assert run_git(broken, "for-each-ref", "refs/gcs-temp") == ""


def test_fetch_fails_on_corrupt_bundle(repo, clone_dir, monkeypatch):
    sha = "a" * 40
    repo.bucket.blob(f"my-repo/refs/heads/main/{sha}.bundle").upload_from_string("garbage")
    monkeypatch.chdir(clone_dir)

    with pytest.raises(remote.FetchError):
        remote.fetch_ref(repo, "refs/heads/main", sha, _ref_bundles(repo, "refs/heads/main"), URI)


def test_option_cmd():
    assert remote.option_cmd("option verbosity 2") == "ok"
    assert logging.getLogger("git_gcs").level == logging.DEBUG
    assert remote.option_cmd("option verbosity 1") == "ok"
    assert logging.getLogger("git_gcs").level == logging.WARNING
    assert remote.option_cmd("option verbosity x") == "unsupported"
    assert remote.option_cmd("option progress true") == "unsupported"


def test_protocol_session(repo, conf, work_dir):
    sha = commit(work_dir, "a")
    stdin = io.StringIO("capabilities\npush refs/heads/main:refs/heads/main\n\nlist\n\n")
    stdout = io.StringIO()

    remote.run(repo, conf, URI, stdin, stdout)

    assert stdout.getvalue() == (
        f"push\nfetch\noption\n\nok refs/heads/main\n\n{sha} refs/heads/main\n@refs/heads/main HEAD\n\n"
    )


def test_push_malformed_command_and_uri_sanitization(repo, conf, work_dir):
    # Malformed push line without a space must return an error frame, not crash with IndexError
    stdin = io.StringIO("push\n\n")
    stdout = io.StringIO()
    remote.run(repo, conf, URI, stdin, stdout)
    assert stdout.getvalue() == "error  invalid refspec\n\n"

    # Even if an untrusted URI containing newlines/quotes reaches push_refspec, output is one safe line
    commit(work_dir, "a")
    gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    status = remote.push_refspec(
        repo, conf, 'gcs://b/p\nok refs/heads/evil"x', "refs/heads/main:refs/heads/main"
    )
    assert "\n" not in status
    assert status.count('"') == 2

    # Invalid refspec containing newlines/quotes is also sanitized to one safe line
    bad_status = remote.push_refspec(repo, conf, URI, 'refs/heads/main:refs/heads/bad\nok refs/heads/evil"x')
    assert bad_status.startswith("error ")
    assert "\n" not in bad_status
    assert '"' not in bad_status


def test_push_fetch_roundtrip_with_spaces_in_prefix(conf, work_dir, clone_dir, monkeypatch):
    spaced_uri = "gcs://my-bucket/MY CLIENT.git"
    bucket_name, prefix = gcs.parse_uri(spaced_uri)
    assert (bucket_name, prefix) == ("my-bucket", "MY CLIENT.git")
    spaced_repo = gcs.Repo(bucket=FakeBucket(), prefix=prefix)

    commit(work_dir, "a")
    assert (
        remote.push_refspec(spaced_repo, conf, spaced_uri, "refs/heads/main:refs/heads/main")
        == "ok refs/heads/main"
    )
    second_sha = commit(work_dir, "b")
    assert (
        remote.push_refspec(spaced_repo, conf, spaced_uri, "refs/heads/main:refs/heads/main")
        == "ok refs/heads/main"
    )
    assert remote.list_cmd(spaced_repo) == [f"{second_sha} refs/heads/main", "@refs/heads/main HEAD"]

    monkeypatch.chdir(clone_dir)
    remote.fetch_ref(
        spaced_repo,
        "refs/heads/main",
        second_sha,
        _ref_bundles(spaced_repo, "refs/heads/main"),
        spaced_uri,
    )
    assert run_git(clone_dir, "cat-file", "-t", second_sha) == "commit"
