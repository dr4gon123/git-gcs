from datetime import UTC, datetime, timedelta

from git_gcs import chain
from git_gcs.chain import Bundle, PushDecision

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
SHA_E = "e" * 40
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _bundle(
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
    assert health.heads_count == 0
    assert health.extra == [sole]


def test_chain_health_fork_with_deep_bad_includes_bad_in_extra():
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, offset_s=10)
    bad = _bundle(SHA_C, base=SHA_A, offset_s=20)

    health = chain.chain_health([a, b, bad], {bad.key: "bad prereq"})

    assert health.state == "fork"
    assert health.winner == b
    assert health.heads_count == 2
    assert {x.key for x in health.extra} == {a.key, bad.key}


def test_chain_health_heads_count_variants():
    healthy = chain.chain_health([_bundle(SHA_A), _bundle(SHA_B, base=SHA_A)])
    assert healthy.state == "healthy"
    assert healthy.heads_count == 1

    forked = chain.chain_health([_bundle(SHA_A, offset_s=0), _bundle(SHA_B, offset_s=10)])
    assert forked.state == "fork"
    assert forked.heads_count == 2

    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, offset_s=10)
    collapsed = chain.chain_health([a, b], {b.key: "bad header"})
    assert collapsed.state == "garbage"
    assert collapsed.winner == a
    assert collapsed.heads_count == 1
    assert collapsed.extra == [b]

    all_bad = chain.chain_health([a, b], {a.key: "bad", b.key: "bad"})
    assert all_bad.state == "garbage"
    assert all_bad.winner is None
    assert all_bad.heads_count == 0
    assert all_bad.extra == [a, b]


def test_reaches_chain_limit():
    bundles = [_bundle(SHA_A), _bundle(SHA_B, base=SHA_A), _bundle(SHA_C, base=SHA_B)]
    assert chain.reaches_chain_limit(bundles, max_chain=3)
    assert not chain.reaches_chain_limit(bundles, max_chain=4)
    assert not chain.reaches_chain_limit(bundles, max_chain=0)


def test_parse_bundle_header_variants():
    full_raw = f"# v2 git bundle\n{SHA_A} refs/heads/main\n\nPACK\x00\xff".encode()
    assert chain.parse_bundle_header(full_raw) == ([], [SHA_A])

    delta_raw = f"# v2 git bundle\n-{SHA_A} base\n{SHA_B} refs/heads/main\n\nPACK\x00\xff".encode()
    assert chain.parse_bundle_header(delta_raw) == ([SHA_A], [SHA_B])

    crlf_raw = f"# v2 git bundle\r\n-{SHA_A} base\r\n{SHA_B} refs/heads/main\r\n\r\nPACK\x00".encode()
    assert chain.parse_bundle_header(crlf_raw) == ([SHA_A], [SHA_B])

    pack_no_blank = f"# v2 git bundle\n-{SHA_A} base\n{SHA_B} refs/heads/main\nPACK\x00\xff".encode()
    assert chain.parse_bundle_header(pack_no_blank) == ([SHA_A], [SHA_B])

    invalid_prereq_raw = (
        f"# v2 git bundle\n"
        f"-not-a-sha comment\n"
        f"-{'a' * 39} too-short\n"
        f"-{SHA_A} real-base\n"
        f"zzzz refs/heads/ignored\n"
        f"{SHA_B} refs/heads/main\n"
        f"\n"
        f"-{SHA_C} after-blank-ignored\n"
    ).encode()
    assert chain.parse_bundle_header(invalid_prereq_raw) == ([SHA_A], [SHA_B])


def test_header_mismatch():
    full = _bundle(SHA_A)
    delta = _bundle(SHA_B, base=SHA_A)

    assert chain.header_mismatch(full, [], [SHA_A]) is None
    assert chain.header_mismatch(delta, [SHA_A], [SHA_B]) is None

    wrong_prereq = chain.header_mismatch(delta, [SHA_C], [SHA_B])
    assert wrong_prereq is not None and "prerequisite" in wrong_prereq

    missing_prereq = chain.header_mismatch(delta, [], [SHA_B])
    assert missing_prereq is not None and "none" in missing_prereq

    missing_tip_delta = chain.header_mismatch(delta, [SHA_A], [SHA_C])
    assert missing_tip_delta is not None and SHA_B[:12] in missing_tip_delta

    missing_tip_full = chain.header_mismatch(full, [], [SHA_C])
    assert missing_tip_full is not None and SHA_A[:12] in missing_tip_full


