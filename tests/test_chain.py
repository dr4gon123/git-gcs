from datetime import UTC, datetime, timedelta

from helpers import ORPHAN, SHA_A, SHA_B, SHA_C, SHA_D

from git_gcs import chain
from git_gcs.chain import Bundle, PushDecision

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


def test_head_bundles_single_fork_and_shared_tip() -> None:
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    assert chain.head_bundles([a, b]) == [b]

    # Shared tip: full + delta ending at SHA_B are both structural heads for the same tip
    full_b = _bundle(SHA_B, offset_s=20)
    assert chain.head_bundles([a, b, full_b]) == [b, full_b]

    # Fork: two distinct tips with no delta extending either
    c = _bundle(SHA_C, offset_s=30)
    assert chain.head_bundles([a, b, c]) == [b, c]


def test_pick_head_single_fork_empty_and_cycle() -> None:
    assert chain.pick_head([]) is None

    a = _bundle(SHA_A, offset_s=0)
    assert chain.pick_head([a]) == a

    # Fork tie-break picks newest by updated, not tip SHA or list order
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    full_b = _bundle(SHA_B, offset_s=20)
    assert chain.pick_head([a, b, full_b]) == full_b

    older_high_sha = _bundle(SHA_D, offset_s=5)
    newer_low_sha = _bundle(SHA_B, base=SHA_A, offset_s=30)
    assert chain.pick_head([newer_low_sha, a, older_high_sha]) == newer_low_sha

    # Base/tip cycle hides every head -> None
    cyc_a = _bundle(SHA_A, base=SHA_B)
    cyc_b = _bundle(SHA_B, base=SHA_A)
    assert chain.pick_head([cyc_a, cyc_b]) is None


def test_bundle_chain_variants() -> None:
    # Full-only
    a = _bundle(SHA_A, offset_s=0)
    assert chain.bundle_chain([a], SHA_A) == [a]

    # Chain walk returns oldest first even when input order is scrambled
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    c = _bundle(SHA_C, base=SHA_B, offset_s=20)
    assert [(x.kind, x.sha) for x in chain.bundle_chain([c, a, b], SHA_C)] == [
        ("full", SHA_A),
        ("delta", SHA_B),
        ("delta", SHA_C),
    ]

    # Prefers full of a tip over delta ending at that tip
    full_b = _bundle(SHA_B, offset_s=25)
    assert chain.bundle_chain([a, b, full_b], SHA_B) == [full_b]

    # Gap stops the walk with the missing-base delta included
    gap_c = _bundle(SHA_C, base=ORPHAN)
    after_gap = _bundle(SHA_D, base=SHA_C)
    assert [(x.kind, x.sha) for x in chain.bundle_chain([gap_c, after_gap], SHA_D)] == [
        ("delta", SHA_C),
        ("delta", SHA_D),
    ]

    # Unknown tip yields []
    assert chain.bundle_chain([a, b], SHA_D) == []

    # Cycle terminates cleanly without looping
    cyc_a = _bundle(SHA_A, base=SHA_B)
    cyc_b = _bundle(SHA_B, base=SHA_A)
    assert [(x.kind, x.sha) for x in chain.bundle_chain([cyc_a, cyc_b], SHA_B)] == [
        ("delta", SHA_A),
        ("delta", SHA_B),
    ]


def test_chain_garbage_healthy_and_unreachable_orphan() -> None:
    a = _bundle(SHA_A)
    b = _bundle(SHA_B, base=SHA_A)
    c = _bundle(SHA_C, base=SHA_B)
    assert chain.chain_garbage([a, b, c]) == []

    # Unreachable orphan delta ending at the same tip as a live link
    orphan_delta = _bundle(SHA_B, base=ORPHAN)
    assert chain.chain_garbage([a, b, orphan_delta]) == [orphan_delta]


def test_chain_health_six_scenarios() -> None:
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    full_b = _bundle(SHA_B, offset_s=20)

    # 1. Healthy
    healthy = chain.chain_health([a, b])
    assert healthy.state == "healthy"
    assert healthy.winner == b
    assert healthy.chain == [a, b]
    assert healthy.extra == []
    assert healthy.heads_count == 1

    # 2. Redundant full
    redundant = chain.chain_health([a, b, full_b])
    assert redundant.state == "redundant"
    assert redundant.winner == full_b
    assert redundant.chain == [full_b]
    assert {x.key for x in redundant.extra} == {a.key, b.key}
    assert redundant.heads_count == 1

    # 3. Fork
    fork_tip = _bundle(SHA_C, offset_s=30)
    forked = chain.chain_health([a, b, fork_tip])
    assert forked.state == "fork"
    assert forked.winner == fork_tip
    assert forked.chain == [fork_tip]
    assert {x.key for x in forked.extra} == {a.key, b.key}
    assert forked.heads_count == 2

    # 4. Gap
    gapped_link = _bundle(SHA_C, base=ORPHAN, offset_s=40)
    gap = chain.chain_health([gapped_link])
    assert gap.state == "gap"
    assert gap.winner == gapped_link
    assert gap.chain == [gapped_link]
    assert gap.extra == []
    assert gap.heads_count == 1

    # 5. Garbage (unreachable orphan delta without deep_bad)
    orphan_delta = _bundle(SHA_B, base=ORPHAN, offset_s=5)
    garbage = chain.chain_health([a, b, orphan_delta])
    assert garbage.state == "garbage"
    assert garbage.winner == b
    assert garbage.chain == [a, b]
    assert garbage.extra == [orphan_delta]
    assert garbage.heads_count == 1

    # 6. deep_bad mismatch turning a healthy/forked graph into garbage, plus un-headed all-bad
    collapsed = chain.chain_health([a, fork_tip], {fork_tip.key: "bad header"})
    assert collapsed.state == "garbage"
    assert collapsed.winner == a
    assert collapsed.heads_count == 1
    assert collapsed.extra == [fork_tip]

    all_bad = chain.chain_health([a, fork_tip], {a.key: "bad", fork_tip.key: "bad"})
    assert all_bad.state == "garbage"
    assert all_bad.winner is None
    assert all_bad.heads_count == 0
    assert all_bad.extra == [a, fork_tip]


