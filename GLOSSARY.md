# Glossary

Terms for git-gcs's domain. Implementation-free by design — key layouts and algorithms live in
docs and issues, not here.

## Chain / bundles

**Full bundle** — a self-contained git bundle holding the entire history reachable from one tip.
A repository's history can be reconstructed from a full bundle alone.

**Delta bundle** (synonym: *link*) — a git bundle holding only the objects between its base and
its tip. Applying it requires the base's history to already be present.

**Base** — the tip whose history a delta bundle assumes to be present. A delta extends its base.

**Tip** — the commit a bundle's ref value points at.

**Head** — the tip clients see as a ref's current value. Exactly one per ref when healthy.

**Chain** — the ordered sequence root full bundle → delta → delta → … ending at a head. It
represents everything needed to reconstruct the ref's history.

**Chain root** — the full bundle at the start of a chain.

**Fork** — an unhealthy ref state with more than one head (e.g. two competing pushes).

**Gap** — an unhealthy ref state where a delta's base history is not provided by any chain.

**Unreachable object** (informal: *garbage*) — a stored bundle that lies on no head's chain.
Safe to delete; a health signal for `doctor`.

**Compaction** — rewriting a chain as a single full bundle, then discarding its links.

**Prerequisite** — git-bundle's own term: a commit that must exist locally before a bundle can be
verified or applied. A delta's prerequisite is its base.

## Existing concepts (pre-chain)

**Remote helper** — the `git-remote-gcs` executable git consults for `gcs://` remotes; speaks the
gitremote-helpers protocol on stdin/stdout.

**Ref lock** — a per-ref lock object in the bucket, acquired with generation-match preconditions
to serialize concurrent pushes.

**Protected ref** — a ref carrying a marker object; force pushes and deletions are refused
against it (a safeguard, not access control).

**Repo prefix** — the bucket-path prefix (e.g. `my-bucket/team/repo`) that scopes one repository
inside a shared bucket.
