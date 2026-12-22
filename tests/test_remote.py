import io
import logging
import sys

import pytest
from google.auth.exceptions import GoogleAuthError
from helpers import (
    ORPHAN,
    FakeBucket,
    age_object,
    commit,
    make_bundle,
    make_chain,
    run_git,
    upload_chain,
)

from git_gcs import chain, gcs, remote, workflows
from git_gcs.infra import Config
from git_gcs.local_git import LocalGit

URI = "gcs://bucket/my-repo"


def _push(repo, work_dir, conf, refspec, uri=URI):
    return remote.push_refspec(repo, LocalGit(work_dir), conf, uri, refspec)


def _fetch(repo, clone_dir, conf, ref, sha, uri=URI):
    stdin = io.StringIO(f"fetch {sha} {ref}\n\n")
    stdout = io.StringIO()
    remote.run(repo, LocalGit(clone_dir), conf, uri, stdin, stdout)
    assert stdout.getvalue() == "\n"


def _bundle_uploads(bucket) -> list[str]:
    return [key for key in bucket.uploads if key.endswith(".bundle")]


def test_push_fetch_roundtrip(repo, conf, work_dir, clone_dir):
    sha = commit(work_dir, "a")

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    assert remote.list_cmd(repo) == [f"{sha} refs/heads/main", "@refs/heads/main HEAD"]
    assert [k for k in repo.bucket.keys("") if k.endswith("LOCK.lock")] == []

    _fetch(repo, clone_dir, conf, "refs/heads/main", sha)
    assert run_git(clone_dir, "cat-file", "-t", sha) == "commit"


def test_fetch_fast_path_skips_downloads(repo, conf, work_dir, clone_dir):
    sha = commit(work_dir, "a")
    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    _fetch(repo, clone_dir, conf, "refs/heads/main", sha)
    assert run_git(clone_dir, "cat-file", "-t", sha) == "commit"

    # the second fetch finds the head locally: zero downloads
    repo.bucket.clear_records()
    _fetch(repo, clone_dir, conf, "refs/heads/main", sha)
    assert repo.bucket.downloads == []


def test_fetch_batch_lists_bundles_once(repo, conf, work_dir, clone_dir):
    sha_a = commit(work_dir, "a")
    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    run_git(work_dir, "checkout", "-q", "-b", "other")
    sha_b = commit(work_dir, "b")
    assert _push(repo, work_dir, conf, "refs/heads/other:refs/heads/other") == "ok refs/heads/other"

    repo.bucket.clear_records()
    stdin = io.StringIO(f"fetch {sha_a} refs/heads/main\nfetch {sha_b} refs/heads/other\n\n")
    stdout = io.StringIO()
    remote.run(repo, LocalGit(clone_dir), conf, URI, stdin, stdout)

    assert stdout.getvalue() == "\n"
    assert repo.bucket.list_calls == 1
    assert run_git(clone_dir, "cat-file", "-t", sha_a) == "commit"
    assert run_git(clone_dir, "cat-file", "-t", sha_b) == "commit"


