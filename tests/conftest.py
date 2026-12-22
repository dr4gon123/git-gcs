import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from google.api_core import exceptions as gcs_exceptions
from google.cloud import storage
from helpers import (
    DEFAULT_TEST_PROJECT,
    FAKE_BUCKET,
    NO_TARGET_SKIP_REASON,
    REAL_ONLY_SKIP_REASON,
    TEST_BUCKET_ENV,
    TEST_PROJECT_ENV,
    FakeBucket,
    integration_target,
    run_git,
)

from git_gcs import gcs
from git_gcs.infra import Config


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # Green policy (spec §10): integration tests need a target env var, and real-only
    # tests skip visibly on the fake target (and without any) with the documented reason.
    del config
    target = integration_target()
    skip_no_target = pytest.mark.skip(reason=NO_TARGET_SKIP_REASON)
    skip_real_only = pytest.mark.skip(reason=REAL_ONLY_SKIP_REASON)
    for item in items:
        if item.get_closest_marker("real_gcs_only"):
            if target != "real":
                item.add_marker(skip_real_only)
        elif target is None and item.get_closest_marker("integration"):
            item.add_marker(skip_no_target)


@pytest.fixture
def repo() -> gcs.Repo:
    return gcs.Repo(bucket=FakeBucket(), prefix="my-repo")


@pytest.fixture
def conf() -> Config:
    return Config(verbose=False, lock_ttl=60)


def _purge_prefix(bucket: storage.Bucket, prefix: str) -> None:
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
def run_prefix(bucket: storage.Bucket) -> Iterator[str]:
    """Per-run UUID prefix isolating this run in the shared bucket, purged on teardown."""
    prefix = uuid.uuid4().hex
    yield prefix
    _purge_prefix(bucket, prefix)


@pytest.fixture
def git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.com")


@pytest.fixture
def work_dir(tmp_path: Path, git_env: None) -> Path:
    del git_env
    path = tmp_path / "work"
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    return path


@pytest.fixture
def clone_dir(tmp_path: Path, git_env: None) -> Path:
    del git_env
    path = tmp_path / "clone"
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    return path
