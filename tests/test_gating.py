# pyright: basic

from conftest import integration_target


def test_no_env_var_means_no_target(monkeypatch):
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.delenv("GIT_GCS_TEST_BUCKET", raising=False)
    assert integration_target() is None


def test_emulator_var_selects_fake(monkeypatch):
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://localhost:4443")
    monkeypatch.delenv("GIT_GCS_TEST_BUCKET", raising=False)
    assert integration_target() == "fake"


def test_bucket_var_selects_real(monkeypatch):
    monkeypatch.delenv("STORAGE_EMULATOR_HOST", raising=False)
    monkeypatch.setenv("GIT_GCS_TEST_BUCKET", "git-gcs-test-scratch")
    assert integration_target() == "real"


def test_emulator_var_wins_over_bucket_var(monkeypatch):
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://localhost:4443")
    monkeypatch.setenv("GIT_GCS_TEST_BUCKET", "git-gcs-test-scratch")
    assert integration_target() == "fake"