def test_non_fast_forward_rejected(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    run_git(work_dir, "checkout", "-q", "--orphan", "other")
    diverged = commit(work_dir, "b")

    status = _push(repo, work_dir, conf, "refs/heads/other:refs/heads/main")
    assert status.startswith("error refs/heads/main non-fast-forward")

    assert _push(repo, work_dir, conf, "+refs/heads/other:refs/heads/main") == "ok refs/heads/main"
    assert gcs.list_refs(repo) == {"refs/heads/main": diverged}


def test_force_push_to_protected_rejected(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    gcs.protect_ref(repo, "refs/heads/main")

    assert "protected" in _push(repo, work_dir, conf, "+refs/heads/main:refs/heads/main")
    assert "protected" in _push(repo, work_dir, conf, ":refs/heads/main")


def test_push_rejects_nested_ref(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/foo/bar")

    assert "conflicts with existing ref refs/heads/foo/bar" in _push(
        repo, work_dir, conf, "refs/heads/main:refs/heads/foo"
    )


def test_delete_ref_keeps_nested_protected_ref(repo, conf, work_dir):
    sha = commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/foo/bar")
    gcs.protect_ref(repo, "refs/heads/foo/bar")

    assert _push(repo, work_dir, conf, ":refs/heads/foo") == "ok refs/heads/foo"
    assert gcs.list_refs(repo) == {"refs/heads/foo/bar": sha}
    assert gcs.is_protected(repo, "refs/heads/foo/bar")


def test_force_repush_of_stored_sha_replaces_bundle(repo, conf, work_dir):
    sha = commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    # a leftover newer bundle, e.g. from a cleanup that failed
    repo.bucket.blob(f"my-repo/refs/heads/main/{ORPHAN}.bundle").upload_from_string("x")
    age_object(repo, f"my-repo/refs/heads/main/{sha}.bundle", 10)

    assert _push(repo, work_dir, conf, "+refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    assert gcs.list_refs(repo) == {"refs/heads/main": sha}
    assert [b.key for b in gcs.list_ref_bundles(repo, "refs/heads/main")] == [
        repo.key("refs/heads/main", f"{sha}.bundle")
    ]
    assert not repo.bucket.has_key(f"my-repo/refs/heads/main/{ORPHAN}.bundle")


def test_push_blocked_by_fresh_lock(repo, conf, work_dir):
    commit(work_dir, "a")
    gcs.acquire_lock(repo, "refs/heads/main", ttl=60)

    status = _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    assert status.startswith('error refs/heads/main "failed to acquire ref lock')
    assert "\n" not in status


def test_push_reports_auth_error(repo, conf, work_dir):
    commit(work_dir, "a")

    def fail_auth(_prefix):
        raise GoogleAuthError("token expired")

    repo.bucket.on_list = fail_auth

    status = _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    assert status == "error refs/heads/main token expired"


def test_push_bare_sha_refspec(repo, conf, work_dir):
    sha = commit(work_dir, "a")

    assert _push(repo, work_dir, conf, f"{sha}:refs/heads/x") == "ok refs/heads/x"
    assert gcs.list_refs(repo) == {"refs/heads/x": sha}


def test_push_cleans_up_temp_refs(repo, conf, work_dir):
    commit(work_dir, "a")
    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    commit(work_dir, "b")
    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    run_git(work_dir, "checkout", "-q", "--orphan", "other")
    commit(work_dir, "c")
    assert _push(repo, work_dir, conf, "+refs/heads/other:refs/heads/main") == "ok refs/heads/main"

    # the pinned temp ref (refs/gcs-temp/push-<uuid>) never outlives the push, any outcome
    assert run_git(work_dir, "for-each-ref", "refs/gcs-temp") == ""


def test_push_cleans_up_temp_refs_after_bundle_failure(repo, conf, work_dir):
    commit(work_dir, "a")
    blob_sha = run_git(work_dir, "rev-parse", "HEAD:a")
    (work_dir / ".git" / "objects" / blob_sha[:2] / blob_sha[2:]).unlink()

    status = _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    assert status.startswith("error refs/heads/main ") and "bundle create" in status
    assert run_git(work_dir, "for-each-ref", "refs/gcs-temp") == ""


def test_push_fails_if_lock_lost_during_upload(repo, conf, work_dir):
    commit(work_dir, "a")

    def lose_lock(key):
        if key.endswith(".bundle"):
            repo.bucket.on_upload = None
            repo.bucket.blob(repo.key("refs/heads/main", gcs.LOCK_NAME)).delete()
            gcs.acquire_lock(repo, "refs/heads/main", ttl=60)

    repo.bucket.on_upload = lose_lock

    assert "lock expired during upload" in _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is None


def test_push_lock_lost_during_delta_upload_leaves_fork(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    base = commit(work_dir, "b")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")  # chain: full(a) + delta(a-b)
    commit(work_dir, "c")
    fake = "e" * 40  # where the client that took over the lock pushed from the same base

    def lose_lock_and_fork(key):
        if key.endswith(".bundle"):
            repo.bucket.on_upload = None
            repo.bucket.blob(repo.key("refs/heads/main", f"{base}-{fake}.bundle")).upload_from_string("x")
            repo.bucket.blob(repo.key("refs/heads/main", gcs.LOCK_NAME)).delete()
            gcs.acquire_lock(repo, "refs/heads/main", ttl=60)

    repo.bucket.on_upload = lose_lock_and_fork

    assert "lock expired during upload" in _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    # the disowned delta stays (kept bundles): it forked the chain; doctor resolves it later
    bundles = gcs.list_ref_bundles(repo, "refs/heads/main")
    assert f"{base}-{fake}.bundle" in {b.key.rpartition("/")[2] for b in bundles}
    assert len(chain.head_bundles(bundles)) == 2
    assert not chain.has_winner_gap(bundles)


def test_invalid_refspec(repo, conf, work_dir):
    assert _push(repo, work_dir, conf, "refs/heads/main") == "error refs/heads/main invalid refspec"
    assert (
        _push(repo, work_dir, conf, "refs/heads/main:refs/heads/../x")
        == "error refs/heads/../x invalid refspec"
    )


def test_push_no_op_at_head(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    before = repo.bucket.keys()
    repo.bucket.clear_records()

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    assert _push(repo, work_dir, conf, "+refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    # nothing uploaded for a head-equal push, forced or not (git bundle create refuses empty
    # ranges); the lock is taken and released, leaving the stored bundles untouched
    assert _bundle_uploads(repo.bucket) == []
    assert repo.bucket.keys() == before


def test_push_no_op_sets_head_when_unset(repo, conf, work_dir):
    """Every successful push leaves HEAD pointing at dst (spec §3 step 8), no-op or not."""
    commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    repo.bucket.blob("my-repo/HEAD").delete()  # HEAD lost, e.g. wiped by another client's cleanup
    assert gcs.get_head(repo) is None

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    assert gcs.get_head(repo) == "refs/heads/main"  # the no-op still leaves HEAD pointing at main


def test_push_fast_forward_appends_delta(repo, conf, work_dir):
    first = commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    second = commit(work_dir, "b")
    before = set(repo.bucket.keys())

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    bundles = {b.sha: b for b in gcs.list_ref_bundles(repo, "refs/heads/main")}
    assert set(bundles) == {first, second}
    assert (bundles[first].kind, bundles[first].base) == ("full", None)
    assert (bundles[second].kind, bundles[second].base) == ("delta", first)
    # append-only: exactly the delta link was added, nothing deleted
    assert set(repo.bucket.keys()) == before | {repo.key("refs/heads/main", f"{first}-{second}.bundle")}


def test_push_at_chain_threshold_becomes_compaction(repo, work_dir):
    conf = Config(verbose=False, lock_ttl=60, max_chain=3)
    shas = []
    for n in "abc":
        shas.append(commit(work_dir, n))
        _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    first, second, third = shas
    assert {(b.kind, b.sha) for b in gcs.list_ref_bundles(repo, "refs/heads/main")} == {
        ("full", first),
        ("delta", second),
        ("delta", third),
    }
    repo.bucket.clear_records()
    fourth = commit(work_dir, "d")

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    # the push that would reach the threshold IS the compaction (spec §5): one full uploaded,
    # no delta at all, the entire old chain deleted
    assert _bundle_uploads(repo.bucket) == [repo.key("refs/heads/main", f"{fourth}.bundle")]
    assert [(b.kind, b.sha) for b in gcs.list_ref_bundles(repo, "refs/heads/main")] == [("full", fourth)]
    assert gcs.list_refs(repo) == {"refs/heads/main": fourth}


def test_push_one_below_threshold_appends_delta(repo, work_dir):
    conf = Config(verbose=False, lock_ttl=60, max_chain=3)
    first = commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    second = commit(work_dir, "b")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    repo.bucket.clear_records()
    third = commit(work_dir, "c")

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    # one delta below the threshold: a plain delta append, no compaction
    assert _bundle_uploads(repo.bucket) == [repo.key("refs/heads/main", f"{second}-{third}.bundle")]
    assert {(b.kind, b.sha) for b in gcs.list_ref_bundles(repo, "refs/heads/main")} == {
        ("full", first),
        ("delta", second),
        ("delta", third),
    }


def test_push_zero_max_chain_keeps_appending_deltas(repo, work_dir):
    conf = Config(verbose=False, lock_ttl=60, max_chain=0)
    shas = []
    for n in "abcde":
        shas.append(commit(work_dir, n))
        _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")

    # 0 disables auto-compaction: deltas accumulate past any threshold
    assert {(b.kind, b.sha) for b in gcs.list_ref_bundles(repo, "refs/heads/main")} == {
        ("full", shas[0]),
        *[("delta", s) for s in shas[1:]],
    }
    assert gcs.list_refs(repo) == {"refs/heads/main": shas[-1]}


def test_push_stale_compaction_guess_falls_back_to_delta(repo, work_dir):
    conf = Config(verbose=False, lock_ttl=60, max_chain=3)
    shas = []
    for n in "abc":
        shas.append(commit(work_dir, n))
        _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    third = shas[-1]
    compacted = make_bundle(work_dir, "compacted.bundle", "main")  # another client's full of the head
    fourth = commit(work_dir, "d")

    def compact_before_locked_list(prefix):
        # a concurrent client compacts between our pre-lock read and under-lock listing
        if prefix == repo.key("refs/"):
            repo.bucket.on_list = None
            old = gcs.list_ref_bundles(repo, "refs/heads/main")
            key = gcs.upload_bundle(repo, "refs/heads/main", third, compacted)
            gcs.delete_blobs(repo, [b.key for b in old if b.key != key])

    repo.bucket.on_list = compact_before_locked_list

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

    # the stale guess fell back to a plain delta on top of the compacted chain
    assert {(b.kind, b.sha) for b in gcs.list_ref_bundles(repo, "refs/heads/main")} == {
        ("full", third),
        ("delta", fourth),
    }


def test_push_force_resets_chain(repo, conf, work_dir):
    commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    commit(work_dir, "b")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")  # chain: full(a) + delta(a-b)
    run_git(work_dir, "checkout", "-q", "--orphan", "other")
    diverged = commit(work_dir, "c")

    assert _push(repo, work_dir, conf, "+refs/heads/other:refs/heads/main") == "ok refs/heads/main"
    assert gcs.list_refs(repo) == {"refs/heads/main": diverged}
    # upload-then-delete: the old chain's fulls and deltas are wiped, one fresh full remains
    assert [b.key for b in gcs.list_ref_bundles(repo, "refs/heads/main")] == [
        repo.key("refs/heads/main", f"{diverged}.bundle")
    ]


def test_push_self_heals_broken_chain(repo, conf, work_dir):
    first = commit(work_dir, "a")
    _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main")
    # winner is a delta whose base nothing provides, e.g. from a crash mid-delete on a force reset
    repo.bucket.blob(repo.key("refs/heads/main", f"{ORPHAN}-{first}.bundle")).upload_from_string("x")
    repo.bucket.blob(repo.key("refs/heads/main", f"{first}.bundle")).delete()
    second = commit(work_dir, "b")

    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"
    # the gapped chain is never extended by a delta: the push resets it to one fresh full
    assert [b.key for b in gcs.list_ref_bundles(repo, "refs/heads/main")] == [
        repo.key("refs/heads/main", f"{second}.bundle")
    ]
    assert gcs.list_refs(repo) == {"refs/heads/main": second}


def test_fetch_prefers_full_of_head(repo, conf, work_dir, clone_dir):
    shas, _ = upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    full = make_bundle(work_dir, "head.bundle", "main")  # e.g. a compaction leftover full of the head
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[-1]}.bundle")).upload_from_filename(str(full))

    repo.bucket.clear_records()
    _fetch(repo, clone_dir, conf, "refs/heads/main", shas[-1])

    # one download replaces the whole chain walk
    assert repo.bucket.downloads == [repo.key("refs/heads/main", f"{shas[-1]}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", shas[-1]) == "commit"


def test_fetch_skips_present_prefix(repo, conf, work_dir, clone_dir):
    shas, files = make_chain(work_dir, ["a", "b", "c"])
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[0]}.bundle")).upload_from_filename(
        str(files[f"{shas[0]}.bundle"])
    )
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[0]}-{shas[1]}.bundle")).upload_from_filename(
        str(files[f"{shas[0]}-{shas[1]}.bundle"])
    )
    _fetch(repo, clone_dir, conf, "refs/heads/main", shas[1])
    assert run_git(clone_dir, "for-each-ref", "refs/gcs-temp") == ""  # scratch refs never leak

    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[1]}-{shas[2]}.bundle")).upload_from_filename(
        str(files[f"{shas[1]}-{shas[2]}.bundle"])
    )
    repo.bucket.clear_records()
    _fetch(repo, clone_dir, conf, "refs/heads/main", shas[2])

    # only the link the client is missing is downloaded
    assert repo.bucket.downloads == [repo.key("refs/heads/main", f"{shas[1]}-{shas[2]}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", shas[2]) == "commit"


def test_fetch_shares_history_across_refs(repo, conf, work_dir, clone_dir):
    shas, files = upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c"])
    _fetch(repo, clone_dir, conf, "refs/heads/main", shas[-1])

    tip = commit(work_dir, "d")
    link = make_bundle(work_dir, "d.bundle", f"{shas[-1]}..main")
    for filename, path in files.items():
        repo.bucket.blob(repo.key("refs/heads/other", filename)).upload_from_filename(str(path))
    repo.bucket.blob(repo.key("refs/heads/other", f"{shas[-1]}-{tip}.bundle")).upload_from_filename(str(link))

    repo.bucket.clear_records()
    _fetch(repo, clone_dir, conf, "refs/heads/other", tip)

    # main's objects complete other's chain prefix: only its last link is downloaded
    assert repo.bucket.downloads == [repo.key("refs/heads/other", f"{shas[-1]}-{tip}.bundle")]
    assert run_git(clone_dir, "cat-file", "-t", tip) == "commit"


def test_fetch_reports_gap(repo, conf, work_dir, clone_dir):
    shas, files = make_chain(work_dir, ["a", "b", "c"])
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[0]}.bundle")).upload_from_filename(
        str(files[f"{shas[0]}.bundle"])
    )
    # the middle link is missing: nothing provides shas[1], so the chain cannot be applied
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[1]}-{shas[2]}.bundle")).upload_from_filename(
        str(files[f"{shas[1]}-{shas[2]}.bundle"])
    )

    with pytest.raises(workflows.FetchError) as ex:
        _fetch(repo, clone_dir, conf, "refs/heads/main", shas[-1])
    assert str(ex.value) == f"chain for refs/heads/main is broken at {shas[-1]}; run git-gcs doctor {URI}"


