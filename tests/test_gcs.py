# pyright: basic

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import age_object, plant
from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError

from git_gcs import chain, gcs

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
SHA_ORPHAN = "0" * 40  # 40-hex but never planted: no bundle provides it


def test_parse_uri():
    assert gcs.parse_uri("gcs://bucket") == ("bucket", "")
    assert gcs.parse_uri("gcs://bucket/team/repo/") == ("bucket", "team/repo")
    assert gcs.parse_uri("gcs://my-bucket/MY CLIENT.git") == ("my-bucket", "MY CLIENT.git")
    assert gcs.parse_uri("gcs://bucket/team name/MY CLIENT.git/") == ("bucket", "team name/MY CLIENT.git")
    assert gcs.parse_uri("gcs://bucket/with space") == ("bucket", "with space")
    assert gcs.parse_uri("gcs://abc/repo") == ("abc", "repo")
    assert gcs.parse_uri("gcs://my_bucket-1.example.com/repo") == ("my_bucket-1.example.com", "repo")
    assert gcs.parse_uri(f"gcs://{'a' * 63}/repo") == ("a" * 63, "repo")
    long_domain = f"{'a' * 63}.{'b' * 63}.{'c' * 63}.com"
    assert len(long_domain) <= 222
    assert gcs.parse_uri(f"gcs://{long_domain}/repo") == (long_domain, "repo")
    for bad in [
        "gs://bucket/repo",
        "gcs://bucket/repo\nok refs/heads/main",
        "gcs://bucket/repo\twith\ttab",
        "gcs://bucket/repo\rwith\rcr",
        "gcs://bucket/repo\x7fdel",
        "gcs://bucket/repo\u00a0nbsp",
        'gcs://bucket/repo"injected',
        "gcs://bucket/repo'injected",
        "gcs://my bucket/repo",
        "gcs://bucket /repo",
        "gcs:// bucket/repo",
        " gcs://bucket/repo",
        "gcs://bucket/../escape",
        "gcs://../repo",
        "gcs://bucket/a//b",
        "gcs://ab/repo",  # shorter than 3 chars
        f"gcs://{'a' * 64}/repo",  # standard bucket > 63 chars
        f"gcs://{'a' * 64}.com/repo",  # dot-separated label > 63 chars
        f"gcs://{'a' * 60}.{'b' * 60}.{'c' * 60}.{'d' * 60}/repo",  # > 222 chars
        "gcs://MyBucket/repo",  # uppercase not allowed
        "gcs://-bucket/repo",  # cannot start with dash
        "gcs://bucket-/repo",  # cannot end with dash
        "gcs://.bucket/repo",  # cannot start with dot
        "gcs://bucket./repo",  # cannot end with dot
        "gcs://my..bucket/repo",  # empty dot-separated label
        "gcs://192.168.5.4/repo",  # IPv4 dotted-decimal not allowed
        "gcs://goog-bucket/repo",  # cannot start with 'goog'
        "gcs://my-google-bucket/repo",  # cannot contain 'google'
        "gcs://bucket?foo=bar/repo",  # URL query metacharacter
        "gcs://bucket#frag/repo",  # URL fragment metacharacter
    ]:
        with pytest.raises(ValueError):
            gcs.parse_uri(bad)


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
    full_key = plant(repo, ref, SHA_A)
    delta_key = plant(repo, ref, SHA_B, base=SHA_A)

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
    plant(repo, "refs/heads/main", SHA_A)

    assert gcs.list_refs(repo) == {"refs/heads/main": SHA_A}


def test_list_refs_head_is_chain_tip_not_newest(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_C, base=SHA_B)  # uploaded first: the oldest object on the ref
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)  # the newest object

    assert gcs.list_refs(repo) == {ref: SHA_C}


def test_list_refs_fork_tie_break_picks_newest(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)  # head SHA_B: an old chain, e.g. after a crash mid-delete
    plant(repo, ref, SHA_D)  # head SHA_D: a freshly reset full, the newest object

    assert gcs.list_refs(repo) == {ref: SHA_D}


def test_list_refs_fork_tie_break_is_by_updated_not_tip(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_D)  # head SHA_D, but the oldest object
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)  # head SHA_B, landed last

    assert gcs.list_refs(repo) == {ref: SHA_B}


