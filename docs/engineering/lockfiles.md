# Backend lockfiles — regeneration, platform rule, rollback

Both backend lockfiles are **universal**: one lock per source spec that
resolves and installs on Linux (CI, Docker) **and** Windows (developer
workstations). Platform-specific packages carry environment markers
(`uvloop` and the `nvidia-*` CUDA family are `sys_platform`-gated;
`tzdata`/`colorama` arrive win32-marked), produced by the resolver rather
than by hand. Issue #567 (C15/E10) replaced the earlier Linux-only
pip-compile locks; the historical "Windows trap" is documented at the end.

## The four files

| File | Role |
|------|------|
| `backend/requirements.txt` | Production source spec (edited by humans/dependabot) |
| `backend/requirements-ci.txt` | CI source spec — excludes heavy packages stubbed by `conftest.py` |
| `backend/requirements-lock.txt` | **Generated** from `requirements.txt` — every entry `--hash=sha256`-pinned, cross-platform via markers |
| `backend/requirements-lock-ci.txt` | **Generated** from `requirements-ci.txt` — every entry `--hash=sha256`-pinned, cross-platform via markers |

Never edit a lockfile by hand. Edit the source spec, then regenerate.
The 100%-hashed invariant is asserted mechanically by
`backend/tests/test_issue258_build_contracts.py::test_ac19_lockfile_entries_all_hash_pinned`,
and the universal-marker invariant by the `TestUniversalLockfiles` tests in
`backend/tests/test_lockfile_install.py`.

## CI verification (the contract to stay green)

The Backend CI job (`.github/workflows/ci.yml`, repository root) verifies BOTH
lockfiles on every push by running the documented regeneration script itself
on ubuntu and asserting a fixed point:

```bash
bash scripts/update-lock.sh
git diff --exit-code -- backend/requirements-lock.txt backend/requirements-lock-ci.txt
```