def test_has_winner_gap():
    assert not chain.has_winner_gap([])
    assert not chain.has_winner_gap([_bundle(SHA_A), _bundle(SHA_B, base=SHA_A)])
    assert chain.has_winner_gap([_bundle(SHA_B, base=SHA_A)])

    # Off-chain garbage delta whose base is missing does not make the winner chain gapped.
    off_chain_gap = _bundle(SHA_D, base=SHA_E, offset_s=5)
    healthy_winner = _bundle(SHA_B, base=SHA_A, offset_s=20)
    assert not chain.has_winner_gap([_bundle(SHA_A, offset_s=10), healthy_winner, off_chain_gap])


def test_classify_push_decisions():
    def never_called(a: str, b: str) -> bool:
        raise AssertionError(f"is_ancestor({a}, {b}) should not be called")

    # Empty ref -> full
    assert chain.classify_push([], SHA_A, force=False, max_chain=5, is_ancestor=never_called) == PushDecision(
        "full", None
    )

    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    c = _bundle(SHA_C, base=SHA_B, offset_s=20)

    # No-op even with force or at max_chain, without calling is_ancestor
    assert chain.classify_push([a], SHA_A, force=True, max_chain=1, is_ancestor=never_called) == PushDecision(
        "noop", SHA_A
    )
    assert chain.classify_push(
        [a, b], SHA_B, force=False, max_chain=2, is_ancestor=never_called
    ) == PushDecision("noop", SHA_B)

    # Force -> full without calling is_ancestor
    assert chain.classify_push([a], SHA_B, force=True, max_chain=10, is_ancestor=never_called) == PushDecision(
        "full", SHA_A
    )

    # Non-fast-forward -> reject_non_ff (calls is_ancestor exactly once)
    calls: list[tuple[str, str]] = []

    def deny(anc: str, desc: str) -> bool:
        calls.append((anc, desc))
        return False

    assert chain.classify_push([a], SHA_B, force=False, max_chain=10, is_ancestor=deny) == PushDecision(
        "reject_non_ff", SHA_A
    )
    assert calls == [(SHA_A, SHA_B)]

    # Fast-forward -> delta (calls is_ancestor exactly once)
    calls.clear()

    def allow(anc: str, desc: str) -> bool:
        calls.append((anc, desc))
        return True

    assert chain.classify_push([a], SHA_B, force=False, max_chain=10, is_ancestor=allow) == PushDecision(
        "delta", SHA_A
    )
    assert calls == [(SHA_A, SHA_B)]

    # Off-chain garbage delta does NOT trigger gap reset
    off_chain_gap = _bundle(SHA_D, base=SHA_E, offset_s=5)
    assert chain.classify_push(
        [a, b, off_chain_gap], SHA_C, force=False, max_chain=10, is_ancestor=allow
    ) == PushDecision("delta", SHA_B)

    # Winner-chain gap -> full
    gapped = [_bundle(SHA_B, base=SHA_A, offset_s=10)]
    assert chain.classify_push(gapped, SHA_C, force=False, max_chain=10, is_ancestor=allow) == PushDecision(
        "full", SHA_B
    )

    # Reaches chain limit -> full
    assert chain.classify_push([a, b, c], SHA_D, force=False, max_chain=3, is_ancestor=allow) == PushDecision(
        "full", SHA_C
    )


def test_head_refs_and_pick_head():
    assert chain.pick_head([]) is None

    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    full_b = _bundle(SHA_B, offset_s=20)
    picked = chain.pick_head([a, b, full_b])
    assert picked == full_b

    older_fork = _bundle(SHA_C, offset_s=5, ref="refs/heads/feature")
    newer_fork = _bundle(SHA_D, offset_s=30, ref="refs/heads/feature")
    assert chain.pick_head([older_fork, newer_fork]) == newer_fork

    listing = {
        "refs/heads/z": [older_fork, newer_fork],
        "refs/heads/empty": [],
        "refs/heads/a": [a, b],
    }
    assert chain.head_refs(listing) == {
        "refs/heads/a": SHA_B,
        "refs/heads/z": SHA_D,
    }


def test_compaction_deletes():
    # Linear chain plus target full of head: target full is kept.
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    full_b = _bundle(SHA_B, offset_s=20)
    assert {x.key for x in chain.compaction_deletes([a, b, full_b], SHA_B)} == {a.key, b.key}

    # Fork: bundles needed by the other head's chain are preserved.
    c = _bundle(SHA_C, base=SHA_A, offset_s=15)
    assert {x.key for x in chain.compaction_deletes([a, b, c], SHA_B)} == {b.key}

    # Garbage whose tip is covered is deleted; unrelated garbage is left alone.
    unrelated = _bundle(SHA_E, offset_s=1)
    assert {x.key for x in chain.compaction_deletes([a, b, full_b, unrelated], SHA_B)} == {a.key, b.key}

    old_full_a = _bundle(SHA_A, offset_s=1)
    assert {x.key for x in chain.compaction_deletes([a, b, old_full_a, unrelated], SHA_B)} == {
        a.key,
        b.key,
        old_full_a.key,
    }
