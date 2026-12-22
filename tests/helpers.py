import itertools
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from google.api_core import exceptions as gcs_exceptions

from git_gcs import gcs
from git_gcs.chain import Bundle

T0 = datetime(2026, 1, 1, tzinfo=UTC)

_generations = itertools.count(1)

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
ORPHAN = "f" * 40

# Integration targets (spec §8): STORAGE_EMULATOR_HOST selects the fake-gcs-server,
# GIT_GCS_TEST_BUCKET real GCS (never creating the bucket); with neither set the
# integration tests are skipped.
EMULATOR_ENV = "STORAGE_EMULATOR_HOST"
TEST_BUCKET_ENV = "GIT_GCS_TEST_BUCKET"
TEST_PROJECT_ENV = "GIT_GCS_TEST_PROJECT"
DEFAULT_TEST_PROJECT = "git-gcs"
FAKE_BUCKET = "git-remote-gcs-test"
NO_TARGET_SKIP_REASON = (
    "needs an integration target: set STORAGE_EMULATOR_HOST (fake) or GIT_GCS_TEST_BUCKET (real GCS)"
)
REAL_ONLY_SKIP_REASON = "fake-gcs-server ignores delete-time if_generation_match"


def integration_target() -> str | None:
    """The integration target selected by the environment: "fake", "real" or None."""
    if os.environ.get(EMULATOR_ENV):
        return "fake"
    if os.environ.get(TEST_BUCKET_ENV):
        return "real"
    return None


@dataclass
class FakeObject:
    data: bytes
    generation: int = field(default_factory=lambda: next(_generations))
    time_created: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated: datetime = field(default_factory=lambda: datetime.now(UTC))


class FakeBlob:
    """The subset of google.cloud.storage.Blob that git_gcs uses, including generation preconditions."""

    def __init__(self, bucket: "FakeBucket", name: str, obj: FakeObject | None = None):
        self.bucket = bucket
        self.name = name
        self.generation: int | None = None
        self.time_created: datetime | None = None
        self.updated: datetime | None = None
        self._size: int | None = None
        if obj is not None:
            self._load(obj)

    def _load(self, obj: FakeObject) -> None:
        self.generation = obj.generation
        self.time_created = obj.time_created
        self.updated = obj.updated
        self._size = len(obj.data)

    def _current(self) -> FakeObject:
        obj = self.bucket.objects.get(self.name)
        if obj is None or (self.generation is not None and obj.generation != self.generation):
            raise gcs_exceptions.NotFound(self.name)
        return obj

    def upload_from_string(
        self,
        data: bytes | str,
        *,
        content_type: str = "text/plain",
        if_generation_match: int | None = None,
    ) -> None:
        del content_type
        current = self.bucket.objects.get(self.name)
        if if_generation_match is not None and (current.generation if current else 0) != if_generation_match:
            raise gcs_exceptions.PreconditionFailed(self.name)
        obj = FakeObject(data.encode() if isinstance(data, str) else data)
        self.bucket.objects[self.name] = obj
        self._load(obj)
        self.bucket.uploads.append(self.name)
        if self.bucket.on_upload is not None:
            self.bucket.on_upload(self.name)

    def upload_from_filename(self, filename: str) -> None:
        self.upload_from_string(Path(filename).read_bytes())

    def download_as_bytes(self, *, start: int | None = None, end: int | None = None) -> bytes:
        is_range = start is not None or end is not None
        if is_range:
            self.bucket.range_reads.append((self.name, start, end))
        else:
            self.bucket.downloads.append(self.name)
        if self.bucket.on_download is not None:
            self.bucket.on_download(self.name)
        data = self._current().data
        if not is_range:
            return data
        lo = start or 0
        if len(data) == 0 or lo >= len(data):
            raise gcs_exceptions.RequestRangeNotSatisfiable(self.name)
        hi = None if end is None else end + 1
        return data[lo:hi]

    @property
    def size(self) -> int | None:
        return self._size

    def download_to_filename(self, filename: str) -> None:
        self.bucket.downloads.append(self.name)
        if self.bucket.on_download is not None:
            self.bucket.on_download(self.name)
        Path(filename).write_bytes(self._current().data)

    def delete(self, *, if_generation_match: int | None = None) -> None:
        if self.bucket.on_delete is not None:
            self.bucket.on_delete(self.name)
        current = self.bucket.objects.get(self.name)
        if current is None:
            raise gcs_exceptions.NotFound(self.name)
        if if_generation_match is not None and current.generation != if_generation_match:
            raise gcs_exceptions.PreconditionFailed(self.name)
        del self.bucket.objects[self.name]
        self.bucket.deletes.append(self.name)

    def reload(self) -> None:
        obj = self.bucket.objects.get(self.name)
        if obj is None:
            raise gcs_exceptions.NotFound(self.name)
        self._load(obj)

    def exists(self) -> bool:
        return self.name in self.bucket.objects


