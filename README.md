# git-gcs

[![PyPI version](https://img.shields.io/pypi/v/git-gcs)](https://pypi.org/project/git-gcs/)
[![License](https://img.shields.io/github/license/jwbargsten/git-gcs)](https://github.com/jwbargsten/git-gcs/blob/main/LICENSE)
[![Python 3.12+](https://img.shields.io/pypi/pyversions/git-gcs)](https://pypi.org/project/git-gcs/)

Use Google Cloud Storage as a Git remote. This is a GCP equivalent of [awslabs/git-remote-s3](https://github.com/awslabs/git-remote-s3).

It provides a [git remote helper](https://git-scm.com/docs/gitremote-helpers) that lets you use a GCS bucket as a serverless Git server — no VMs, no Secure Source Manager, just a bucket.

📦 **PyPI:** https://pypi.org/project/git-gcs/
💻 **GitHub:** https://github.com/jwbargsten/git-gcs

This is a fork of [Vicguin65/git-remote-gcs](https://github.com/Vicguin65/git-remote-gcs), published on PyPI as
`git-gcs`. The commands are still `git-remote-gcs` and `git-gcs`, and remotes still use `gcs://`.

## Installation

### macOS / Linux

```bash
pip install git-gcs
```

That's it. `pip` installs the `git-remote-gcs` script to a directory that's typically already on your PATH (e.g. `/usr/local/bin` or `~/.local/bin`).

Verify it works:

```bash
which git-remote-gcs
```

If `which` returns nothing, add your Python scripts directory to your PATH. Find it with:

```bash
python3 -m site --user-base
```

Then add `<that-path>/bin` to your shell profile:

```bash
# For zsh (default on macOS)
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
source ~/.zshrc

# For bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

### Windows

```powershell
pip install git-gcs
```

**Important:** Git on Windows uses its own shell and cannot find Python scripts on the normal PATH. You need to copy the executable into Git's directory. Run this from an **Administrator** PowerShell:

```powershell
copy C:\Users\%USERNAME%\AppData\Roaming\Python\Python313\Scripts\git-remote-gcs.exe "C:\Program Files\Git\mingw64\libexec\git-core\git-remote-gcs.exe"
```

> **Note:** Your Python version folder (e.g. `Python313`) may differ. Find the exact path with:
>
> ```powershell
> where.exe git-remote-gcs.exe
> ```
>
> If that returns nothing, check `python -c "import sysconfig; print(sysconfig.get_path('scripts', 'nt_user'))"`

Verify it works:

```powershell
git-remote-gcs
# Should print: Usage: git-remote-gcs <remote-name> <url>
```

### Install from source

```bash
git clone https://github.com/jwbargsten/git-gcs.git
cd git-gcs
pip install .
```

On Windows, also run the copy step above after installing.

## Prerequisites

1. **git >= 2.40** — the remote helper needs the bundle semantics of a recent git. Check with `git --version`.

2. **Google Cloud SDK** — install from https://cloud.google.com/sdk/docs/install-sdk

3. **Authentication** — run once per machine:

```bash
gcloud auth application-default login
```

Other auth methods also work: service account keys via `GOOGLE_APPLICATION_CREDENTIALS`, Workload Identity (GKE), or attached service accounts (Compute Engine, Cloud Shell).

4. **A GCS bucket** (or create one):

```bash
gcloud storage buckets create gs://my-git-bucket --location=us-west1
```

5. **IAM permissions** on the bucket. Minimum required:
   - `storage.objects.create`
   - `storage.objects.get`
   - `storage.objects.delete`
   - `storage.objects.list`

   The simplest way is the **Storage Object Admin** role on the bucket:

```bash
gcloud storage buckets add-iam-policy-binding gs://my-git-bucket \
  --member="user:you@example.com" \
  --role="roles/storage.objectAdmin"
```

## Quick Start

### Create a new repo

```bash
mkdir my-repo
cd my-repo
git init
git remote add origin gcs://my-git-bucket/my-repo

echo "Hello" > hello.txt
git add -A
git commit -m "initial commit"
git branch -M main
git push --set-upstream origin main
```

### Clone a repo

```bash
git clone gcs://my-git-bucket/my-repo my-repo-clone
```

### Branches

```bash
cd my-repo
git checkout -b feature-branch
touch new_file.txt
git add -A
git commit -m "new feature"
git push origin feature-branch
```

## Upgrading from 0.1.x

0.2.0 stores each ref as a **chain** — one full bundle plus incremental delta bundles — instead of
one full bundle per ref. Upgrade every machine that pushes to a repo (`pip install -U git-gcs`;
git >= 2.40 required). Repos written by 0.1.x read fine with 0.2.0 — no conversion step exists or
is needed. A ref becomes unreadable to old (<= 0.1.3) clients once it gains its first delta, i.e.
after the first 0.2.0 fast-forward push. To keep a ref old-client-readable, force-push it or run
`git-gcs compact` from a 0.2.0 client — both rewrite it as a single full bundle.

## Team Setup

To give a colleague access:

**1. Grant them IAM access to the bucket:**

```bash
gcloud storage buckets add-iam-policy-binding gs://my-git-bucket \
  --member="user:colleague@example.com" \
  --role="roles/storage.objectAdmin"
```

Or grant access to a Google Group:

```bash
gcloud storage buckets add-iam-policy-binding gs://my-git-bucket \
  --member="group:devs@example.com" \
  --role="roles/storage.objectAdmin"
```

For read-only access (clone and pull only), use `roles/storage.objectViewer` instead.

**2. They install on their machine:**

```bash
pip install git-gcs
gcloud auth application-default login
git clone gcs://my-git-bucket/my-repo
```

On Windows, they also need to run the copy step from the [Windows installation section](#windows).

## Access Control

Access is controlled entirely through GCS IAM. You can scope permissions per-repo using bucket prefixes and IAM conditions:

```bash
gcloud storage buckets add-iam-policy-binding gs://my-git-bucket \
  --member="user:dev@example.com" \
  --role="roles/storage.objectAdmin" \
  --condition="expression=resource.name.startsWith('projects/_/buckets/my-git-bucket/objects/my-repo/'),title=my-repo-access"
```

Multiple repos can share the same bucket with different prefixes:

```
gcs://my-git-bucket/repo-a
gcs://my-git-bucket/repo-b
gcs://my-git-bucket/team/project-c
```

## Data Encryption

GCS encrypts all data at rest by default with Google-managed keys. For additional control, use [Customer-Managed Encryption Keys (CMEK)](https://cloud.google.com/storage/docs/encryption/customer-managed-keys):

```bash
gcloud storage buckets update gs://my-git-bucket \
  --default-encryption-key=projects/PROJECT/locations/LOCATION/keyRings/RING/cryptoKeys/KEY
```

## Concurrent Push Protection

`git-remote-gcs` uses GCS [generation-match preconditions](https://cloud.google.com/storage/docs/request-preconditions) to implement per-reference locking, preventing concurrent pushes to the same branch.

If a lock acquisition fails:

```
error refs/heads/main "failed to acquire ref lock at my-repo/refs/heads/main/LOCK.lock.
Another client may be pushing. If this persists beyond 60s,
run git-gcs doctor gcs://my-git-bucket/my-repo --clear-locks --lock-ttl 60"
```

Lock age is taken from the GCS object creation time. If a push takes longer than the TTL, another client may
take over the lock; the push then fails with `lock expired during upload` and leaves the old bundle in place
(see `git-gcs doctor`). Raise the TTL for large repositories.

Delta chains make fast-forward pushes upload only a small bundle, but the lock discipline is unchanged:
every push still classifies, uploads and deletes under the per-ref lock.

Configure the lock TTL via environment variable:

```bash
export GIT_REMOTE_GCS_LOCK_TTL=120  # seconds, default is 60
```

## Managing the Remote

### Doctor — diagnose and fix issues

`doctor` reads one listing of the bucket — no bundle downloads — and reports each ref's chain:

```
  refs/heads/main -> abc123def456 [chain: 1 full + 3 deltas] [PROTECTED]
```

Each ref is classified into one of five health states:

- **healthy** — one head, chain complete from a root full
- **redundant full** — a full of the head plus old links (mid-compaction leftover)
- **fork** — two or more heads (e.g. after a lost lock); clients see the newest one
- **gap** — a delta whose base nothing provides; fetch fails mid-walk
- **garbage** — bundles on no head's chain; invisible to clients

```bash
git-gcs doctor gcs://my-git-bucket/my-repo
git-gcs doctor gcs://my-git-bucket/my-repo --repair                     # repair each ref to one healthy minimal chain
git-gcs doctor gcs://my-git-bucket/my-repo --deep                       # also cross-check bundle headers against their keys (one range-read per object)
git-gcs doctor gcs://my-git-bucket/my-repo --clear-locks --lock-ttl 30  # remove locks older than 30s (defaults to GIT_REMOTE_GCS_LOCK_TTL or 60)
```

`--repair` keeps the fork winner's chain and deletes loser chains, garbage and broken sub-chains.
A ref whose head is unreachable through a gap stays broken until the next push self-heals it.

### Protect/unprotect branches

```bash
git-gcs protect gcs://my-git-bucket/my-repo main
git-gcs unprotect gcs://my-git-bucket/my-repo main
```

Protected branches cannot be force-pushed to or deleted through `git-remote-gcs` and `git-gcs`.

> **Note:** protection is a safeguard against accidents, not access control. It is a marker object that the
> client checks. Anyone with write access to the bucket (e.g. `roles/storage.objectAdmin`) can remove the marker
> or overwrite bundles directly. For enforced protection, restrict write access with IAM conditions or use
> [object holds / retention](https://cloud.google.com/storage/docs/object-holds).

### Delete a remote branch

```bash
git-gcs delete-branch gcs://my-git-bucket/my-repo -b old-feature
```

### Compact bundle chains

```bash
git-gcs compact gcs://my-git-bucket/my-repo --dry-run   # report what would collapse, change nothing
git-gcs compact gcs://my-git-bucket/my-repo             # collapse each ref's chain into one full bundle
```

`compact` never moves a head. Run it from a clone that has the refs you want to compact. It is safe on
protected branches (protection guards force pushes and deletes only), idempotent, and a re-run finishes
an interrupted compaction.

## Under the Hood

### How it works

Each ref is stored as a **chain** of git bundles: a full bundle at the root, incremental delta
bundles on top of it. A fast-forward push uploads only the new commits as a delta instead of the
full history every time. Chains only grow between compactions — compaction shrinks them back to a
single full (see below).

**Push:**

1. Validate the refspec, then resolve and pin the pushed tip with a temporary ref
   (`refs/gcs-temp/push-<uuid>`) so the bundle always matches the SHA in its key
2. Read the ref's bundles (reads need no lock) and build a full bundle up front when one is already
   known to be needed: a force push, a new branch, or a fast-forward that would reach the
   auto-compaction threshold. Deltas need the confirmed head and are tiny, so they are bundled
   under the lock
3. Acquire the per-ref lock using GCS generation-match preconditions
4. Re-read the remote state under the lock and classify the push:
   - **no-op** — the head already equals the pushed tip; upload nothing
   - **delta append** — fast-forward: bundle `<head>..<tip>` and upload it as `<head>-<tip>.bundle`;
     nothing is deleted
   - **full reset** — force push or new branch: upload a fresh `<tip>.bundle`, then delete the old
     chain's objects (upload-then-delete, so a crash leaves garbage, never a broken chain)
   - **self-heal** — a broken chain is classified as a full reset: the fresh full replaces it
   - **non-fast-forward** — a diverged push without `--force` fails with
     `non-fast-forward update, use --force to override`
5. Upload, then re-check the lock (an overrun TTL fails with `lock expired during upload` and keeps
   the old bundles); deletes for resets happen only while the lock is still held
6. Set `<prefix>/HEAD` on the first push, release the lock, delete the temp ref

**Fetch:**

1. List all objects under `<prefix>/refs/` once per fetch batch to discover refs and their chains
2. Fast path: the requested head is already present locally (`git cat-file -e`) — zero downloads
3. Prefer a full of the head when one exists (fresh after compaction): one download replaces the
   whole chain walk
4. Otherwise walk the chain from its root full through the delta links, skipping links whose tips
   are already present locally (history shared with other fetched branches is skipped for free)
5. Download the needed links oldest-to-newest and apply them strictly in order with
   `git bundle verify` and `git bundle unbundle`
6. A failed download or verify mid-chain is a broken chain:
   `chain for <ref> is broken at <sha>; run git-gcs doctor <uri>` — a force push from any
   up-to-date client also heals it

**List:**

1. Scan `<prefix>/refs/` for `.bundle` objects (full and delta key shapes)
2. A ref's head is structural: the tip that no delta on that ref uses as a base — no timestamps
   involved
3. Read `<prefix>/HEAD` for the default branch

### Storage layout

```
gs://my-git-bucket/my-repo/
├── HEAD                                            # default branch ref (unchanged)
├── refs/
│   ├── heads/
│   │   ├── main/
│   │   │   ├── abc123...def.bundle                # chain root: full bundle (tip = base of first delta)
│   │   │   ├── abc123...def-456abc...789.bundle   # delta link: base-tip
│   │   │   ├── 456abc...789-999ddd...111.bundle   # delta link
│   │   │   ├── LOCK.lock                          # per-ref push lock (unchanged)
│   │   │   └── PROTECTED                          # protection marker (unchanged)
│   │   └── feature/
│   │       └── 789abc...012.bundle                # a short chain: one full
│   └── tags/
│       └── v1.0/
│           └── 345def...678.bundle
```

### Compaction

Compaction rewrites a ref's chain as a single full bundle of its head without moving the head:
upload the full, then delete the links (upload-then-delete, crash-safe, a re-run finishes the job).

It runs automatically when a fast-forward push would take the ref's delta count to
`GIT_REMOTE_GCS_MAX_CHAIN` (default `20`; `0` disables it): the push speculatively builds the full
before taking the lock, and under the lock it becomes the compaction instead of appending another
delta. Clone fan-out is bounded at `MAX_CHAIN + 1` downloads per ref. To compact on demand,
run `git-gcs compact gcs://my-git-bucket/my-repo [--dry-run]` from a clone that has the refs.

### Debugging

```bash
# Verbose output (logs to stderr)
GIT_REMOTE_GCS_VERBOSE=1 git push origin main
git-gcs -v doctor gcs://my-git-bucket/my-repo

# Or use git's verbosity flag
git push -v origin main
```

## Platform Compatibility

|               | macOS                                   | Linux          | Windows                  |
| ------------- | --------------------------------------- | -------------- | ------------------------ |
| `pip install` | Works directly                          | Works directly | Requires extra copy step |
| Auth          | `gcloud auth application-default login` | Same           | Same                     |
| GUI clients   | Terminal-based Git only                 | Same           | Same                     |

> **Note:** GUI clients like GitHub Desktop do not support custom remote helpers. Use the command line for push/pull/clone, then open the repo in your GUI for commits, diffs, and branch management. VS Code's built-in Git panel may work directly.

## Comparison with Alternatives

| Feature         | git-remote-gcs    | Secure Source Manager | GitHub + Cloud Build | Gitea on VM  |
| --------------- | ----------------- | --------------------- | -------------------- | ------------ |
| Cost            | ~$0 (GCS storage) | $1,000/mo             | Free (public)        | Free tier VM |
| Managed         | Yes (GCS)         | Yes                   | Yes                  | No           |
| IAM integration | Native GCP IAM    | Native GCP IAM        | Separate             | None         |
| Setup time      | Minutes           | Minutes               | Minutes              | 30+ min      |
| UI / PRs        | No                | Yes                   | Yes                  | Yes          |
| Serverless      | Yes               | Yes                   | N/A                  | No           |

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python >= 3.12.

```bash
make sync       # install dependencies
make fmt        # ruff format + ruff check --fix
make lint       # ruff check + ruff format --check
make typecheck  # basedpyright typecheck
make test       # pytest, integration tests are skipped
make dist       # lint, typecheck, test, build, and packaging checks
```

Integration tests run real `git push`/`git clone` against
[fake-gcs-server](https://github.com/fsouza/fake-gcs-server) (`brew install fake-gcs-server`):

```bash
make fake-gcs           # in a separate terminal
make test-integration
```

The same suite also runs against a real GCS scratch bucket (`git-gcs-test-scratch`, pre-provisioned
and never created by the tests; set `GIT_GCS_TEST_BUCKET` / `GIT_GCS_TEST_PROJECT` to target your own):

```bash
make test-real-gcs      # needs Application Default Credentials
make test-all           # unit + fake GCS + real GCS in one go
```

Versions come from git tags (setuptools_scm). To publish a release to PyPI (needs twine credentials):

```bash
make check-dist         # manifest, wheel contents and metadata checks (also run by make dist)
./release.sh v0.2.0     # on a clean, pushed main: tags, builds, asks, pushes the tag, uploads
```

## Contributing

Contributions are welcome! Please open an issue or submit a pull request on [GitHub](https://github.com/jwbargsten/git-gcs).

## Inspired By

- [awslabs/git-remote-s3](https://github.com/awslabs/git-remote-s3) — the S3 equivalent this project is modeled after
- [bgahagan/git-remote-s3](https://github.com/bgahagan/git-remote-s3) — the original S3 remote helper

## License

[Apache-2.0](LICENSE)