def test_fetch_cleans_up_temp_refs_after_failure(repo, conf, work_dir, tmp_path):
    shas, _ = upload_chain(repo, "refs/heads/main", work_dir, ["a", "b", "c", "d"])
    repo.bucket.blob(repo.key("refs/heads/main", f"{shas[1]}-{shas[2]}.bundle")).upload_from_string("garbage")

    broken = tmp_path / "broken-clone"
    run_git(tmp_path, "init", "-q", "-b", "main", broken.name)
    with pytest.raises(workflows.FetchError):
        _fetch(repo, broken, conf, "refs/heads/main", shas[-1])
    # the first two links were applied and left scratch refs; the failure still cleans them up
    assert run_git(broken, "for-each-ref", "refs/gcs-temp") == ""


def test_fetch_fails_on_corrupt_bundle(repo, conf, clone_dir):
    sha = "a" * 40
    repo.bucket.blob(f"my-repo/refs/heads/main/{sha}.bundle").upload_from_string("garbage")

    with pytest.raises(workflows.FetchError):
        _fetch(repo, clone_dir, conf, "refs/heads/main", sha)


def test_option_cmd():
    logger = logging.getLogger("git_gcs")
    prev_level = logger.level
    try:
        assert remote.option_cmd("option verbosity 2") == "ok"
        assert logger.level == logging.DEBUG
        assert remote.option_cmd("option verbosity 1") == "ok"
        assert logger.level == logging.WARNING
        assert remote.option_cmd("option verbosity x") == "unsupported"
        assert remote.option_cmd("option verbosity \u00b2") == "unsupported"
        assert remote.option_cmd("option progress true") == "unsupported"
    finally:
        logger.setLevel(prev_level)