def test_list_refs_full_of_head_is_not_a_fork(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    plant(repo, ref, SHA_B)  # mid-compaction: a full of the head, its links not yet deleted

    assert gcs.list_refs(repo) == {ref: SHA_B}


def test_bundle_chain_walks_from_root_full_to_tip(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_C, base=SHA_B)
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    bundles = gcs.list_ref_bundles(repo, ref)

    chain_links = chain.bundle_chain(bundles, SHA_C)

    assert [(b.kind, b.sha) for b in chain_links] == [("full", SHA_A), ("delta", SHA_B), ("delta", SHA_C)]


def test_bundle_chain_prefers_full_of_tip(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    plant(repo, ref, SHA_B)
    bundles = gcs.list_ref_bundles(repo, ref)

    chain_links = chain.bundle_chain(bundles, SHA_B)

    assert [(b.kind, b.sha) for b in chain_links] == [("full", SHA_B)]


def test_bundle_chain_stops_at_gap(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_C, base=SHA_ORPHAN)  # base nothing provides
    plant(repo, ref, SHA_D, base=SHA_C)
    bundles = gcs.list_ref_bundles(repo, ref)

    chain_links = chain.bundle_chain(bundles, SHA_D)

    assert [(b.kind, b.sha) for b in chain_links] == [("delta", SHA_C), ("delta", SHA_D)]


def test_bundle_chain_of_missing_tip_is_empty(repo):
    assert chain.bundle_chain(gcs.list_ref_bundles(repo, "refs/heads/main"), SHA_A) == []


def test_chain_gaps_empty_for_healthy_chain(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    bundles = gcs.list_ref_bundles(repo, ref)

    assert chain.chain_gaps(bundles) == []


def test_chain_gaps_flags_deltas_with_unprovided_base(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_C, base=SHA_ORPHAN)
    plant(repo, ref, SHA_D, base=SHA_C)
    bundles = gcs.list_ref_bundles(repo, ref)

    gaps = chain.chain_gaps(bundles)

    assert [(b.base, b.sha) for b in gaps] == [(SHA_ORPHAN, SHA_C)]


def test_chain_garbage_empty_for_healthy_chain(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    plant(repo, ref, SHA_C, base=SHA_B)
    bundles = gcs.list_ref_bundles(repo, ref)

    assert chain.chain_garbage(bundles) == []


def test_chain_garbage_flags_links_superseded_by_full_of_head(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    plant(repo, ref, SHA_B)
    bundles = gcs.list_ref_bundles(repo, ref)

    garbage = {b.key for b in chain.chain_garbage(bundles)}

    assert garbage == {repo.key(ref, f"{SHA_A}.bundle"), repo.key(ref, f"{SHA_A}-{SHA_B}.bundle")}


def test_chain_garbage_flags_delta_on_no_heads_chain(repo):
    # two deltas end at the same tip; the one whose base nothing provides reconstructs no head
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    plant(repo, ref, SHA_B, base=SHA_ORPHAN)
    bundles = gcs.list_ref_bundles(repo, ref)

    garbage = chain.chain_garbage(bundles)

    assert [b.key for b in garbage] == [repo.key(ref, f"{SHA_ORPHAN}-{SHA_B}.bundle")]


def test_chain_garbage_keeps_fork_loser_chains(repo):
    # a loser chain lies on the loser head's chain: garbage is on NO head's chain, forks are separate
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    plant(repo, ref, SHA_D)
    bundles = gcs.list_ref_bundles(repo, ref)

    assert chain.chain_garbage(bundles) == []


def test_list_ref_bundles_ignores_nested_ref(repo):
    repo.bucket.blob(f"my-repo/refs/heads/foo/{SHA_A}.bundle").upload_from_string("")
    repo.bucket.blob(f"my-repo/refs/heads/foo/{SHA_A}-{SHA_C}.bundle").upload_from_string("")
    repo.bucket.blob(f"my-repo/refs/heads/foo/bar/{SHA_B}.bundle").upload_from_string("")

    gcs.delete_ref_guarded(repo, "refs/heads/foo", lock_ttl=60)

    assert gcs.list_refs(repo) == {"refs/heads/foo/bar": SHA_B}


def test_delete_ref_removes_full_and_delta_bundles(repo):
    ref = "refs/heads/main"
    plant(repo, ref, SHA_A)
    plant(repo, ref, SHA_B, base=SHA_A)
    plant(repo, ref, SHA_C, base=SHA_B)

    gcs.delete_ref_guarded(repo, ref, lock_ttl=60)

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
    assert first is not None
    age_object(repo, first.key, 120)
    second = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert second is not None

    gcs.release_lock(repo, first)

    assert gcs.holds_lock(repo, second)
    assert not gcs.holds_lock(repo, first)


def test_ref_lock_releases(repo):
    with gcs.ref_lock(repo, "refs/heads/main", ttl=60):
        assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is None
    assert repo.bucket.keys() == []


def test_read_bundle_header_uses_range_read_and_falls_back_on_large_header(repo):
    # Normal header: range read stops at HEADER_CHUNK_BYTES even when PACK is huge
    small_key = repo.key("refs/heads/main", f"{SHA_A}.bundle")
    large_pack = f"# v2 git bundle\n{SHA_A} refs/heads/main\n\nPACK".encode() + b"x" * 20_000
    repo.bucket.blob(small_key).upload_from_string(large_pack)
    repo.bucket.clear_records()
    assert gcs.read_bundle_header(repo, small_key) == ([], [SHA_A])
    assert repo.bucket.range_reads == [(small_key, 0, gcs.HEADER_CHUNK_BYTES - 1)]
    assert repo.bucket.downloads == []

    # Header > 8 KB (many refs before blank line): falls back to MAX_HEADER_BYTES range read
    big_header_key = repo.key("refs/heads/other", f"{SHA_B}.bundle")
    padding_lines = "".join(f"{SHA_A} refs/tags/t{i:04d}\n" for i in range(200))
    big_body = f"# v2 git bundle\n{padding_lines}{SHA_B} refs/heads/other\n\nPACK".encode()
    assert len(big_body) > gcs.HEADER_CHUNK_BYTES
    repo.bucket.blob(big_header_key).upload_from_string(big_body)
    repo.bucket.clear_records()
    prereqs, ref_shas = gcs.read_bundle_header(repo, big_header_key)
    assert prereqs == []
    assert SHA_B in ref_shas
    assert repo.bucket.range_reads == [
        (big_header_key, 0, gcs.HEADER_CHUNK_BYTES - 1),
        (big_header_key, 0, gcs.MAX_HEADER_BYTES - 1),
    ]
    assert repo.bucket.downloads == []

    # Unterminated header exceeding MAX_HEADER_BYTES is rejected instead of downloading whole object
    huge_key = repo.key("refs/heads/huge", f"{SHA_C}.bundle")
    repo.bucket.blob(huge_key).upload_from_string(b"x" * (gcs.MAX_HEADER_BYTES + 1024))
    repo.bucket.clear_records()
    with pytest.raises(ValueError, match="exceeds"):
        gcs.read_bundle_header(repo, huge_key)
    assert repo.bucket.range_reads == [
        (huge_key, 0, gcs.HEADER_CHUNK_BYTES - 1),
        (huge_key, 0, gcs.MAX_HEADER_BYTES - 1),
    ]
    assert repo.bucket.downloads == []
    bad = gcs.deep_check_bundles(repo, gcs.list_ref_bundles(repo, "refs/heads/huge"))
    assert huge_key in bad
    assert "unreadable" in bad[huge_key]


def test_read_bundle_header_empty_blob_raises_value_error(repo):
    empty_key = repo.key("refs/heads/main", f"{SHA_A}.bundle")
    repo.bucket.blob(empty_key).upload_from_string(b"")
    with pytest.raises(ValueError, match="bundle is empty"):
        gcs.read_bundle_header(repo, empty_key)


def test_metadata_reads_are_bounded(repo):
    # Oversized HEAD only reads up to MAX_METADATA_BYTES
    head_key = repo.key("HEAD")
    repo.bucket.blob(head_key).upload_from_string("a" * (gcs.MAX_METADATA_BYTES * 3))
    repo.bucket.clear_records()
    head = gcs.get_head(repo)
    assert head is not None
    assert len(head) == gcs.MAX_METADATA_BYTES
    assert repo.bucket.range_reads == [(head_key, 0, gcs.MAX_METADATA_BYTES - 1)]
    assert repo.bucket.downloads == []

    # Oversized LOCK.lock falls back to host="unknown" without reading the whole object
    lock_key = repo.key("refs/heads/main", gcs.LOCK_NAME)
    repo.bucket.blob(lock_key).upload_from_string('{"host":"' + "h" * (gcs.MAX_METADATA_BYTES * 2) + '"}')
    repo.bucket.clear_records()
    locks = gcs.snapshot_repo(repo).locks
    assert len(locks) == 1
    assert locks[0].host == "unknown"
    assert repo.bucket.range_reads == [(lock_key, 0, gcs.MAX_METADATA_BYTES - 1)]
    assert repo.bucket.downloads == []


def test_snapshot_repo_collects_bundles_protected_and_locks_in_one_pass(repo):
    plant(repo, "refs/heads/main", SHA_A)
    gcs.protect_ref(repo, "refs/heads/main")
    gcs.acquire_lock(repo, "refs/heads/main", ttl=60)

    snap = gcs.snapshot_repo(repo)

    assert list(snap.bundles) == ["refs/heads/main"]
    assert snap.protected == {"refs/heads/main"}
    assert len(snap.locks) == 1


def test_release_lock_swallows_transient_api_error(repo, caplog):
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert lock is not None

    def fail_delete(key):
        raise gcs_exceptions.ServiceUnavailable("transient 503")

    repo.bucket.on_delete = fail_delete

    gcs.release_lock(repo, lock)  # must not raise
    assert "failed to release lock" in caplog.text


def test_delete_lock_propagates_storage_error(repo):
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert lock is not None
    info = gcs.snapshot_repo(repo).locks[0]

    def fail_delete(key):
        raise gcs_exceptions.ServiceUnavailable("transient 503")

    repo.bucket.on_delete = fail_delete

    with pytest.raises(gcs.StorageError, match="transient 503"):
        gcs.delete_lock(repo, info)


def test_ensure_head_is_create_only(repo):
    gcs.ensure_head(repo, "refs/heads/main")
    assert repo.bucket.read_bytes(repo.key("HEAD")) == b"refs/heads/main"

    gcs.ensure_head(repo, "refs/heads/other")
    assert repo.bucket.read_bytes(repo.key("HEAD")) == b"refs/heads/main"


def test_clear_head_locked_refuses_when_lock_lost(repo):
    ref = "refs/heads/main"
    gcs.set_head(repo, ref)
    first = gcs.acquire_lock(repo, ref, ttl=60)
    assert first is not None
    age_object(repo, first.key, 120)
    second = gcs.acquire_lock(repo, ref, ttl=60)
    assert second is not None

    with pytest.raises(gcs.RefLockError):
        gcs.clear_head_locked(repo, first, ref)
    assert repo.bucket.has_key(repo.key("HEAD"))

    gcs.clear_head_locked(repo, second, ref)
    assert not repo.bucket.has_key(repo.key("HEAD"))


def test_replace_bundles_locked_keeps_old_on_lock_loss(repo, tmp_path):
    ref = "refs/heads/main"
    old_key = plant(repo, ref, SHA_A)
    lock = gcs.acquire_lock(repo, ref, ttl=60)
    assert lock is not None
    bundle_path = tmp_path / f"{SHA_B}.bundle"
    bundle_path.write_bytes(b"bundle-data")

    def steal_lock(key):
        if key.endswith(f"{SHA_B}.bundle"):
            age_object(repo, lock.key, 120)
            assert gcs.acquire_lock(repo, ref, ttl=60) is not None

    repo.bucket.on_upload = steal_lock

    with pytest.raises(gcs.RefLockError):
        gcs.replace_bundles_locked(repo, lock, ref, SHA_B, bundle_path, [old_key])
    assert repo.bucket.has_key(old_key)
    assert repo.bucket.has_key(repo.key(ref, f"{SHA_B}.bundle"))


def test_download_blobs_translates_errors(repo, tmp_path):
    target = tmp_path / "out.bundle"
    missing_key = repo.key("refs/heads/main", f"{SHA_A}.bundle")
    with pytest.raises(gcs.BlobNotFoundError) as exc_info:
        gcs.download_blobs(repo, [(missing_key, target)])
    assert exc_info.value.key == missing_key

    existing_key = plant(repo, "refs/heads/main", SHA_B)

    def fail_auth(key):
        raise GoogleAuthError("bad creds")

    repo.bucket.on_download = fail_auth
    with pytest.raises(gcs.AuthError, match="bad creds"):
        gcs.download_blobs(repo, [(existing_key, target)])

    def fail_api(key):
        raise gcs_exceptions.ServiceUnavailable("down")

    repo.bucket.on_download = fail_api
    with pytest.raises(gcs.StorageError, match="down"):
        gcs.download_blobs(repo, [(existing_key, target)])


def test_deep_check_bundles_uses_cache_and_checks_uncached(repo):
    ref = "refs/heads/main"
    good_key = repo.key(ref, f"{SHA_A}.bundle")
    bad_key = repo.key(ref, f"{SHA_B}.bundle")
    repo.bucket.blob(good_key).upload_from_string(f"# v2 git bundle\n{SHA_A} {ref}\n\nPACK".encode())
    repo.bucket.blob(bad_key).upload_from_string(b"")
    bundles = gcs.list_ref_bundles(repo, ref)

    cache: dict[tuple[str, datetime], str | None] = {}
    repo.bucket.clear_records()
    bad = gcs.deep_check_bundles(repo, bundles, cached=cache)
    assert bad_key in bad
    assert good_key not in bad
    assert len(cache) == 2
    assert len(repo.bucket.range_reads) == 2

    repo.bucket.clear_records()
    bad_cached = gcs.deep_check_bundles(repo, bundles, cached=cache)
    assert bad_cached == bad
    assert repo.bucket.range_reads == []


def test_delete_ref_guarded_enforces_protection_and_existence(repo):
    with pytest.raises(gcs.RefNotFoundError):
        gcs.delete_ref_guarded(repo, "refs/heads/missing", lock_ttl=60, require_exists=True)

    plant(repo, "refs/heads/main", SHA_A)
    gcs.protect_ref(repo, "refs/heads/main")
    with pytest.raises(gcs.ProtectedRefError):
        gcs.delete_ref_guarded(repo, "refs/heads/main", lock_ttl=60)


def test_server_clock_uses_http_date_header_and_monotonic_delta():
    clock = gcs._ServerClock()
    # Observe a server timestamp far in the past relative to local wall clock
    clock.observe_response(SimpleNamespace(headers={"Date": "Mon, 01 Jan 2024 00:00:00 GMT"}))
    t1 = clock.now()
    assert t1.year == 2024 and t1.month == 1 and t1.day == 1
    assert t1.tzinfo == UTC

    # Malformed or missing Date headers do not overwrite a valid anchor
    clock.observe_response(SimpleNamespace(headers={"Date": "not-a-date"}))
    clock.observe_response(SimpleNamespace(headers={}))
    t2 = clock.now()
    assert t2 >= t1
    assert (t2 - datetime(2024, 1, 1, tzinfo=UTC)).total_seconds() < 5


def test_acquire_lock_uses_repo_server_clock_against_local_skew(repo):
    # Simulate GCS server time 10 minutes behind local wall clock
    server_time = datetime.now(UTC) - timedelta(minutes=10)
    skewed_repo = gcs.Repo(bucket=repo.bucket, prefix=repo.prefix, now=lambda: server_time)

    lock = gcs.acquire_lock(skewed_repo, "refs/heads/main", ttl=60)
    assert lock is not None
    # Backdate lock to server time (10 min behind local clock, ~0s old on server clock)
    repo.bucket.age_object(lock.key, 600)

    # Must NOT be considered stale even though local wall clock is 600s ahead
    assert gcs.acquire_lock(skewed_repo, "refs/heads/main", ttl=60) is None
    locks = gcs.snapshot_repo(skewed_repo).locks
    assert len(locks) == 1 and locks[0].age == pytest.approx(0.0, abs=1.0)
