import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from google.api_core import exceptions as gcs_exceptions
from google.auth.exceptions import GoogleAuthError
from helpers import SHA_A, SHA_B, SHA_C, SHA_D, FakeBlob, FakeBucket, age_object, plant

from git_gcs import gcs


def _fake_bucket(repo: gcs.Repo) -> FakeBucket:
    assert isinstance(repo.bucket, FakeBucket)
    return repo.bucket


class _SingleBlobBucket(FakeBucket):
    def __init__(self, factory: Callable[[FakeBucket, str], FakeBlob]) -> None:
        super().__init__()
        self._factory = factory

    def blob(self, blob_name: str) -> FakeBlob:
        return self._factory(self, blob_name)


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


def test_list_ref_bundles_ignores_nested_ref(repo: gcs.Repo):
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


def test_fresh_lock_blocks(repo: gcs.Repo):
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


def test_ref_lock_releases(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    with gcs.ref_lock(repo, "refs/heads/main", ttl=60):
        assert gcs.acquire_lock(repo, "refs/heads/main", ttl=60) is None
    assert bucket.keys() == []


def test_read_bundle_header_uses_range_read_and_falls_back_on_large_header(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    # Normal header: range read stops at HEADER_CHUNK_BYTES even when PACK is huge
    small_key = repo.key("refs/heads/main", f"{SHA_A}.bundle")
    large_pack = f"# v2 git bundle\n{SHA_A} refs/heads/main\n\nPACK".encode() + b"x" * 20_000
    bucket.blob(small_key).upload_from_string(large_pack)
    bucket.clear_records()
    assert gcs.read_bundle_header(repo, small_key) == ([], [SHA_A])
    assert bucket.range_reads == [(small_key, 0, gcs.HEADER_CHUNK_BYTES - 1)]
    assert bucket.downloads == []

    # Header > 8 KB (many refs before blank line): falls back to MAX_HEADER_BYTES range read
    big_header_key = repo.key("refs/heads/other", f"{SHA_B}.bundle")
    padding_lines = "".join(f"{SHA_A} refs/tags/t{i:04d}\n" for i in range(200))
    big_body = f"# v2 git bundle\n{padding_lines}{SHA_B} refs/heads/other\n\nPACK".encode()
    assert len(big_body) > gcs.HEADER_CHUNK_BYTES
    bucket.blob(big_header_key).upload_from_string(big_body)
    bucket.clear_records()
    prereqs, ref_shas = gcs.read_bundle_header(repo, big_header_key)
    assert prereqs == []
    assert SHA_B in ref_shas
    assert bucket.range_reads == [
        (big_header_key, 0, gcs.HEADER_CHUNK_BYTES - 1),
        (big_header_key, 0, gcs.MAX_HEADER_BYTES - 1),
    ]
    assert bucket.downloads == []

    # Unterminated header exceeding MAX_HEADER_BYTES is rejected instead of downloading whole object
    huge_key = repo.key("refs/heads/huge", f"{SHA_C}.bundle")
    bucket.blob(huge_key).upload_from_string(b"x" * (gcs.MAX_HEADER_BYTES + 1024))
    bucket.clear_records()
    with pytest.raises(ValueError, match="exceeds"):
        gcs.read_bundle_header(repo, huge_key)
    assert bucket.range_reads == [
        (huge_key, 0, gcs.HEADER_CHUNK_BYTES - 1),
        (huge_key, 0, gcs.MAX_HEADER_BYTES - 1),
    ]
    assert bucket.downloads == []
    bad = gcs.deep_check_bundles(repo, gcs.list_ref_bundles(repo, "refs/heads/huge"))
    assert huge_key in bad
    assert "unreadable" in bad[huge_key]


def test_read_bundle_header_empty_blob_raises_value_error(repo: gcs.Repo):
    empty_key = repo.key("refs/heads/main", f"{SHA_A}.bundle")
    repo.bucket.blob(empty_key).upload_from_string(b"")
    with pytest.raises(ValueError, match="bundle is empty"):
        gcs.read_bundle_header(repo, empty_key)


def test_metadata_reads_are_bounded(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    # Oversized HEAD only reads up to MAX_METADATA_BYTES
    head_key = repo.key("HEAD")
    bucket.blob(head_key).upload_from_string("a" * (gcs.MAX_METADATA_BYTES * 3))
    bucket.clear_records()
    head = gcs.get_head(repo)
    assert head is not None
    assert len(head) == gcs.MAX_METADATA_BYTES
    assert bucket.range_reads == [(head_key, 0, gcs.MAX_METADATA_BYTES - 1)]
    assert bucket.downloads == []

    # Oversized LOCK.lock falls back to host="unknown" without reading the whole object
    lock_key = repo.key("refs/heads/main", gcs.LOCK_NAME)
    bucket.blob(lock_key).upload_from_string('{"host":"' + "h" * (gcs.MAX_METADATA_BYTES * 2) + '"}')
    bucket.clear_records()
    locks = gcs.snapshot_repo(repo).locks
    assert len(locks) == 1
    assert locks[0].host == "unknown"
    assert bucket.range_reads == [(lock_key, 0, gcs.MAX_METADATA_BYTES - 1)]
    assert bucket.downloads == []


def test_snapshot_repo_collects_bundles_protected_and_locks_in_one_pass(repo: gcs.Repo):
    plant(repo, "refs/heads/main", SHA_A)
    gcs.protect_ref(repo, "refs/heads/main")
    gcs.acquire_lock(repo, "refs/heads/main", ttl=60)

    snap = gcs.snapshot_repo(repo)

    assert list(snap.bundles) == ["refs/heads/main"]
    assert snap.protected == {"refs/heads/main"}
    assert len(snap.locks) == 1


def test_release_lock_swallows_transient_api_error(repo: gcs.Repo, caplog: pytest.LogCaptureFixture):
    bucket = _fake_bucket(repo)
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert lock is not None

    def fail_delete(key: str) -> None:
        raise gcs_exceptions.ServiceUnavailable("transient 503")

    bucket.on_delete = fail_delete

    gcs.release_lock(repo, lock)  # must not raise
    assert "failed to release lock" in caplog.text


def test_release_lock_swallows_auth_error(repo: gcs.Repo, caplog: pytest.LogCaptureFixture):
    bucket = _fake_bucket(repo)
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert lock is not None

    def fail_auth(key: str) -> None:
        raise GoogleAuthError("token expired")

    bucket.on_delete = fail_auth

    gcs.release_lock(repo, lock)  # must not raise
    assert "failed to release lock" in caplog.text


def test_delete_lock_propagates_storage_error(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    lock = gcs.acquire_lock(repo, "refs/heads/main", ttl=60)
    assert lock is not None
    info = gcs.snapshot_repo(repo).locks[0]

    def fail_delete(key: str) -> None:
        raise gcs_exceptions.ServiceUnavailable("transient 503")

    bucket.on_delete = fail_delete

    with pytest.raises(gcs.StorageError, match="transient 503"):
        gcs.delete_lock(repo, info)


def test_delete_lock_returns_false_on_not_found_and_precondition_failed(repo: gcs.Repo):
    ref = "refs/heads/main"
    lock = gcs.acquire_lock(repo, ref, ttl=60)
    assert lock is not None
    info = gcs.snapshot_repo(repo).locks[0]

    # PreconditionFailed: lock was replaced by a newer generation
    age_object(repo, lock.key, 120)
    replacement = gcs.acquire_lock(repo, ref, ttl=60)
    assert replacement is not None
    assert gcs.delete_lock(repo, info) is False
    assert gcs.holds_lock(repo, replacement)

    # NotFound: lock was already removed
    replacement_info = gcs.snapshot_repo(repo).locks[0]
    gcs.release_lock(repo, replacement)
    assert gcs.delete_lock(repo, replacement_info) is False


def test_ensure_head_is_create_only(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    gcs.ensure_head(repo, "refs/heads/main")
    assert bucket.read_bytes(repo.key("HEAD")) == b"refs/heads/main"

    gcs.ensure_head(repo, "refs/heads/other")
    assert bucket.read_bytes(repo.key("HEAD")) == b"refs/heads/main"


def test_ensure_head_concurrent_create_only_race():
    create_lock = threading.Lock()

    class _AtomicBlob(FakeBlob):
        def upload_from_string(
            self,
            data: bytes | str,
            *,
            content_type: str = "text/plain",
            if_generation_match: int | None = None,
        ) -> None:
            with create_lock:
                super().upload_from_string(
                    data, content_type=content_type, if_generation_match=if_generation_match
                )

    bucket = _SingleBlobBucket(_AtomicBlob)
    repo = gcs.Repo(bucket=bucket, prefix="my-repo")
    barrier = threading.Barrier(2)

    def race(ref: str) -> None:
        barrier.wait()
        gcs.ensure_head(repo, ref)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(race, "refs/heads/main")
        f2 = pool.submit(race, "refs/heads/other")
        f1.result()
        f2.result()

    head = gcs.get_head(repo)
    assert head in {"refs/heads/main", "refs/heads/other"}
    assert len(bucket.uploads) == 1


def test_get_head_missing_and_empty_blob_416(repo: gcs.Repo):
    assert gcs.get_head(repo) is None

    repo.bucket.blob(repo.key("HEAD")).upload_from_string(b"")
    assert gcs.get_head(repo) == ""


def test_clear_head_locked_refuses_when_lock_lost(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    gcs.set_head(repo, ref)
    first = gcs.acquire_lock(repo, ref, ttl=60)
    assert first is not None
    age_object(repo, first.key, 120)
    second = gcs.acquire_lock(repo, ref, ttl=60)
    assert second is not None

    with pytest.raises(gcs.RefLockError):
        gcs.clear_head_locked(repo, first, ref)
    assert bucket.has_key(repo.key("HEAD"))

    gcs.clear_head_locked(repo, second, ref)
    assert not bucket.has_key(repo.key("HEAD"))


def test_clear_head_locked_handles_head_generation_change_and_edge_cases(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    head_key = repo.key("HEAD")
    lock = gcs.acquire_lock(repo, ref, ttl=60)
    assert lock is not None

    # HEAD missing -> no-op
    gcs.clear_head_locked(repo, lock, ref)
    assert gcs.get_head(repo) is None

    # HEAD empty (HTTP 416) -> no-op
    bucket.blob(head_key).upload_from_string(b"")
    gcs.clear_head_locked(repo, lock, ref)
    assert bucket.has_key(head_key)

    # HEAD points to a different ref -> left untouched
    gcs.set_head(repo, "refs/heads/other")
    gcs.clear_head_locked(repo, lock, ref)
    assert gcs.get_head(repo) == "refs/heads/other"

    # HEAD generation changes before delete -> PreconditionFailed swallowed, new HEAD intact
    gcs.set_head(repo, ref)

    def overwrite_head(key: str) -> None:
        if key == head_key:
            bucket.on_delete = None
            gcs.set_head(repo, "refs/heads/other")

    bucket.on_delete = overwrite_head
    gcs.clear_head_locked(repo, lock, ref)
    assert gcs.get_head(repo) == "refs/heads/other"

    # HEAD vanishes before delete -> NotFound swallowed
    gcs.set_head(repo, ref)

    def remove_head(key: str) -> None:
        if key == head_key:
            bucket.on_delete = None
            bucket.blob(head_key).delete()

    bucket.on_delete = remove_head
    gcs.clear_head_locked(repo, lock, ref)
    assert not bucket.has_key(head_key)


def test_replace_bundles_locked_keeps_old_on_lock_loss(repo: gcs.Repo, tmp_path):
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    old_key = plant(repo, ref, SHA_A)
    lock = gcs.acquire_lock(repo, ref, ttl=60)
    assert lock is not None
    bundle_path = tmp_path / f"{SHA_B}.bundle"
    bundle_path.write_bytes(b"bundle-data")

    def steal_lock(key: str) -> None:
        if key.endswith(f"{SHA_B}.bundle"):
            age_object(repo, lock.key, 120)
            assert gcs.acquire_lock(repo, ref, ttl=60) is not None

    bucket.on_upload = steal_lock

    with pytest.raises(gcs.RefLockError):
        gcs.replace_bundles_locked(repo, lock, ref, SHA_B, bundle_path, [old_key])
    assert bucket.has_key(old_key)
    assert bucket.has_key(repo.key(ref, f"{SHA_B}.bundle"))


def test_download_blobs_translates_errors(repo: gcs.Repo, tmp_path):
    bucket = _fake_bucket(repo)
    target = tmp_path / "out.bundle"
    missing_key = repo.key("refs/heads/main", f"{SHA_A}.bundle")
    with pytest.raises(gcs.BlobNotFoundError) as exc_info:
        gcs.download_blobs(repo, [(missing_key, target)])
    assert exc_info.value.key == missing_key

    existing_key = plant(repo, "refs/heads/main", SHA_B)

    def fail_auth(key: str) -> None:
        raise GoogleAuthError("bad creds")

    bucket.on_download = fail_auth
    with pytest.raises(gcs.AuthError, match="bad creds"):
        gcs.download_blobs(repo, [(existing_key, target)])

    def fail_api(key: str) -> None:
        raise gcs_exceptions.ServiceUnavailable("down")

    bucket.on_download = fail_api
    with pytest.raises(gcs.StorageError, match="down"):
        gcs.download_blobs(repo, [(existing_key, target)])


def test_download_and_delete_blobs_multi_item_and_partial_failure(repo: gcs.Repo, tmp_path):
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    keys = [repo.key(ref, f"{sha}.bundle") for sha in (SHA_A, SHA_B, SHA_C)]
    for i, key in enumerate(keys):
        bucket.blob(key).upload_from_string(f"payload-{i}".encode())

    # Multi-item download succeeds concurrently via _run_bounded
    items = [(key, tmp_path / f"b{i}.bundle") for i, key in enumerate(keys)]
    gcs.download_blobs(repo, items)
    assert [path.read_bytes() for _, path in items] == [b"payload-0", b"payload-1", b"payload-2"]

    # Partial download failure propagates BlobNotFoundError
    missing_key = repo.key(ref, f"{SHA_D}.bundle")
    with pytest.raises(gcs.BlobNotFoundError) as exc_info:
        gcs.download_blobs(repo, [items[0], (missing_key, tmp_path / "missing.bundle"), items[2]])
    assert exc_info.value.key == missing_key

    # Partial delete failure propagates StorageError
    def fail_middle(key: str) -> None:
        if key == keys[1]:
            raise gcs_exceptions.ServiceUnavailable("delete failed")

    bucket.on_delete = fail_middle
    with pytest.raises(gcs.StorageError, match="delete failed"):
        gcs.delete_blobs(repo, keys)

    # Multi-item delete succeeds cleanly (including already-absent keys)
    bucket.on_delete = None
    gcs.delete_blobs(repo, [*keys, missing_key])
    assert gcs.list_all_bundles(repo) == {}


def test_deep_check_bundles_uses_cache_and_checks_uncached(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    good_key = repo.key(ref, f"{SHA_A}.bundle")
    bad_key = repo.key(ref, f"{SHA_B}.bundle")
    bucket.blob(good_key).upload_from_string(f"# v2 git bundle\n{SHA_A} {ref}\n\nPACK".encode())
    bucket.blob(bad_key).upload_from_string(b"")
    bundles = gcs.list_ref_bundles(repo, ref)

    cache: dict[tuple[str, datetime], str | None] = {}
    bucket.clear_records()
    bad = gcs.deep_check_bundles(repo, bundles, cached=cache)
    assert bad_key in bad
    assert good_key not in bad
    assert len(cache) == 2
    assert len(bucket.range_reads) == 2

    bucket.clear_records()
    bad_cached = gcs.deep_check_bundles(repo, bundles, cached=cache)
    assert bad_cached == bad
    assert bucket.range_reads == []


def test_deep_check_bundles_storage_error_and_auth_error(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    key = repo.key(ref, f"{SHA_A}.bundle")
    bucket.blob(key).upload_from_string(f"# v2 git bundle\n{SHA_A} {ref}\n\nPACK".encode())
    bundles = gcs.list_ref_bundles(repo, ref)

    def fail_storage(blob_key: str) -> None:
        raise gcs_exceptions.ServiceUnavailable("backend timeout")

    bucket.on_download = fail_storage
    bad = gcs.deep_check_bundles(repo, bundles)
    assert key in bad
    assert bad[key] == "unreadable (503 backend timeout)"

    def fail_auth(blob_key: str) -> None:
        raise GoogleAuthError("invalid credentials")

    bucket.on_download = fail_auth
    with pytest.raises(gcs.AuthError, match="invalid credentials"):
        gcs.deep_check_bundles(repo, bundles)


def test_delete_ref_guarded_enforces_protection_and_existence(repo: gcs.Repo):
    with pytest.raises(gcs.RefNotFoundError):
        gcs.delete_ref_guarded(repo, "refs/heads/missing", lock_ttl=60, require_exists=True)

    plant(repo, "refs/heads/main", SHA_A)
    gcs.protect_ref(repo, "refs/heads/main")
    with pytest.raises(gcs.ProtectedRefError):
        gcs.delete_ref_guarded(repo, "refs/heads/main", lock_ttl=60)


def test_delete_ref_guarded_raises_on_lock_loss_before_delete(repo: gcs.Repo):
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
        gcs.delete_ref_guarded(repo, ref, lock_ttl=60)

    assert bucket.has_key(bundle_key)
    assert len(thief_lock) == 1
    assert gcs.holds_lock(repo, thief_lock[0])


def test_snapshot_repo_lock_info_malformed_and_edge_cases(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    cases = {
        "refs/heads/empty": b"",
        "refs/heads/corrupt": b"{not-json",
        "refs/heads/list": b'["not-a-dict"]',
        "refs/heads/badutf8": b"\xff\xfe",
    }
    for ref, payload in cases.items():
        bucket.blob(repo.key(ref, gcs.LOCK_NAME)).upload_from_string(payload)

    locks = {info.key: info for info in gcs.snapshot_repo(repo).locks}
    assert set(locks) == {repo.key(ref, gcs.LOCK_NAME) for ref in cases}
    for info in locks.values():
        assert info.host == "unknown"

    # Non-zero-size lock returning HTTP 416 falls back to host="unknown"
    r416_key = repo.key("refs/heads/r416", gcs.LOCK_NAME)
    bucket.blob(r416_key).upload_from_string(b'{"host": "worker-1"}')
    vanished_key = repo.key("refs/heads/vanished", gcs.LOCK_NAME)
    bucket.blob(vanished_key).upload_from_string(b'{"host": "worker-2"}')

    def hook_download(key: str) -> None:
        if key == r416_key:
            raise gcs_exceptions.RequestRangeNotSatisfiable(key)
        if key == vanished_key:
            raise gcs_exceptions.NotFound(key)

    bucket.on_download = hook_download
    snap = gcs.snapshot_repo(repo)
    by_key = {info.key: info for info in snap.locks}
    assert r416_key in by_key
    assert by_key[r416_key].host == "unknown"
    assert vanished_key not in by_key


def test_acquire_lock_stale_takeover_races(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    ref = "refs/heads/main"
    lock_key = repo.key(ref, gcs.LOCK_NAME)

    # Race 1: stale delete fails with PreconditionFailed (another client replaced lock)
    first = gcs.acquire_lock(repo, ref, ttl=60)
    assert first is not None
    age_object(repo, lock_key, 120)

    def replace_before_delete(key: str) -> None:
        if key == lock_key:
            bucket.on_delete = None
            bucket.blob(lock_key).upload_from_string('{"host": "other"}')

    bucket.on_delete = replace_before_delete
    assert gcs.acquire_lock(repo, ref, ttl=60) is None

    # Race 2: stale delete fails with NotFound (lock vanished before delete)
    age_object(repo, lock_key, 120)

    def vanish_before_delete(key: str) -> None:
        if key == lock_key:
            bucket.on_delete = None
            bucket.blob(lock_key).delete()

    bucket.on_delete = vanish_before_delete
    assert gcs.acquire_lock(repo, ref, ttl=60) is None

    # Race 3: delete succeeds, then create fails with PreconditionFailed
    third = gcs.acquire_lock(repo, ref, ttl=60)
    assert third is not None
    age_object(repo, lock_key, 120)

    def sneak_in_after_delete(key: str) -> None:
        raise gcs_exceptions.PreconditionFailed("won by another client")

    def race_on_create(key: str) -> None:
        if key == lock_key:
            bucket.on_delete = None
            bucket.on_upload = sneak_in_after_delete

    bucket.on_delete = race_on_create
    assert gcs.acquire_lock(repo, ref, ttl=60) is None


def test_acquire_lock_vanished_reload_and_missing_metadata():
    # Lock vanished before reload() -> returns None
    class _VanishReloadBlob(FakeBlob):
        def reload(self) -> None:
            raise gcs_exceptions.NotFound(self.name)

    vanish_bucket = _SingleBlobBucket(_VanishReloadBlob)
    vanish_bucket.blob("my-repo/refs/heads/main/LOCK.lock").upload_from_string('{"host": "a"}')
    vanish_repo = gcs.Repo(bucket=vanish_bucket, prefix="my-repo")
    assert gcs.acquire_lock(vanish_repo, "refs/heads/main", ttl=60) is None

    # Lock reload leaves time_created=None -> returns None
    class _NoCreatedBlob(FakeBlob):
        def reload(self) -> None:
            super().reload()
            self.time_created = None

    no_created_bucket = _SingleBlobBucket(_NoCreatedBlob)
    no_created_bucket.blob("my-repo/refs/heads/main/LOCK.lock").upload_from_string('{"host": "a"}')
    no_created_repo = gcs.Repo(bucket=no_created_bucket, prefix="my-repo")
    assert gcs.acquire_lock(no_created_repo, "refs/heads/main", ttl=60) is None

    # _create_lock_blob missing generation -> raises RefLockError
    class _NoGenerationBlob(FakeBlob):
        def upload_from_string(
            self,
            data: bytes | str,
            *,
            content_type: str = "text/plain",
            if_generation_match: int | None = None,
        ) -> None:
            super().upload_from_string(
                data, content_type=content_type, if_generation_match=if_generation_match
            )
            self.generation = None

    no_gen_bucket = _SingleBlobBucket(_NoGenerationBlob)
    no_gen_repo = gcs.Repo(bucket=no_gen_bucket, prefix="my-repo")
    with pytest.raises(gcs.RefLockError, match="no generation"):
        gcs.acquire_lock(no_gen_repo, "refs/heads/main", ttl=60)


def test_server_clock_attach_and_naive_date_header():
    clock = gcs._ServerClock()
    assert clock.now().tzinfo == UTC

    # Missing _http or hooks attribute is a safe no-op
    clock.attach(SimpleNamespace())
    clock.attach(SimpleNamespace(_http=SimpleNamespace()))
    clock.attach(SimpleNamespace(_http=SimpleNamespace(hooks=None)))

    # Response hook registered on client._http.hooks["response"] updates now()
    hooks: dict[str, list[Callable[..., None]]] = {}
    client = SimpleNamespace(_http=SimpleNamespace(hooks=hooks))
    clock.attach(client)
    assert hooks["response"] == [clock.observe_response]

    hooks["response"][0](SimpleNamespace(headers={"Date": "Tue, 02 Jan 2024 12:30:00 GMT"}))
    t1 = clock.now()
    assert (t1.year, t1.month, t1.day, t1.hour, t1.minute) == (2024, 1, 2, 12, 30)
    assert t1.tzinfo == UTC

    # Naive HTTP Date header (without timezone) is treated as UTC
    hooks["response"][0](SimpleNamespace(headers={"Date": "Wed, 03 Jan 2024 08:15:00"}))
    t2 = clock.now()
    assert (t2.year, t2.month, t2.day, t2.hour, t2.minute) == (2024, 1, 3, 8, 15)
    assert t2.tzinfo == UTC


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


def test_acquire_lock_uses_repo_server_clock_against_local_skew(repo: gcs.Repo):
    bucket = _fake_bucket(repo)
    # Simulate GCS server time 10 minutes behind local wall clock
    server_time = datetime.now(UTC) - timedelta(minutes=10)
    skewed_repo = gcs.Repo(bucket=bucket, prefix=repo.prefix, now=lambda: server_time)

    lock = gcs.acquire_lock(skewed_repo, "refs/heads/main", ttl=60)
    assert lock is not None
    # Backdate lock to server time (10 min behind local clock, ~0s old on server clock)
    bucket.age_object(lock.key, 600)

    # Must NOT be considered stale even though local wall clock is 600s ahead
    assert gcs.acquire_lock(skewed_repo, "refs/heads/main", ttl=60) is None
    locks = gcs.snapshot_repo(skewed_repo).locks
    assert len(locks) == 1 and locks[0].age == pytest.approx(0.0, abs=1.0)