class FakeBucket:
    def __init__(self) -> None:
        self.objects: dict[str, FakeObject] = {}
        self.range_reads: list[tuple[str, int | None, int | None]] = []
        self.downloads: list[str] = []
        self.uploads: list[str] = []
        self.deletes: list[str] = []
        self.list_calls: int = 0
        self.on_upload: Callable[[str], None] | None = None
        self.on_download: Callable[[str], None] | None = None
        self.on_delete: Callable[[str], None] | None = None
        self.on_list: Callable[[str | None], None] | None = None

    def blob(self, blob_name: str) -> FakeBlob:
        return FakeBlob(self, blob_name)

    def list_blobs(self, *, prefix: str | None = None) -> list[FakeBlob]:
        self.list_calls += 1
        if self.on_list is not None:
            self.on_list(prefix)
        pref = prefix or ""
        return [FakeBlob(self, k, o) for k, o in sorted(self.objects.items()) if k.startswith(pref)]

    def has_key(self, key: str) -> bool:
        return key in self.objects

    def keys(self, prefix: str = "") -> list[str]:
        return [k for k in sorted(self.objects) if k.startswith(prefix)]

    def read_bytes(self, key: str) -> bytes:
        return self.objects[key].data

    def age_object(self, key: str, seconds: float) -> None:
        obj = self.objects[key]
        obj.time_created -= timedelta(seconds=seconds)
        obj.updated -= timedelta(seconds=seconds)

    def clear_records(self) -> None:
        self.range_reads.clear()
        self.downloads.clear()
        self.uploads.clear()
        self.deletes.clear()
        self.list_calls = 0


def fake_bucket(repo: gcs.Repo) -> FakeBucket:
    assert isinstance(repo.bucket, FakeBucket)
    return repo.bucket


def make_test_bundle(
    sha: str,
    base: str | None = None,
    offset_s: int = 0,
    size: int = 100,
    ref: str = "refs/heads/main",
) -> Bundle:
    filename = f"{base}-{sha}.bundle" if base else f"{sha}.bundle"
    return Bundle(
        ref=ref,
        sha=sha,
        kind="delta" if base else "full",
        base=base,
        key=f"repo/{ref}/{filename}",
        updated=T0 + timedelta(seconds=offset_s),
        size=size,
    )


def run_git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        pytest.fail(f"git {' '.join(args)} failed ({res.returncode}):\n{res.stderr}")
    return res.stdout.strip()


def commit(cwd: Path, name: str) -> str:
    (cwd / name).write_text(name)
    run_git(cwd, "add", name)
    run_git(cwd, "commit", "-q", "-m", name)
    return run_git(cwd, "rev-parse", "HEAD")


def plant(repo: gcs.Repo, ref: str, tip: str, base: str | None = None) -> str:
    """Plant a bundle key: a full for tip, or a delta link base->tip when base is given."""
    name = f"{tip}.bundle" if base is None else f"{base}-{tip}.bundle"
    key = repo.key(ref, name)
    repo.bucket.blob(key).upload_from_string("")
    return key


def make_bundle(work_dir: Path, name: str, *revs: str) -> Path:
    path = work_dir / name
    run_git(work_dir, "bundle", "create", str(path), *revs)
    return path


def age_object(repo: gcs.Repo, key: str, seconds: float) -> None:
    """Backdate an object so pick_newest / stale-lock logic sees it as older."""
    bucket_age = getattr(repo.bucket, "age_object", None)
    if callable(bucket_age):
        bucket_age(key, seconds)
        return
    raise TypeError(f"bucket {type(repo.bucket).__name__} does not support age_object")


def make_chain(work_dir: Path, names: list[str] | tuple[str, ...]) -> tuple[list[str], dict[str, Path]]:
    """Commit the names in order, creating a full bundle of the first commit and a delta per step.

    Returns (shas, {storage filename: local bundle path}) following the base-in-key convention.
    """
    shas: list[str] = []
    files: dict[str, Path] = {}
    for i, name in enumerate(names):
        shas.append(commit(work_dir, name))
        prefix = "" if i == 0 else f"{shas[i - 1]}-"
        files[f"{prefix}{shas[-1]}.bundle"] = make_bundle(
            work_dir, f"chain-{i}.bundle", "main" if i == 0 else f"{shas[i - 1]}..main"
        )
    return shas, files


def upload_chain(
    repo: gcs.Repo, ref: str, work_dir: Path, names: list[str] | tuple[str, ...]
) -> tuple[list[str], dict[str, Path]]:
    """make_chain, with every produced bundle uploaded to ref."""
    shas, files = make_chain(work_dir, names)
    for filename, path in files.items():
        repo.bucket.blob(repo.key(ref, filename)).upload_from_filename(str(path))
    return shas, files