def test_protocol_session(repo, conf, work_dir):
    sha = commit(work_dir, "a")
    stdin = io.StringIO("capabilities\npush refs/heads/main:refs/heads/main\n\nlist\n\n")
    stdout = io.StringIO()

    remote.run(repo, LocalGit(work_dir), conf, URI, stdin, stdout)

    assert stdout.getvalue() == (
        f"push\nfetch\noption\n\nok refs/heads/main\n\n{sha} refs/heads/main\n@refs/heads/main HEAD\n\n"
    )


def test_push_malformed_command_and_uri_sanitization(repo, conf, work_dir):
    # Malformed push line without a space must return an error frame, not crash with IndexError
    stdin = io.StringIO("push\n\n")
    stdout = io.StringIO()
    remote.run(repo, LocalGit(work_dir), conf, URI, stdin, stdout)
    assert stdout.getvalue() == "error invalid refspec\n\n"

    # Even if an untrusted URI containing newlines/quotes reaches push_refspec, output is one safe line
    commit(work_dir, "a")
    gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    status = _push(
        repo,
        work_dir,
        conf,
        "refs/heads/main:refs/heads/main",
        uri='gcs://b/p\nok refs/heads/evil"x',
    )
    assert "\n" not in status
    assert status.count('"') == 2

    # Invalid refspec containing newlines/quotes is also sanitized to one safe line
    bad_status = _push(repo, work_dir, conf, 'refs/heads/main:refs/heads/bad\nok refs/heads/evil"x')
    assert bad_status.startswith("error ")
    assert "\n" not in bad_status
    assert '"' not in bad_status