def test_chain_health_all_flagged_returns_all_as_extra() -> None:
    sole = _bundle(SHA_A)

    health = chain.chain_health([sole], {sole.key: "corrupt header"})

    assert health.state == "garbage"
    assert health.winner is None
    assert health.heads_count == 0
    assert health.extra == [sole]


def test_chain_health_fork_with_deep_bad_includes_bad_in_extra() -> None:
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, offset_s=10)
    bad = _bundle(SHA_C, base=SHA_A, offset_s=20)

    health = chain.chain_health([a, b, bad], {bad.key: "bad prereq"})

    assert health.state == "fork"
    assert health.winner == b
    assert health.heads_count == 2
    assert {x.key for x in health.extra} == {a.key, bad.key}


def test_plan_compaction_identifies_deletes_without_gcs_keys() -> None:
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


def test_plan_compaction_no_head_already_compact_and_fork() -> None:
    assert chain.plan_compaction([]).status == "no_head"
    assert chain.plan_compaction([_bundle(SHA_A, base=SHA_B), _bundle(SHA_B, base=SHA_A)]).status == "no_head"
    assert chain.plan_compaction([_bundle(SHA_A)]).status == "already_compact"

    forked = [_bundle(SHA_A, offset_s=0), _bundle(SHA_B, offset_s=10)]
    plan = chain.plan_compaction(forked)
    assert plan.status == "fork"
    assert plan.heads_count == 2


def test_reaches_chain_limit() -> None:
    bundles = [_bundle(SHA_A), _bundle(SHA_B, base=SHA_A), _bundle(SHA_C, base=SHA_B)]
    assert chain.reaches_chain_limit(bundles, max_chain=3)
    assert not chain.reaches_chain_limit(bundles, max_chain=4)
    assert not chain.reaches_chain_limit(bundles, max_chain=0)
    assert not chain.reaches_chain_limit(bundles, max_chain=-1)


def test_parse_bundle_header_variants() -> None:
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


def test_header_mismatch() -> None:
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


def test_has_winner_gap() -> None:
    assert not chain.has_winner_gap([])
    assert not chain.has_winner_gap([_bundle(SHA_A), _bundle(SHA_B, base=SHA_A)])
    assert chain.has_winner_gap([_bundle(SHA_B, base=SHA_A)])

    # Off-chain garbage delta whose base is missing does not make the winner chain gapped.
    off_chain_gap = _bundle(SHA_D, base=ORPHAN, offset_s=5)
    healthy_winner = _bundle(SHA_B, base=SHA_A, offset_s=20)
    assert not chain.has_winner_gap([_bundle(SHA_A, offset_s=10), healthy_winner, off_chain_gap])


def test_classify_push_decisions() -> None:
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
    off_chain_gap = _bundle(SHA_D, base=ORPHAN, offset_s=5)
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


def test_head_refs_sorted_and_skips_none() -> None:
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    older_fork = _bundle(SHA_C, offset_s=5, ref="refs/heads/z")
    newer_fork = _bundle(SHA_D, offset_s=30, ref="refs/heads/z")
    cyc = [_bundle(SHA_A, base=SHA_B, ref="refs/heads/cyc"), _bundle(SHA_B, base=SHA_A, ref="refs/heads/cyc")]

    listing = {
        "refs/heads/z": [older_fork, newer_fork],
        "refs/heads/empty": [],
        "refs/heads/cyc": cyc,
        "refs/heads/a": [a, b],
    }
    assert list(chain.head_refs(listing).items()) == [
        ("refs/heads/a", SHA_B),
        ("refs/heads/z", SHA_D),
    ]


def test_compaction_deletes() -> None:
    # Linear chain plus target full of head: target full is kept.
    a = _bundle(SHA_A, offset_s=0)
    b = _bundle(SHA_B, base=SHA_A, offset_s=10)
    full_b = _bundle(SHA_B, offset_s=20)
    assert {x.key for x in chain.compaction_deletes([a, b, full_b], SHA_B)} == {a.key, b.key}

    # Fork: bundles needed by the other head's chain are preserved.
    c = _bundle(SHA_C, base=SHA_A, offset_s=15)
    assert {x.key for x in chain.compaction_deletes([a, b, c], SHA_B)} == {b.key}

    # Garbage whose tip is covered is deleted; unrelated garbage is left alone.
    unrelated = _bundle(ORPHAN, offset_s=1)
    assert {x.key for x in chain.compaction_deletes([a, b, full_b, unrelated], SHA_B)} == {a.key, b.key}

    old_full_a = _bundle(SHA_A, offset_s=1)
    assert {x.key for x in chain.compaction_deletes([a, b, old_full_a, unrelated], SHA_B)} == {
        a.key,
        b.key,
        old_full_a.key,
    }
