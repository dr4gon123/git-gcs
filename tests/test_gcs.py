# pyright: basic

from datetime import timedelta

import pytest

from git_gcs import gcs

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
SHA_ORPHAN = "0" * 40  # 40-hex but never planted: no bundle provides it


def _age_object(repo, key, seconds):
    obj = repo.bucket.objects[key]
    obj.time_created -= timedelta(seconds=seconds)
    obj.updated -= timedelta(seconds=seconds)


def _plant(repo, ref, tip, base=None):
    """Plant a bundle key: a full for tip, or a delta link base->tip when base is given."""
    name = f"{tip}.bundle" if base is None else f"{base}-{tip}.bundle"
    key = repo.key(ref, name)
    repo.bucket.blob(key).upload_from_string("")
    return key


def test_parse_uri():
    assert gcs.parse_uri("gcs://bucket") == ("bucket", "")
    assert gcs.parse_uri("gcs://bucket/team/repo/") == ("bucket", "team/repo")
    with pytest.raises(ValueError):
        gcs.parse_uri("gs://bucket/repo")


def test_is_valid_ref():
    assert gcs.is_valid_ref("refs/heads/main")
    assert gcs.is_valid_ref("refs/heads/feature/x-1")
    assert gcs.is_valid_ref("refs/tags/v1.0")
    for ref in [
        "main",
        "refs/heads/../../HEAD",
        "refs/heads/a b",
        "refs/heads/x\nok",
        "refs/heads/main.lock",
        "refs/heads/.hidden",
        "refs/heads/",
        "refs/heads/a@{1}",
    ]:
        assert not gcs.is_valid_ref(ref), ref


def test_parse_bundle_key_shapes(repo):
    ref = "refs/heads/main"
    full_key = _plant(repo, ref, SHA_A)
    delta_key = _plant(repo, ref, SHA_B, base=SHA_A)

    bundles = {b.key: b for b in gcs.list_ref_bundles(repo, ref)}

    assert bundles[full_key].sha == SHA_A
    assert bundles[full_key].kind == "full"
    assert bundles[full_key].base is None
    assert bundles[delta_key].sha == SHA_B
    assert bundles[delta_key].kind == "delta"
    assert bundles[delta_key].base == SHA_A


def test_non_bundle_keys_are_excluded(repo):
    ref = "refs/heads/main"
    for name in [
        gcs.LOCK_NAME,
        gcs.PROTECTED_NAME,
        "HEAD",
        "no-sha.bundle",
        f"{SHA_A[:39]}.bundle",
        f"{SHA_A.upper()}.bundle",
        f"{SHA_A}-{SHA_B[:39]}.bundle",
        f"{SHA_A}-{SHA_B}-{SHA_C}.bundle",
        f"{SHA_A}-{SHA_B}.bundle.bak",
    ]:
        repo.bucket.blob(repo.key(ref, name)).upload_from_string("")

    assert gcs.list_all_bundles(repo) == {}


def test_list_refs_single_full_is_head(repo):
    _plant(repo, "refs/heads/main", SHA_A)

    assert gcs.list_refs(repo) == {"refs/heads/main": SHA_A}


def test_list_refs_head_is_chain_tip_not_newest(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_C, base=SHA_B)  # uploaded first: the oldest object on the ref
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)  # the newest object

    assert gcs.list_refs(repo) == {ref: SHA_C}


def test_list_refs_fork_tie_break_picks_newest(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)  # head SHA_B: an old chain, e.g. after a crash mid-delete
    _plant(repo, ref, SHA_D)  # head SHA_D: a freshly reset full, the newest object

    assert gcs.list_refs(repo) == {ref: SHA_D}


def test_list_refs_fork_tie_break_is_by_updated_not_tip(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_D)  # head SHA_D, but the oldest object
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)  # head SHA_B, landed last

    assert gcs.list_refs(repo) == {ref: SHA_B}


def test_list_refs_full_of_head_is_not_a_fork(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    _plant(repo, ref, SHA_B)  # mid-compaction: a full of the head, its links not yet deleted

    assert gcs.list_refs(repo) == {ref: SHA_B}


def test_list_ref_bundles_ignores_nested_ref(repo):
    repo.bucket.blob(f"my-repo/refs/heads/foo/{SHA_A}.bundle").upload_from_string("")
    repo.bucket.blob(f"my-repo/refs/heads/foo/bar/{SHA_B}.bundle").upload_from_string("")

    gcs.delete_ref(repo, "refs/heads/foo")

    assert gcs.list_refs(repo) == {"refs/heads/foo/bar": SHA_B}


def test_fresh_lock_blocks(repo):
    assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is not None
    assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is None


def test_release_keeps_foreign_lock(repo):
    first = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    _age_object(repo, first.key, 120)
    second = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert second is not None

    gcs.release_lock(repo, first)

    assert gcs.holds_lock(repo, second)
    assert not gcs.holds_lock(repo, first)


def test_ref_lock_releases(repo):
    with gcs.ref_lock(repo, "refs/heads/main", ttl=60):
        assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is None
    assert repo.bucket.objects == {}