def test_protocol_framing_with_spaces_in_prefix(conf, work_dir, clone_dir):
    spaced_uri = "gcs://my-bucket/MY CLIENT.git"
    _, prefix = gcs.parse_uri(spaced_uri)
    spaced_repo = gcs.Repo(bucket=FakeBucket(), prefix=prefix)

    sha = commit(work_dir, "a")
    push_out = io.StringIO()
    remote.run(
        spaced_repo,
        LocalGit(work_dir),
        conf,
        spaced_uri,
        io.StringIO("push refs/heads/main:refs/heads/main\n\nlist\n\n"),
        push_out,
    )
    assert push_out.getvalue() == f"ok refs/heads/main\n\n{sha} refs/heads/main\n@refs/heads/main HEAD\n\n"

    _fetch(spaced_repo, clone_dir, conf, "refs/heads/main", sha, uri=spaced_uri)
    assert run_git(clone_dir, "cat-file", "-t", sha) == "commit"


def test_list_cmd_empty_and_dangling_head_fallback(repo, conf, work_dir):
    assert remote.list_cmd(repo) == []

    sha_b = commit(work_dir, "b")
    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/b") == "ok refs/heads/b"
    sha_a = commit(work_dir, "a")
    assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/a") == "ok refs/heads/a"
    gcs.set_head(repo, "refs/heads/deleted")

    assert remote.list_cmd(repo) == [
        f"{sha_a} refs/heads/a",
        f"{sha_b} refs/heads/b",
        "@refs/heads/a HEAD",
    ]


