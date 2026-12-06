# ci(deps): lock hashes checked against publisher wheel identities; CI tool installs ==-pinned; install recipes split (#801)

## What changed

- **Publisher digest identity (AC1)**: new `scripts/check_p05_lock_wheel_digests.py`
  compares each lock entry's `--hash` set with the files PyPI lists for the
  locked version. Every wheel CPython 3.11 installs on a covered platform
  (Linux x86_64/aarch64, Windows `win_amd64`, macOS) must have its SHA-256
  in the lock, and every lock hash must match a published file, so a
  substituted digest fails even when the hash count is unchanged. An entry
  whose publisher lists neither a covered wheel nor an sdist fails. With no
  flag the check runs offline in the Quality contracts job against the
  committed publisher snapshot `scripts/p05_lock_wheel_digests.json`
  (`lancedb==0.42.1`: five files, including the `win_amd64` wheel, all
  present in both locks). `--refresh` regenerates the snapshot after a relock
  that moves `lancedb`. A lock line that is not blank, a comment, an option
  or exactly `name[extras]==version [; marker] [--hash=sha256:<64 hex> ...]
  [# comment]` (trailing text, another option or a sha384/sha512 hash all
  count) fails in every mode
  (`FAIL: <lock> has an entry the gate cannot check: <line>`) instead of
  being skipped. `--root DIR` selects the checkout the gate reads: the
  default locks and the snapshot (both for the comparison and for
  `--refresh`) come from it, and a relative `--lock PATH` resolves against
  it. A missing or undecodable lock, or a missing or malformed snapshot, is
  one `FAIL:` line with exit 1, not a traceback; a snapshot digest that is
  not SHA-256 hex is malformed in every mode, and the offline and `--online`
  comparisons also fail on a snapshot without a `lancedb` record
  (`--refresh` rebuilds it). Exit 2 means PyPI was
  unreachable after three attempts (network errors and truncated HTTP
  responses alike).
- **Live check in Verify lockfiles (AC2)**: the Backend job's "Verify lockfiles
  (universal regeneration via scripts/update-lock.sh)" step now also runs
  `python scripts/check_p05_lock_wheel_digests.py --online`. This compares
  every entry of both locks (one PyPI lookup per locked package version;
  about seven seconds locally) with
  live PyPI metadata and checks that the snapshot still matches PyPI. On
  success it prints `OK: every entry of <locks> carries every
  covered-platform publisher digest and only digests the publisher lists
  (live PyPI)`. The
  pinned uv 0.12.15 reads the existing lock as preferences. A local replay
  confirmed that regenerating a lock that is missing the `lancedb`
  `win_amd64` digest gives an identical file, so the byte diff passes. The
  new line then fails the step and names the missing wheel.
- **CI tool pins (AC3)**: `backend/requirements-dev.txt` pins every DIRECT tool
  requirement with `==` at the version the latest master Backend job
  installed (ruff 0.17.6, pytest 9.2.0 (newly listed; before this it arrived
  only through the plugins), pytest-cov 7.1.0, pytest-asyncio 1.5.0, requests 2.34.2, which matches
  the shipped lock, pytest-timeout 2.4.0, bandit 1.9.4, pytest-randomly
  5.1.0). The Backend job installs `pytest-xdist==3.8.0`. New
  `scripts/check_p05_ci_tool_pins.py` (Quality contracts) reads every
  `pip install` in `ci.yml`, including `pip -q install`, `python -m pip`,
  `python -mpip`, `uv pip` and `bash -c "..."` forms. pip general options
  that take a value (the full pip 24.0/26.3 list, including `--local-log`,
  `--resume-retries` and `--default-timeout`) and every value-taking
  `pip install` option (pip 24.0, 25.0.1, 25.3 and 26.3, such as `--src`,
  `--abi` and `-C`) are skipped with their value; `--group` and
  `--requirements-from-script` fail as unprovable.
  It follows each `-r FILE`, `-rFILE` and `--requirement=FILE` from the
  step's working-directory (step, job or workflow `defaults`), including
  nested `-r` lines, and fails on any range, bare name, editable or missing
  file. A missing or undecodable `ci.yml` or requirements file, or a
  `jobs`/job/`steps`/step/`run`/`working-directory` of the wrong YAML
  shape, is one `FAIL:` line with exit 1. Scope limit: only the direct requirements are pinned. Their
  transitive dependencies (pluggy, coverage, execnet, ...) are neither
  locked nor hash-pinned, so the tool environment is pinned at the top
  level, not fully reproducible.
