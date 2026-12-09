# pyright: basic

import io
import subprocess
from datetime import timedelta

import pytest
from conftest import commit, run_git

from git_gcs import gcs, remote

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


def _bundle(work_dir, name, *revs):
    path = work_dir / name
    run_git(work_dir, "bundle", "create", str(path), *revs)
    return path


def _upload(repo, ref, filename, path):
    repo.bucket.blob(repo.key(ref, filename)).upload_from_filename(str(path))


def _make_chain(work_dir, names):
    """Commit the names in order, creating a full bundle of the first commit and a delta per step.

    Returns (shas, {storage filename: local bundle path}) following the base-in-key convention.
    """
    shas, files = [], {}
    for i, name in enumerate(names):
        shas.append(commit(work_dir, name))
        prefix = "" if i == 0 else f"{shas[i - 1]}-"
        files[f"{prefix}{shas[-1]}.bundle"] = _bundle(
            work_dir, f"chain-{i}.bundle", "main" if i == 0 else f"{shas[i - 1]}..main"
        )
    return shas, files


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
    repo.bucket.objects[f"my-repo/refs/heads/main/{sha}.bundle"].updated -= timedelta(seconds=10)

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
    real_git = remote.git

    def failing_git(*args):
        if args[:2] == ("bundle", "create"):
            raise subprocess.CalledProcessError(128, "git bundle create")
        return real_git(*args)

    monkeypatch.setattr(remote, "git", failing_git)
    commit(work_dir, "a")

    assert _push(repo, conf, "refs/heads/main:refs/heads/main").startswith("error")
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


def test_invalid_refspec(repo, conf):
    assert _push(repo, conf, "refs/heads/main") == "error refs/heads/main invalid refspec"
    assert _push(repo, conf, "refs/heads/main:refs/heads/../x") == "error refs/heads/../x invalid refspec"


def test_fetch_prefers_full_of_head(repo, conf, work_dir, clone_dir, monkeypatch):
    shas, files = _make_chain(work_dir, ["a", "b", "c"])
    for filename, path in files.items():
        _upload(repo, "refs/heads/main", filename, path)
    full = _bundle(work_dir, "head.bundle", "main")  # e.g. a compaction leftover full of the head
    _upload(repo, "refs/heads/main", f"{shas[-1]}.bundle", full)

    monkeypatch.chdir(clone_dir)
    keys = _record_downloads(monkeypatch)
    remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)

    # one download replaces the whole chain walk
    assert keys == [repo.key("refs/heads/main", f"{shas[-1]}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", shas[-1]) == "commit"


def test_fetch_skips_present_prefix(repo, conf, work_dir, clone_dir, monkeypatch):
    shas, files = _make_chain(work_dir, ["a", "b", "c"])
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


def test_fetch_shares_history_across_refs(repo, conf, work_dir, clone_dir, monkeypatch):
    shas, files = _make_chain(work_dir, ["a", "b", "c"])
    for filename, path in files.items():
        _upload(repo, "refs/heads/main", filename, path)
    monkeypatch.chdir(clone_dir)
    remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)

    tip = commit(work_dir, "d")
    link = _bundle(work_dir, "d.bundle", f"{shas[-1]}..main")
    for filename, path in files.items():
        _upload(repo, "refs/heads/other", filename, path)
    _upload(repo, "refs/heads/other", f"{shas[-1]}-{tip}.bundle", link)

    keys = _record_downloads(monkeypatch)
    remote.fetch_ref(repo, "refs/heads/other", tip, _ref_bundles(repo, "refs/heads/other"), URI)

    # main's objects complete other's chain prefix: only its last link is downloaded
    assert keys == [repo.key("refs/heads/other", f"{shas[-1]}-{tip}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", tip) == "commit"


def test_fetch_reports_gap(repo, conf, work_dir, clone_dir, monkeypatch):
    shas, files = _make_chain(work_dir, ["a", "b", "c"])
    _upload(repo, "refs/heads/main", f"{shas[0]}.bundle", files[f"{shas[0]}.bundle"])
    # the middle link is missing: nothing provides shas[1], so the chain cannot be applied
    _upload(repo, "refs/heads/main", f"{shas[1]}-{shas[2]}.bundle", files[f"{shas[1]}-{shas[2]}.bundle"])
    monkeypatch.chdir(clone_dir)

    with pytest.raises(remote.FetchError) as ex:
        remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)
    assert str(ex.value) == f"chain for refs/heads/main is broken at {shas[-1]}; run git-gcs doctor {URI}"


def test_fetch_cleans_up_temp_refs_after_failure(repo, conf, work_dir, tmp_path, monkeypatch):
    shas, files = _make_chain(work_dir, ["a", "b", "c", "d"])
    for filename, path in files.items():
        _upload(repo, "refs/heads/main", filename, path)
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[1]}-{shas[2]}.bundle")).upload_from_string("garbage")

    broken = tmp_path / "broken-clone"
    run_git(tmp_path, "init", "-q", "-b", "main", broken.name)
    monkeypatch.chdir(broken)
    with pytest.raises(remote.FetchError):
        remote.fetch_ref(repo, "refs/heads/main", shas[-1], _ref_bundles(repo, "refs/heads/main"), URI)
    # the first two links were applied and left scratch refs; the failure still cleans them up
    assert run_git(broken, "for-each-ref", "refs/gcs-temp") == ""


def test_fetch_fails_on_corrupt_bundle(repo, work_dir, clone_dir, monkeypatch):
    sha = "a" * 40
    repo.bucket.blob(f"my-repo/refs/heads/main/{sha}.bundle").upload_from_string("garbage")
    monkeypatch.chdir(clone_dir)

    with pytest.raises(remote.FetchError):
        remote.fetch_ref(repo, "refs/heads/main", sha, _ref_bundles(repo, "refs/heads/main"), URI)


def test_option_cmd():
    assert remote.option_cmd("option verbosity 1") == "ok"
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
