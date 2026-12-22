"""Pure in-process Chain graph analysis, health classification, compaction/repair planning, and
bundle header inspection.

Zero I/O, zero GCS SDK imports, zero key-layout knowledge: operates strictly on Bundle values
and raw bundle header bytes.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

SHA_RE = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Bundle:
    ref: str
    sha: str  # the tip
    kind: Literal["full", "delta"]
    base: str | None  # fulls are chain roots (base=None), deltas extend their base
    key: str
    updated: datetime
    size: int  # object size in bytes


@dataclass(frozen=True)
class ChainHealth:
    """Health verdict for one ref's bundle graph (spec §7)."""

    state: Literal["healthy", "redundant", "fork", "gap", "garbage"]
    winner: Bundle | None  # what clients see: the head (newest tie-break on fork)
    chain: list[Bundle] = field(default_factory=list)  # the winner's chain, oldest first
    extra: list[Bundle] = field(default_factory=list)  # bundles --repair deletes
    heads_count: int = 0


@dataclass(frozen=True)
class PushDecision:
    """Pure push classification for one ref."""

    action: Literal["noop", "reject_non_ff", "full", "delta"]
    head: str | None


@dataclass(frozen=True)
class CompactionPlan:
    """Pure compaction plan for one ref's bundles."""

    status: Literal["compact", "already_compact", "no_head", "fork"]
    head: Bundle | None = None
    heads_count: int = 0
    deletes: list[Bundle] = field(default_factory=list)

    @property
    def delete_bytes(self) -> int:
        return sum(b.size for b in self.deletes)


def _pick_newest(bundles: list[Bundle]) -> Bundle:
    """Newest bundle by updated — the fork tie-breaker for pick_head, nothing else."""
    return max(bundles, key=lambda b: b.updated)


def head_bundles(bundles: list[Bundle]) -> list[Bundle]:
    """Bundles whose tip no delta on the ref uses as a base — the structural heads.

    Bundles sharing one tip are one head, not a fork: a full-of-head plus a delta ending at it
    (e.g. a mid-compaction leftover) reconstruct the same head.
    """
    bases = {b.base for b in bundles if b.kind == "delta"}
    return [b for b in bundles if b.sha not in bases]


def pick_head(bundles: list[Bundle]) -> Bundle | None:
    """A ref's head: the tip no delta uses as a base; on a fork (>= 2 heads) newest decides."""
    if heads := head_bundles(bundles):
        return _pick_newest(heads)
    return None  # unreachable for real data: a base/tip cycle would be needed to hide every head


def bundle_chain(bundles: list[Bundle], tip: str) -> list[Bundle]:
    """The chain ending at tip, walked back to its root full and returned oldest bundle first.

    Each step prefers a full of the tip, then a delta whose base the ref provides; a gap ends the
    walk with the delta whose base is missing included. A tip no bundle provides yields [].
    """
    by_tip: dict[str, list[Bundle]] = {}
    for bundle in bundles:
        by_tip.setdefault(bundle.sha, []).append(bundle)
    chain: list[Bundle] = []
    seen: set[str] = set()
    while tip not in seen and tip in by_tip:
        seen.add(tip)
        candidates = by_tip[tip]
        link = (
            next((b for b in candidates if b.kind == "full"), None)  # a chain root ends the walk
            or next((b for b in candidates if b.kind == "delta" and b.base in by_tip), None)
            or next((b for b in candidates if b.kind == "delta"), None)  # else the gap itself
        )
        if link is None:
            break
        chain.append(link)
        if link.kind != "delta" or link.base is None:
            break
        tip = link.base
    chain.reverse()
    return chain


def chain_gaps(bundles: list[Bundle]) -> list[Bundle]:
    """Deltas whose base no bundle on the ref provides — a broken chain (glossary: gap)."""
    tips = {b.sha for b in bundles}
    return [b for b in bundles if b.kind == "delta" and b.base not in tips]


def chain_garbage(bundles: list[Bundle]) -> list[Bundle]:
    """Bundles on no head's chain (glossary: garbage) — invisible to clients, safe to delete."""
    reachable = {b.key for head in head_bundles(bundles) for b in bundle_chain(bundles, head.sha)}
    return [b for b in bundles if b.key not in reachable]


