# INSTALLATION.md documents Python 3.11.5 as the floor (#801 follow-up)

Follow-up to #801 (PR #1293), on the maintainer's decision.

## What changed

The shipped hash-pinned lockfile needs Python 3.11.5 or newer (for example
`soupsieve==4.1.4` requires `>=3.11.5`; see `docs/engineering/lockfiles.md`),
but `INSTALLATION.md` documented `>=3.11, <3.14`. The prerequisite table now
says `>=3.11.5, <3.14`, and the overview, the Windows "Install Python" step
and its expected version output say 3.11.5+.

- `scripts/check_installation_doc.py`: `PYTHON_TABLE_RE` accepts a
  patch-level floor (`>=3.11.5`). Before, a patch-level table cell did not
  match at all, so the runtime-contract check would have silently skipped
  the table instead of checking it.
- `backend/tests/test_operator_runbook_install.py`: the documented range
  must include 3.11.5 and exclude 3.11.4 (and still exclude 3.14).
- `backend/tests/test_operator_runbook_runtimes.py`: new
  `test_installation_validator_reads_a_patch_level_python_floor` pins the
  regex change (a `>=3.10.5` floor is still reported).

The runtime contract (`scripts/check_runtime_contract.py`, CI and Docker on
Python 3.11) is unchanged.
