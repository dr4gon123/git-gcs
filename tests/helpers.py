import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from git_gcs import gcs

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
ORPHAN = "f" * 40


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
    objects = getattr(repo.bucket, "objects", None)
    if objects is None:
        raise TypeError(f"bucket {type(repo.bucket).__name__} does not support age_object")
    obj = objects[key]
    obj.time_created -= timedelta(seconds=seconds)
    obj.updated -= timedelta(seconds=seconds)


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