This proves both that the committed locks are a regeneration fixed point and
that `scripts/update-lock.sh` executes past its POSIX prologue (the CRLF defect
class from #751, pinned by `.gitattributes`). A lockfile out of sync with its
source spec — or regenerated with a different procedure or uv — fails before
any test runs. CI pins `uv==0.12.15` and the update scripts install the same
version for byte-diff parity. CI installs from `requirements-lock-ci.txt` with
`--require-hashes` plus `requirements-dev.txt` on Linux; the scheduled nightly
full-parser tier installs the **shipped** `requirements-lock.txt` with
`--require-hashes` and layers dev/OTel tooling on top under a `pip freeze`
constraint from that shipped environment plus `pip check`. The root Dockerfile
installs `requirements-lock.txt` with `--require-hashes`; resolution
parseability on any host is asserted by `backend/tests/test_lockfile_install.py`.
A lock-only push also triggers docker-smoke because the docker-scope path
filter includes both `backend/requirements.txt` and
`backend/requirements-lock.txt`.

### Publisher digest identity (issue #801)

A fixed point is not proof of coverage: the pinned uv reads the existing lock
as preferences, so a regeneration can reproduce an entry that is MISSING a
wheel digest byte for byte. Two gates compare the hashes against the files
the publisher (PyPI) lists for the locked version:

- `python scripts/check_p05_lock_wheel_digests.py --online` runs in the same
  Verify lockfiles step, right after the byte diff. For every entry of both
  locks it requires the SHA-256 of every publisher wheel that CPython 3.11
  installs on a covered platform — Linux x86_64/aarch64 (CI, Docker),
  Windows x64 (`win_amd64`) and macOS (the native setup in
  `INSTALLATION.md`) — and rejects any lock hash that matches no published
  file, so a substituted digest fails even when the hash count is unchanged.
  An entry whose publisher lists neither a covered-platform wheel nor an
  sdist fails. In every mode, a lock line must be exactly
  `name[extras]==version [; marker] [--hash=sha256:<64 hex> ...] [# comment]`;
  trailing text after the pin, any other option, or a non-SHA-256 hash
  (pip also accepts sha384/sha512) fails as an entry the gate cannot check.
- `python scripts/check_p05_lock_wheel_digests.py` (no flag, offline) runs in
  the Quality contracts job against the committed publisher snapshot
  `scripts/p05_lock_wheel_digests.json` for the native `lancedb` wheels
  (a snapshot without a `lancedb` record, or with a digest that is not a
  SHA-256 hex string, fails). A
  relock that moves `lancedb` must refresh it in the same commit:
  `python scripts/check_p05_lock_wheel_digests.py --refresh`, then review the
  diff (the `--online` run re-verifies the snapshot against PyPI).

### Native lock install on Windows and macOS (issue #801)

The digest gates prove the lock NAMES the right files; they do not prove the
files install. The **Native lock install** job in `ci.yml` does, on the
non-Linux OSes this file and `backend/README.md` promise (Linux is already
covered by the Backend job, nightly and the Docker build smoke). It runs a
`windows-latest` (Windows x64) and a `macos-latest` (Apple silicon) leg,
armed by the `native_lock` paths filter of the Detect docker scope job
(`backend/requirements*.txt`, `scripts/update-lock.sh`,
`scripts/update-lock.ps1`, `scripts/p05_wheel_sources.py`,
`.github/workflows/ci.yml`), so it runs on every PR or push that touches a
lock, a source spec, an update script, the wheel-source check or the
workflow. Each leg, on
CPython 3.11:

1. creates a fresh venv per lock and installs it exactly as documented,
   `python -m pip install --require-hashes -r backend/requirements-lock-ci.txt`
   and `python -m pip install --require-hashes -r backend/requirements-lock.txt`
   (no `--only-binary`, no cache, no pip upgrade);
2. runs `pip check` in each venv;
3. imports `lancedb` and `pyarrow` in both venvs and round-trips a table
   (connect, create, count rows), so the native libraries load;
4. reads both installs' `pip --report` output
   (`scripts/p05_wheel_sources.py`) and fails if any package
   came from an sdist rather than a publisher wheel, except `langdetect`
   (pure Python; PyPI publishes no wheel for 1.0.9). A missing native wheel
   therefore fails the job instead of compiling on the runner.

What it does not cover: macOS on Intel (x86_64). `lancedb` 0.42.1 and
`argon2-cffi-bindings` 26.2.0 publish no macOS x86_64 wheel, so `macos-13`
is not in the matrix. On Apple silicon, the shipped lock's `opencv-python`
5.1.0.95 and `pikepdf` 10.18.3 publish only `macosx_15_0` wheels; on
macOS 14 or older, pip builds them from source. Some shipped-lock entries
also need Python 3.11.5 or newer (for example `soupsieve` 4.1.4 requires
`>=3.11.5`).

CI's own tool installs are `==`-pinned too: `backend/requirements-dev.txt`
pins every direct tool requirement with `==` at the version CI resolved (their
transitive dependencies are not locked or hash-pinned), and
`scripts/check_p05_ci_tool_pins.py` (Quality contracts) follows every
`pip install` and `-r` file in `.github/workflows/ci.yml` and fails on any
range or bare name. `scripts/check_p05_install_recipes.py` keeps the
documented recipes in `backend/README.md`, `INSTALLATION.md` and this file
from mixing a hash-pinned lock and unhashed requirements in one
`pip install`, and requires every `pip install -r` in `INSTALLATION.md` (the
native Windows/macOS/Linux setup) to install from a `requirements-lock*.txt`
(any other `-r` file fails, whatever its extension). Editables and
`--group`/`--requirements-from-script` values count as unhashed requirements.

## Regeneration procedure (any platform)

Universal locks resolve for all platforms at once, so regeneration no longer
requires Linux. Run from the repo root with uv (CI pins `uv==0.12.15`; the
update scripts install that version if uv is missing):

```bash
# Generate production lockfile (seeding -o with the existing lock keeps every
# pinned version; only markers and platform-conditional additions change)
uv pip compile --universal --generate-hashes --no-strip-extras --no-header \
    --python-version 3.11 backend/requirements.txt \
    -o backend/requirements-lock.txt

# Generate CI lockfile
uv pip compile --universal --generate-hashes --no-strip-extras --no-header \
    --python-version 3.11 backend/requirements-ci.txt \
    -o backend/requirements-lock-ci.txt
```

`scripts/update-lock.sh` (bash) and `scripts/update-lock.ps1` (PowerShell)
run the two commands for you. Version bumps do NOT ride along with unrelated
regenerations: uv prefers the pins already present in the output file unless
you pass `--upgrade` (or edit the source spec bounds, which is the intended
way to move a version).

### Historical note: the pre-#567 Windows trap

The locks were previously generated with `pip-compile` **on Linux only**:
pip-compile resolves for the platform it runs on and strips markers, so
Linux-only wheels (`uvloop`, the `nvidia-*` CUDA family via
`unstructured[all-docs] → unstructured-inference → cuda-toolkit`) were
pinned without `sys_platform` markers and win32-only transitives (`tzdata`)
were dropped entirely. A Windows `pip install --require-hashes` then failed
— twice, for two distinct reasons (uvloop source-build error; no win32
distribution for `nvidia-cufile`). Commit da0afc4 (#353) had to redo the
locks "on python 3.11/linux" for the same reason. The universal procedure
above closes that class: regenerate anywhere, install anywhere.

## Update procedure (bumping a dependency)

1. Edit the **source spec** (`backend/requirements.txt` or
   `backend/requirements-ci.txt`) — both files mirror each other's bounds
   (issue #404/#391), so check whether the sibling file needs the same edit.
2. Regenerate **both** lockfiles (procedure above); diff and justify every
   delta beyond the edit you intended (marker/format-only churn is expected
   when the procedure changes, not when a version moves).
3. Verify the regeneration is a fixed point. **During a deliberate relock**,
   snapshot the intended regenerated locks, run the script a second time, and
   compare against that snapshot — *not* against HEAD, which still holds the
   old locks and would show your intended changes as drift:
   ```bash
   cp backend/requirements-lock.txt backend/requirements-lock.txt.intended
   cp backend/requirements-lock-ci.txt backend/requirements-lock-ci.txt.intended
   bash scripts/update-lock.sh
   diff -u backend/requirements-lock.txt.intended backend/requirements-lock.txt
   diff -u backend/requirements-lock-ci.txt.intended backend/requirements-lock-ci.txt
   rm backend/requirements-lock.txt.intended backend/requirements-lock-ci.txt.intended
   ```
   (`git diff --exit-code` against HEAD is CI's check on the clean committed
   tree, not the relock procedure.) Then install and test from the locks:
   ```bash
   cd backend
   # Hash-checking applies to EVERY requirement in the command, so the lock
   # installs separately from the dev tooling (as CI does), whose direct
   # requirements are ==-pinned but carry no hashes.
   pip install --require-hashes -r requirements-lock-ci.txt
   pip install -r requirements-dev.txt
   pip install pytest-xdist==3.8.0
   pytest --tb=short -q tests/
   ```
4. Commit source spec + both lockfiles together in one commit (a lockfile
   without its source edit — or vice versa — is an inconsistent state that
   the CI byte-diff will reject).

## Rollback procedure

A bad lockfile change is reverted like any other git change — never
hand-edited back:

```bash
# Whole change (source spec + locks) — preferred
git revert <commit-that-bumped-the-dependency>

# Lockfiles only (e.g. a regeneration gone wrong, source spec is fine)
git checkout <last-known-good-sha> -- backend/requirements-lock.txt backend/requirements-lock-ci.txt
# then re-run the fixed-point verification from step 3 against the restored
# locks. Snapshot them first: HEAD still holds the bad locks, so comparing
# against HEAD would report the intended rollback as drift.
```

Because every entry is hash-pinned, `pip install -r requirements-lock*.txt`
after a rollback reproduces the exact previous dependency set — no resolver
surprises. Rolling back past the #567 change restores Linux-only locks and
re-breaks Windows installs (`uvloop` build failure, `nvidia-cufile`
resolution failure) — call that out if you revert it.