def _chain_off_winner(bundles: list[Bundle], winner_chain: list[Bundle]) -> list[Bundle]:
    """Bundles not on the winner's chain: garbage, loser chains, broken sub-chains."""
    keep = {b.key for b in winner_chain}
    return [b for b in bundles if b.key not in keep]


def _covered_shas(bundles: list[Bundle], head_sha: str) -> set[str]:
    """SHAs a full of head_sha provides per the ref's own delta graph: the head tip plus,
    transitively, the bases of deltas ending at covered tips."""
    covered = {head_sha}
    while True:
        bases = {
            b.base
            for b in bundles
            if b.kind == "delta" and b.base is not None and b.sha in covered and b.base not in covered
        }
        if not bases:
            return covered
        covered |= bases


def _links_are_covered(bundles: list[Bundle], head_sha: str, garbage: list[Bundle]) -> bool:
    """Whether every garbage bundle is an old-chain link a full of the head supersedes."""
    tips = {b.sha for b in bundles}
    covered = _covered_shas(bundles, head_sha)
    links = all(b.sha in covered and (b.kind == "full" or b.base in tips) for b in garbage)
    return links and any(b.kind == "full" and b.sha == head_sha for b in bundles)


def chain_health(bundles: list[Bundle], deep_bad: dict[str, str] | None = None) -> ChainHealth:
    """Classify one ref's bundles per spec §7: fork > gap > garbage > redundant-full > healthy.

    deep_bad maps keys to header-vs-key mismatch reasons (--deep); flagged bundles are garbage and
    are taken out of the graph before classifying, so links they covered become the live chain.
    `health.extra` is always the exact set of bundles `--repair` deletes.
    """
    deep_bad = deep_bad or {}
    bad = [b for b in bundles if b.key in deep_bad]
    effective = [b for b in bundles if b.key not in deep_bad]
    winner = pick_head(effective)
    if winner is None:  # every bundle flagged (or a base/tip cycle): nothing valid remains
        return ChainHealth(state="garbage", winner=None, extra=list(bundles))
    chain = bundle_chain(effective, winner.sha)
    heads = {b.sha for b in head_bundles(effective)}
    heads_count = len(heads)
    garbage = chain_garbage(effective)
    off_winner = [*_chain_off_winner(effective, chain), *bad]
    if heads_count > 1:
        return ChainHealth("fork", winner, chain, off_winner, heads_count=heads_count)
    if chain[0].kind == "delta":  # the walk stopped at a missing base: fetching fails mid-walk
        return ChainHealth("gap", winner, chain, off_winner, heads_count=heads_count)
    if not deep_bad and not garbage:
        return ChainHealth("healthy", winner, chain, heads_count=heads_count)
    if not deep_bad and _links_are_covered(effective, winner.sha, garbage):
        return ChainHealth("redundant", winner, chain, garbage, heads_count=heads_count)
    return ChainHealth("garbage", winner, chain, off_winner, heads_count=heads_count)


def has_winner_gap(bundles: list[Bundle]) -> bool:
    """Whether the winner's chain stops at a delta with a missing base (matching chain_health)."""
    winner = pick_head(bundles)
    if winner is None:
        return False
    chain = bundle_chain(bundles, winner.sha)
    return bool(chain) and chain[0].kind == "delta"


def classify_push(
    bundles: list[Bundle],
    sha: str,
    *,
    force: bool,
    max_chain: int,
    is_ancestor: Callable[[str, str], bool],
) -> PushDecision:
    """Classify a push of `sha` onto a ref's bundles without touching GCS or local git."""
    head = winner.sha if (winner := pick_head(bundles)) else None
    if head == sha:
        return PushDecision("noop", head)
    if head is None:
        return PushDecision("full", None)
    if force:
        return PushDecision("full", head)
    if not is_ancestor(head, sha):
        return PushDecision("reject_non_ff", head)
    if has_winner_gap(bundles) or reaches_chain_limit(bundles, max_chain):
        return PushDecision("full", head)
    return PushDecision("delta", head)


