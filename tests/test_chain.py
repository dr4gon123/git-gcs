from datetime import UTC, datetime, timedelta

from git_gcs import chain
from git_gcs.chain import Bundle

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _bundle(sha: str, base: str | None = None, offset_s: int = 0, size: int = 100) -> Bundle:
    ref = "refs/heads/main"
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


def test_plan_compaction_identifies_deletes_without_gcs_keys():
    bundles = [
        _bundle(SHA_A, size=500),
        _bundle(SHA_B, base=SHA_A, size=50),
        _bundle(SHA_C, base=SHA_B, size=60),
    ]

    plan = chain.plan_compaction(bundles)

    assert plan.status == "compact"
    assert plan.head is not None and plan.head.sha == SHA_C
    assert len(plan.deletes) == 3
    assert plan.delete_bytes == 610


def test_plan_compaction_already_compact_and_fork():
    assert chain.plan_compaction([_bundle(SHA_A)]).status == "already_compact"

    forked = [_bundle(SHA_A, offset_s=0), _bundle(SHA_B, offset_s=10)]
    plan = chain.plan_compaction(forked)
    assert plan.status == "fork"
    assert plan.heads_count == 2


def test_chain_health_all_flagged_returns_all_as_extra():
    sole = _bundle(SHA_A)

    health = chain.chain_health([sole], {sole.key: "corrupt header"})

    assert health.state == "garbage"
    assert health.winner is None
    assert health.extra == [sole]


def test_chain_health_fork_with_deep_bad_includes_bad_in_extra():
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, offset_s=10)
    bad = _bundle(SHA_C, base=SHA_A, offset_s=20)

    health = chain.chain_health([a, b, bad], {bad.key: "bad prereq"})

    assert health.state == "fork"
    assert health.winner == b
    assert {x.key for x in health.extra} == {a.key, bad.key}


def test_reaches_chain_limit():
    bundles = [_bundle(SHA_A), _bundle(SHA_B, base=SHA_A), _bundle(SHA_C, base=SHA_B)]
    assert chain.reaches_chain_limit(bundles, max_chain=3)
    assert not chain.reaches_chain_limit(bundles, max_chain=4)
    assert not chain.reaches_chain_limit(bundles, max_chain=0)
