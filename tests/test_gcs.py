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


def test_bundle_chain_walks_from_root_full_to_tip(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_C, base=SHA_B)
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    bundles = gcs.list_ref_bundles(repo, ref)

    chain = gcs.bundle_chain(bundles, SHA_C)

    assert [(b.kind, b.sha) for b in chain] == [("full", SHA_A), ("delta", SHA_B), ("delta", SHA_C)]


def test_bundle_chain_prefers_full_of_tip(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    _plant(repo, ref, SHA_B)
    bundles = gcs.list_ref_bundles(repo, ref)

    chain = gcs.bundle_chain(bundles, SHA_B)

    assert [(b.kind, b.sha) for b in chain] == [("full", SHA_B)]


def test_bundle_chain_stops_at_gap(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_C, base=SHA_ORPHAN)  # base nothing provides
    _plant(repo, ref, SHA_D, base=SHA_C)
    bundles = gcs.list_ref_bundles(repo, ref)

    chain = gcs.bundle_chain(bundles, SHA_D)

    assert [(b.kind, b.sha) for b in chain] == [("delta", SHA_C), ("delta", SHA_D)]


def test_bundle_chain_of_missing_tip_is_empty(repo):
    assert gcs.bundle_chain(gcs.list_ref_bundles(repo, "refs/heads/main"), SHA_A) == []


def test_chain_gaps_empty_for_healthy_chain(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    bundles = gcs.list_ref_bundles(repo, ref)

    assert gcs.chain_gaps(bundles) == []


def test_chain_gaps_flags_deltas_with_unprovided_base(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_C, base=SHA_ORPHAN)
    _plant(repo, ref, SHA_D, base=SHA_C)
    bundles = gcs.list_ref_bundles(repo, ref)

    gaps = gcs.chain_gaps(bundles)

    assert [(b.base, b.sha) for b in gaps] == [(SHA_ORPHAN, SHA_C)]


def test_chain_garbage_empty_for_healthy_chain(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    _plant(repo, ref, SHA_C, base=SHA_B)
    bundles = gcs.list_ref_bundles(repo, ref)

    assert gcs.chain_garbage(bundles) == []


def test_chain_garbage_flags_links_superseded_by_full_of_head(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    _plant(repo, ref, SHA_B)
    bundles = gcs.list_ref_bundles(repo, ref)

    garbage = {b.key for b in gcs.chain_garbage(bundles)}

    assert garbage == {repo.key(ref, f"{SHA_A}.bundle"), repo.key(ref, f"{SHA_A}-{SHA_B}.bundle")}


def test_chain_garbage_flags_delta_on_no_heads_chain(repo):
    # two deltas end at the same tip; the one whose base nothing provides reconstructs no head
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_ORPHAN)
    bundles = gcs.list_ref_bundles(repo, ref)

    garbage = gcs.chain_garbage(bundles)

    assert [b.key for b in garbage] == [repo.key(ref, f"{SHA_ORPHAN}-{SHA_B}.bundle")]


def test_chain_garbage_keeps_fork_loser_chains(repo):
    # a loser chain lies on the loser head's chain: garbage is on NO head's chain, forks are separate
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    _plant(repo, ref, SHA_D)
    bundles = gcs.list_ref_bundles(repo, ref)

    assert gcs.chain_garbage(bundles) == []


def test_list_ref_bundles_ignores_nested_ref(repo):
    repo.bucket.blob(f"my-repo/refs/heads/foo/{SHA_A}.bundle").upload_from_string("")
    repo.bucket.blob(f"my-repo/refs/heads/foo/{SHA_A}-{SHA_C}.bundle").upload_from_string("")
    repo.bucket.blob(f"my-repo/refs/heads/foo/bar/{SHA_B}.bundle").upload_from_string("")

    gcs.delete_ref(repo, "refs/heads/foo")

    assert gcs.list_refs(repo) == {"refs/heads/foo/bar": SHA_B}


def test_delete_ref_removes_full_and_delta_bundles(repo):
    ref = "refs/heads/main"
    _plant(repo, ref, SHA_A)
    _plant(repo, ref, SHA_B, base=SHA_A)
    _plant(repo, ref, SHA_C, base=SHA_B)

    gcs.delete_ref(repo, ref)

    assert gcs.list_all_bundles(repo) == {}


def test_read_bundle_header_parses_prereqs_and_refs(repo):
    # header layout produced by `git bundle create`: "# v2 git bundle", then "-<sha> <comment>"
    # prerequisite lines and "<sha> <refname>" ref lines, an empty line, then the binary PACK
    key = repo.key("refs/heads/main", f"{SHA_A}-{SHA_B}.bundle")
    header = f"# v2 git bundle\n-{SHA_A} some subject\n{SHA_B} refs/heads/other\n\nPACK...".encode()
    repo.bucket.blob(key).upload_from_string(header)

    prereqs, ref_shas = gcs.read_bundle_header(repo, key)

    assert prereqs == [SHA_A]
    assert ref_shas == [SHA_B]  # only the SHA; the ref *name* is never extracted


def test_read_bundle_header_stops_at_blank_line(repo):
    # whatever follows the empty line is the PACK: never read, even if it has no header left
    key = repo.key("refs/heads/main", f"{SHA_A}.bundle")
    body = f"{SHA_A} refs/heads/main\n\n{SHA_B} refs/heads/decoy\nPACK\x00\xffbinary".encode()
    repo.bucket.blob(key).upload_from_string(body)

    prereqs, ref_shas = gcs.read_bundle_header(repo, key)

    assert prereqs == []
    assert ref_shas == [SHA_A]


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