def parse_bundle_header(raw: bytes) -> tuple[list[str], list[str]]:
    """Parse (prerequisite shas, ref shas) from a git bundle v2 plain-text header.

    Reads only lines before the blank line separating the header from the binary PACK;
    the ref *name* is not returned (pinned temp refs make it cosmetic).
    """
    prereqs: list[str] = []
    ref_shas: list[str] = []
    for raw_line in raw.split(b"\n"):
        if not raw_line.strip() or raw_line.startswith(b"PACK"):
            break
        line = raw_line.decode("ascii", errors="ignore")
        if line.startswith("-"):
            if SHA_RE.fullmatch(line[1:41]):
                prereqs.append(line[1:41])
        elif SHA_RE.fullmatch(line[:40]):
            ref_shas.append(line[:40])
    return prereqs, ref_shas


def header_mismatch(bundle: Bundle, prereqs: list[str], ref_shas: list[str]) -> str | None:
    """Return why a bundle's header contradicts its key (spec §7 --deep), or None if valid."""
    if bundle.kind == "delta" and prereqs != [bundle.base]:
        base = (bundle.base or "(none)")[:12]
        return f"prerequisite(s) {prereqs or ['none']} != base {base}"
    if bundle.sha not in ref_shas:
        return f"ref line(s) {ref_shas or ['none']} don't name tip {bundle.sha[:12]}"
    return None


def compaction_deletes(bundles: list[Bundle], head_sha: str) -> list[Bundle]:
    """Bundles a compaction to full(head_sha) may delete: the head's chain (its links and old
    fulls) plus garbage whose tip the new full covers, excluding any full bundle of head_sha itself.
    Fork losers and anything another head's chain needs are left for doctor --repair."""
    chain = bundle_chain(bundles, head_sha)
    needed_elsewhere = {
        b.key
        for other in head_bundles(bundles)
        if other.sha != head_sha
        for b in bundle_chain(bundles, other.sha)
    }
    covered = _covered_shas(bundles, head_sha)
    garbage = {b.key: b for b in chain_garbage(bundles)}

    def _is_target_full(b: Bundle) -> bool:
        return b.kind == "full" and b.sha == head_sha

    deletes = {b.key: b for b in chain if not _is_target_full(b) and b.key not in needed_elsewhere}
    deletes.update({key: b for key, b in garbage.items() if not _is_target_full(b) and b.sha in covered})
    return list(deletes.values())


def plan_compaction(bundles: list[Bundle]) -> CompactionPlan:
    """Plan compaction for one ref without touching GCS or local git."""
    head = pick_head(bundles)
    if head is None:
        return CompactionPlan(status="no_head")
    heads = {b.sha for b in head_bundles(bundles)}
    if len(heads) > 1:
        return CompactionPlan(status="fork", head=head, heads_count=len(heads))
    deletes = compaction_deletes(bundles, head.sha)
    if not deletes:
        return CompactionPlan(status="already_compact", head=head, heads_count=1)
    return CompactionPlan(status="compact", head=head, heads_count=1, deletes=deletes)


def reaches_chain_limit(bundles: list[Bundle], max_chain: int) -> bool:
    """Whether one more delta would reach the auto-compaction threshold (spec §5, §8).

    The metric is the ref's delta count; max_chain <= 0 disables auto-compaction.
    """
    return max_chain > 0 and sum(1 for b in bundles if b.kind == "delta") + 1 >= max_chain


def head_refs(listing: dict[str, list[Bundle]]) -> dict[str, str]:
    """ref -> head sha for a bundle listing; the refs a client sees."""
    return {ref: head.sha for ref, bundles in sorted(listing.items()) if (head := pick_head(bundles))}


def format_shape(bundles: list[Bundle]) -> str:
    """`N full(s) + M delta(s)` — a chain's shape, as report lines spell it (spec §5, §7)."""
    fulls = sum(b.kind == "full" for b in bundles)
    deltas = len(bundles) - fulls
    return f"{fulls} full{'s' if fulls != 1 else ''} + {deltas} delta{'s' if deltas != 1 else ''}"