- **Install recipes (AC4)**: `backend/README.md`'s CI recipe is split into two
  commands. Before, it installed the hash-pinned CI lock and the unhashed dev
  requirements in one `pip install`, and pip aborts that command in
  hash-checking mode. New `scripts/check_p05_install_recipes.py` (Quality
  contracts) fails if `backend/README.md`, `docs/engineering/lockfiles.md` or
  `INSTALLATION.md` mixes a `requirements-lock*.txt` with unhashed
  requirements (another `-r` file, an inline package, an editable, or a
  `--group`/`--requirements-from-script` value) in one `pip install`.
  Values of the other value-taking `pip install` options are skipped.
- **Native setup guide uses the lock**: `INSTALLATION.md`'s backend setup,
  "Module not found" troubleshooting and scripted install now run
  `pip install --require-hashes -r requirements-lock.txt` (previously the
  unlocked `requirements.txt`). The install-recipes gate fails if
  `INSTALLATION.md` installs from any `-r` file that is not a
  `requirements-lock*.txt`, whatever its extension.
- **Native lock install on Windows and macOS**: new CI job "Native lock
  install" (`windows-latest` + `macos-latest`). It is armed by a new
  `native_lock` output of the Detect docker scope paths filter
  (`backend/requirements*.txt`, `scripts/update-lock.sh`,
  `scripts/update-lock.ps1`, `scripts/p05_wheel_sources.py`,
  `.github/workflows/ci.yml`). Each leg installs BOTH documented locks, each
  in a fresh Python 3.11 venv with `pip install --require-hashes`, then runs
  `pip check`, a `lancedb`/`pyarrow` table round-trip and an install-report
  check (`scripts/p05_wheel_sources.py`) that fails on any sdist install
  except the wheel-less `langdetect`.
  Before this, no CI job installed the locks on Windows or macOS. Pinned by
  `backend/tests/test_p05_native_lock_install_job.py`. macOS on Intel is not
  covered: `lancedb` 0.42.1 and `argon2-cffi-bindings` 26.2.0 publish no
  macOS x86_64 wheel.
- The CI job inventories (`AGENTS.md`, `CONTRIBUTING.md`,
  `docs/engineering/conventions.md`, `docs/engineering/testing.md`) list the
  new job. The `running-tests`, `contributing` and `ci-fix-monitor` skills
  say only the test (and required) jobs are Ubuntu-only and name the
  Native lock install job as the Windows/macOS exception.
- The contract-script inventories now list the three new scripts:
  `docs/engineering/conventions.md`, `docs/engineering/testing.md` (both
  enforced by `check_runtime_contract.py`), `AGENTS.md`, the `justfile`
  `quality-contracts` recipe, `CONTRIBUTING.md` and the
  `ci-compatibility-audit` skill. `docs/engineering/lockfiles.md` documents
  the gates and the refresh step.

## Why

Before this change, a lock entry's hash count was the only proxy for
platform coverage, and CI's own tooling floated within ranges. A missing or
swapped wheel digest could pass every gate. A tool release could also change
what CI checks between two runs of the same commit. This PR closes that
for the direct tools; their transitive dependencies can still move.

## Operator impact

None at runtime. When a relock moves `lancedb`, also run
`python scripts/check_p05_lock_wheel_digests.py --refresh` and commit the
updated snapshot. Bump the direct dev tool pins on purpose; they no longer
drift (their transitive dependencies still can).