def test_run_option_and_unknown_command(repo, conf, work_dir):
    logger = logging.getLogger("git_gcs")
    prev_level = logger.level
    try:
        stdout = io.StringIO()
        remote.run(
            repo,
            LocalGit(work_dir),
            conf,
            URI,
            io.StringIO("option verbosity 2\noption progress true\n\n"),
            stdout,
        )
        assert stdout.getvalue() == "ok\nunsupported\n"
        assert logger.level == logging.DEBUG
    finally:
        logger.setLevel(prev_level)

    with pytest.raises(ValueError, match="unknown command: bogus foo"):
        remote.run(repo, LocalGit(work_dir), conf, URI, io.StringIO("bogus foo\n\n"), io.StringIO())


def test_main_usage_dispatch_and_error(repo, conf, work_dir, monkeypatch: pytest.MonkeyPatch):
    logger = logging.getLogger("git_gcs")
    prev_level = logger.level
    try:
        for argv in (["git-remote-gcs"], ["git-remote-gcs", "origin"]):
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit, match="Usage: git-remote-gcs <remote-name> <url>"):
                remote.main()

        sha = commit(work_dir, "a")
        assert _push(repo, work_dir, conf, "refs/heads/main:refs/heads/main") == "ok refs/heads/main"

        stdout = io.StringIO()
        monkeypatch.setattr(sys, "argv", ["git-remote-gcs", "origin", URI])
        monkeypatch.setattr(sys, "stdin", io.StringIO("capabilities\nlist\n\n"))
        monkeypatch.setattr(sys, "stdout", stdout)
        monkeypatch.setattr(gcs.Repo, "from_uri", lambda _uri: repo)
        monkeypatch.chdir(work_dir)
        remote.main()
        assert stdout.getvalue() == f"push\nfetch\noption\n\n{sha} refs/heads/main\n@refs/heads/main HEAD\n\n"

        monkeypatch.setattr(sys, "stdin", io.StringIO("bogus cmd\n\n"))
        with pytest.raises(SystemExit, match="^git-remote-gcs: unknown command: bogus cmd$"):
            remote.main()
    finally:
        logger.setLevel(prev_level)
