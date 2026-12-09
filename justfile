# ragappv3 — local mirror of the CI gates (.github/workflows/ci.yml).
# Issue #567 / E10: contributors run the same commands CI runs, under one
# name, instead of reconstructing them from the workflow YAML.
#
# Prerequisites: Python 3.11, uv 0.12.15 (the version CI pins for the lock
# byte-diff gate), Node >= 22.22, and just.
# The devcontainer (.devcontainer/devcontainer.json) ships a known-good
# environment with all of them.
#
# `just ci` runs the backend + frontend + quality-contracts + SAST gates in
# CI's order. Not mirrored: the informational toolchain-graph *print* is
# covered by `just frontend-verify-toolchain`, and the conditional
# docker-smoke job (it builds the Docker image; run
# `docker build --tag ragappv3:local .` for the same check).

set shell := ["bash", "-cu"]

# Everything CI runs, in workflow order (workflow-only steps that need CI
# provisioning - the Backend 50-min step bound, the #566 outside-tree
# TypeScript + NODE_PATH, and the #742 Frontend-job venue step running the
# two issue-258 pytest nodes with a skip-fails gate - are noted here but
# only executable with the same provisioning).
ci: backend-verify-locks \
    backend-lint \
    backend-test \
    frontend-typecheck \
    frontend-typecheck-contracts \
    frontend-verify-toolchain \
    frontend-lint \
    frontend-test-api \
    frontend-test-a11y \
    frontend-test \
    frontend-coverage \
    frontend-build \
    frontend-build-subpath \
    frontend-build-subpath-derived \
    quality-contracts \
    sast

# Verify both lockfiles regenerate byte-identically with the universal
# procedure (same step as the CI Backend job). CI pins uv==0.12.15 and
# byte-compares its output, so local verification is only meaningful with
# the same uv minor — this recipe warns on a mismatch.
backend-verify-locks:
    #!/usr/bin/env bash
    set -euo pipefail
    case "$(uv --version 2>/dev/null)" in
      "uv 0.12."*) : ;;
      *) echo "WARNING: CI pins uv==0.12.15 for byte-diff parity; a different uv may produce spurious diffs." >&2 ;;
    esac
    for spec in requirements.txt:requirements-lock.txt requirements-ci.txt:requirements-lock-ci.txt; do
      src="backend/${spec%%:*}"
      lock="backend/${spec##*:}"
      tmp="$(mktemp)"
      cp "$lock" "$tmp"
      uv pip compile --universal --generate-hashes --no-strip-extras --no-header \
        --python-version 3.11 "$src" -o "$tmp"
      git diff --no-index --exit-code "$lock" "$tmp"
      rm -f "$tmp"
    done
    # Issue #801 AC2 (same step in CI): every lock hash set vs live PyPI.
    python scripts/check_p05_lock_wheel_digests.py --online

# Backend lint (CI: ruff check .)
backend-lint:
    cd backend && ruff check .

# Backend tests (CI invocation; REDIS_URL empty like the workflow env)
backend-test:
    cd backend && REDIS_URL="" python -m pytest --tb=short -v --timeout=300 --timeout-method=thread -rs -n auto --cov --cov-report=term-missing tests/

# Frontend type checks (CI: npm run typecheck / typecheck:contracts)
frontend-typecheck:
    cd frontend && npm run typecheck

frontend-typecheck-contracts:
    cd frontend && npm run typecheck:contracts

# Frontend toolchain graph (CI 'Verify frontend toolchain graph' step)
frontend-verify-toolchain:
    cd frontend && node --version && npm --version && npm ls vite vitest @vitejs/plugin-react jsdom && npm exec vite -- --version && npm exec vitest -- --version

# Frontend lint (CI: npm run lint, --max-warnings 0)
frontend-lint:
    cd frontend && npm run lint

# Frontend API smoke tests (CI 'API smoke tests' step)
frontend-test-api:
    cd frontend && npm test -- src/lib/api.test.ts src/lib/api.csrf.test.ts src/lib/api.sse.test.ts src/pages/WikiPage.sse.test.tsx src/stores/useAuthStore.api-base.test.ts

# Frontend accessibility smoke tests (CI: npm run test:a11y)
frontend-test-a11y:
    cd frontend && npm run test:a11y

# Frontend full test suite (CI: npm test)
frontend-test:
    cd frontend && npm test

# Frontend coverage gate (CI: npm run test:coverage)
frontend-coverage:
    cd frontend && npm run test:coverage

# Frontend build (CI: npm run build)
frontend-build:
    cd frontend && npm run build

# Subpath builds (CI 'Build subpath deployment' steps). MSYS_NO_PATHCONV=1
# neutralizes Git Bash's path rewriting of the leading-slash env values
# (issue #567); it is inert on Linux and in the devcontainer.
frontend-build-subpath:
    cd frontend && MSYS_NO_PATHCONV=1 VITE_APP_BASENAME=/knowledgevault VITE_API_URL=/knowledgevault/api npm run build

frontend-build-subpath-derived:
    cd frontend && MSYS_NO_PATHCONV=1 VITE_APP_BASENAME=/meridian npm run build

# Quality contracts job (all twenty-six scripts, CI order)
quality-contracts:
    python scripts/check_runtime_contract.py
    python scripts/check_config_contract.py
    python scripts/check_double_hold_routes.py
    python scripts/check_g06_setup_docs.py --check all
    python scripts/check_p01_email_docs.py
    python scripts/check_settings_consumers.py
    python scripts/check_g02_connection_result_type.py
    python scripts/check_batch_mock_seq.py
    python scripts/check_pr_scope_drift.py
    python scripts/check_sast_baseline.py
    python scripts/check_secretscan.py
    python scripts/check_test_collection_scope.py
    python scripts/check_a04_http500_detail_hygiene.py
    python scripts/check_b03_upload_migration_timeout.py
    python scripts/check_l05_raw_palette.py
    python scripts/check_l05_page_headers.py
    python scripts/check_l07_a11y_gate_wired.py
    python scripts/check_l09_skill_trigger_paths.py
    python scripts/check_l09_index_assets.py
    python scripts/check_l09_memory_response_fields.py
    python scripts/check_n05_draftclaim_nullable.py
    python scripts/check_p03_graceful_shutdown.py
    python scripts/check_p03_shutdown_envelope.py
    python scripts/check_p05_lock_wheel_digests.py
    python scripts/check_p05_ci_tool_pins.py
    python scripts/check_p05_install_recipes.py

# SAST job (CI installs backend/requirements-dev.txt first)
sast:
    python scripts/run_bandit.py

# Re-anchor the bandit baseline at the current tree and re-run the gate.
# Run AFTER all content edits are in the working tree and BEFORE committing:
#   1. --update-baseline regenerates the baseline from this exact tree
#   2. the gated scan must PASS (exit 0)
#   3. review the printed baseline diff and commit it together with the
#      edits that shifted lines. For genuine count GROWTH (new suppressions),
#      justify every ID in the PR; growth also needs
#      SAST_ALLOW_BASELINE_EXPANSION=1 on the check_sast_baseline run (see
#      backend/security/README.md).
sast-regate:
    python scripts/run_bandit.py --update-baseline
    python scripts/run_bandit.py
    git --no-pager diff --stat -- backend/security/bandit-baseline.json
