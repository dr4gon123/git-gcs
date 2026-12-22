# pyright: basic

import itertools
import os
import subprocess
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from google.api_core import exceptions as gcs_exceptions
from google.cloud import storage

from git_gcs import gcs
from git_gcs.infra import Config

_generations = itertools.count(1)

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


def pytest_collection_modifyitems(config, items):
    # Green policy (spec §10): integration tests need a target env var, and real-only
    # tests skip visibly on the fake target (and without any) with the documented reason.
    target = integration_target()
    skip_no_target = pytest.mark.skip(reason=NO_TARGET_SKIP_REASON)
    skip_real_only = pytest.mark.skip(reason=REAL_ONLY_SKIP_REASON)
    for item in items:
        if item.get_closest_marker("real_gcs_only"):
            if target != "real":
                item.add_marker(skip_real_only)
        elif target is None and item.get_closest_marker("integration"):
            item.add_marker(skip_no_target)


@dataclass
class FakeObject:
    data: bytes
    generation: int = field(default_factory=lambda: next(_generations))
    time_created: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated: datetime = field(default_factory=lambda: datetime.now(UTC))


class FakeBlob:
    """The subset of google.cloud.storage.Blob that git_gcs uses, including generation preconditions"""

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

    def upload_from_string(self, data, content_type=None, if_generation_match=None):
        current = self.bucket.objects.get(self.name)
        if if_generation_match is not None and (current.generation if current else 0) != if_generation_match:
            raise gcs_exceptions.PreconditionFailed(self.name)
        obj = FakeObject(data.encode() if isinstance(data, str) else data)
        self.bucket.objects[self.name] = obj
        self._load(obj)
        self.bucket.uploads.append(self.name)
        if self.bucket.on_upload is not None:
            self.bucket.on_upload(self.name)

    def upload_from_filename(self, filename):
        self.upload_from_string(Path(filename).read_bytes())

    def download_as_bytes(self, start: int | None = None, end: int | None = None) -> bytes:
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

    def download_to_filename(self, filename):
        self.bucket.downloads.append(self.name)
        if self.bucket.on_download is not None:
            self.bucket.on_download(self.name)
        Path(filename).write_bytes(self._current().data)

    def delete(self, if_generation_match=None):
        if self.bucket.on_delete is not None:
            self.bucket.on_delete(self.name)
        current = self.bucket.objects.get(self.name)
        if current is None:
            raise gcs_exceptions.NotFound(self.name)
        if if_generation_match is not None and current.generation != if_generation_match:
            raise gcs_exceptions.PreconditionFailed(self.name)
        del self.bucket.objects[self.name]
        self.bucket.deletes.append(self.name)

    def reload(self):
        obj = self.bucket.objects.get(self.name)
        if obj is None:
            raise gcs_exceptions.NotFound(self.name)
        self._load(obj)

    def exists(self):
        return self.name in self.bucket.objects


class FakeBucket:
    def __init__(self):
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

    def list_blobs(self, prefix: str | None = None) -> list[FakeBlob]:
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


@pytest.fixture
def repo() -> gcs.Repo:
    return gcs.Repo(bucket=FakeBucket(), prefix="my-repo")


@pytest.fixture
def conf() -> Config:
    return Config(verbose=False, lock_ttl=60)


def _purge_prefix(bucket, prefix: str) -> None:
    """Best-effort teardown: delete every blob under `prefix`, ignoring API errors."""
    try:
        blobs = list(bucket.list_blobs(prefix=prefix))
    except gcs_exceptions.GoogleAPIError:
        return
    for blob in blobs:
        try:
            blob.delete()
        except gcs_exceptions.GoogleAPIError:
            continue


@pytest.fixture(scope="session")
def bucket() -> storage.Bucket:
    target = integration_target()
    if target is None:
        pytest.skip(NO_TARGET_SKIP_REASON)
    if target == "real":
        # the scratch bucket is pre-provisioned, never create it (spec §10)
        project = os.environ.get(TEST_PROJECT_ENV, DEFAULT_TEST_PROJECT)
        return storage.Client(project=project).bucket(os.environ[TEST_BUCKET_ENV])
    client = storage.Client()
    try:
        return client.create_bucket(FAKE_BUCKET)
    except gcs_exceptions.Conflict:
        return client.bucket(FAKE_BUCKET)


@pytest.fixture(scope="session")
def run_prefix(bucket) -> Iterator[str]:
    """Per-run UUID prefix isolating this run in the shared bucket, purged on teardown."""
    prefix = uuid.uuid4().hex
    yield prefix
    _purge_prefix(bucket, prefix)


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


def plant(repo, ref, tip, base=None):
    """Plant a bundle key: a full for tip, or a delta link base->tip when base is given."""
    name = f"{tip}.bundle" if base is None else f"{base}-{tip}.bundle"
    key = repo.key(ref, name)
    repo.bucket.blob(key).upload_from_string("")
    return key


def make_bundle(work_dir, name, *revs):
    path = work_dir / name
    run_git(work_dir, "bundle", "create", str(path), *revs)
    return path


def age_object(repo, key, seconds):
    """Backdate an object so pick_newest / stale-lock logic sees it as older."""
    repo.bucket.age_object(key, seconds)


def make_chain(work_dir, names):
    """Commit the names in order, creating a full bundle of the first commit and a delta per step.

    Returns (shas, {storage filename: local bundle path}) following the base-in-key convention.
    """
    shas, files = [], {}
    for i, name in enumerate(names):
        shas.append(commit(work_dir, name))
        prefix = "" if i == 0 else f"{shas[i - 1]}-"
        files[f"{prefix}{shas[-1]}.bundle"] = make_bundle(
            work_dir, f"chain-{i}.bundle", "main" if i == 0 else f"{shas[i - 1]}..main"
        )
    return shas, files


def upload_chain(repo, ref, work_dir, names):
    """make_chain, with every produced bundle uploaded to ref."""
    shas, files = make_chain(work_dir, names)
    for filename, path in files.items():
        repo.bucket.blob(repo.key(ref, filename)).upload_from_filename(str(path))
    return shas, files


@pytest.fixture
def git_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.com")


@pytest.fixture
def work_dir(tmp_path, monkeypatch, git_env) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def clone_dir(tmp_path, git_env) -> Path:
    path = tmp_path / "clone"
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    return path
