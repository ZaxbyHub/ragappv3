# KnowledgeVault Admin Guide

Administrative tasks for maintaining KnowledgeVault.

---

## Table of Contents

1. [Backups](#backups)
2. [Data Locations](#data-locations)
3. [Updates](#updates)
4. [Health Checks](#health-checks)
5. [Logs](#logs)
6. [Performance Tuning](#performance-tuning)
7. [Evaluation](#evaluation)
8. [Security](#security)
9. [Troubleshooting](#troubleshooting)

---

## Backups

### What to Back Up

KnowledgeVault stores data in the following locations:

| Component | Location | Backup Priority |
|-----------|----------|-----------------|
| SQLite Database | `{DATA_DIR}/app.db` | Critical |
| Vector Database | `{DATA_DIR}/lancedb/` | Critical |
| Documents | `{DATA_DIR}/documents/` | High |
| Configuration | `.env` file | High |
| Logs | stdout (captured by Docker — see "Log Files") | Low |

### Automated Backup Script

For an online consistent backup, use the [backup-set procedure](operations.md#scheduled-backups). The following cold-copy alternatives stop the Compose stack while copying data.

**backup.sh (Linux/Mac):**
```bash
#!/usr/bin/env bash
set -euo pipefail
umask 077

# Run from the Compose project directory.
PROJECT_DIR=$(pwd -P)
BACKUP_DIR="${BACKUP_DIR:-/backups/knowledgevault}"
mkdir -p -- "$BACKUP_DIR"
BACKUP_DIR=$(cd -- "$BACKUP_DIR" && pwd -P)
DATA_DIR=$(docker compose config --format json | python3 -c '
import json
import sys
mounts = json.load(sys.stdin)["services"]["knowledgevault"]["volumes"]
print(next(mount["source"] for mount in mounts if mount["target"] == "/app/data"))
')
DATA_DIR=$(cd -- "$DATA_DIR" && pwd -P)
case "$BACKUP_DIR/" in
  "$DATA_DIR/"*) echo "BACKUP_DIR must be outside the application data directory" >&2; exit 1 ;;
esac

stage=$(mktemp -d "$BACKUP_DIR/knowledgevault_backup_$(date +%Y%m%d_%H%M%S).XXXXXX")
BACKUP_NAME=${stage##*/}
partial="$stage.tar.gz.partial"
cleanup() {
    result=$?
    trap - EXIT
    rm -f -- "$partial" || result=1
    rm -rf -- "$stage" || result=1
    cd -- "$PROJECT_DIR"
    docker compose --project-directory "$PROJECT_DIR" up -d || result=1
    exit "$result"
}
trap cleanup EXIT

docker compose stop
cp -a -- "$DATA_DIR" "$stage/data"
if [ -f .env ]; then cp -- .env "$stage/.env"; fi

cd -- "$BACKUP_DIR"
tar -czf "$partial" "$BACKUP_NAME"
mv -- "$partial" "${BACKUP_NAME}.tar.gz"
rm -rf -- "$stage"
echo "Backup complete: ${BACKUP_NAME}.tar.gz"
cd -- "$PROJECT_DIR"
docker compose up -d
trap - EXIT

# Keep this archive and the six newest previous backups.
python3 - "$BACKUP_DIR" "${BACKUP_NAME}.tar.gz" <<'PY'
import re
import sys
from pathlib import Path

directory, newest = Path(sys.argv[1]), sys.argv[2]
backup_name = re.compile(r"knowledgevault_backup_[0-9]{8}_[0-9]{6}(?:\.[A-Za-z0-9]{6})?\.tar\.gz")
previous = sorted(
    (path for path in directory.iterdir()
     if path.name != newest and backup_name.fullmatch(path.name)
     and not path.is_symlink() and path.is_file()),
    key=lambda path: (path.stat().st_mtime_ns, path.name),
    reverse=True,
)
for old_backup in previous[6:]:
    old_backup.unlink()
PY
```

**backup.ps1 (Windows):**
```powershell
# Configuration
$BackupDir = "C:\Backups\KnowledgeVault"
$DataDir = "C:\KnowledgeVault\data"
$Date = Get-Date -Format "yyyyMMdd_HHmmss"
$BackupName = "knowledgevault_backup_$Date"

# Create backup directory
New-Item -ItemType Directory -Force -Path "$BackupDir\$BackupName"

# Stop containers
docker compose down

# Copy data (run from project root where .env is located)
Copy-Item -Recurse -Path $DataDir -Destination "$BackupDir\$BackupName\data"
Copy-Item -Path ".\.env" -Destination "$BackupDir\$BackupName\"

# Create archive
Compress-Archive -Path "$BackupDir\$BackupName" -DestinationPath "$BackupDir\$BackupName.zip"
Remove-Item -Recurse -Path "$BackupDir\$BackupName"

# Restart containers
docker compose up -d

# Keep only last 7 backups
Get-ChildItem -Path $BackupDir -Filter "*.zip" | Sort-Object LastWriteTime -Descending | Select-Object -Skip 7 | Remove-Item

Write-Host "Backup complete: $BackupName.zip"
```

### Schedule Backups

**Linux (cron):**
```bash
# Edit crontab
crontab -e

# Add a daily backup at 2 AM. Replace both paths with your own.
0 2 * * * cd "/path/to/compose-project" && "/path/to/backup.sh"
```

**Windows (Task Scheduler):**
1. Open Task Scheduler
2. Create Basic Task
3. Set trigger to Daily
4. Set action to Start a Program
5. Program: `powershell.exe`
6. Arguments: `-File "C:\path\to\backup.ps1"`
7. Set **Start in** to the Compose project directory, such as `C:\KnowledgeVault`.

### Restore from Backup

Preferred (issue #518 backup sets): verify and restore a consistent set —
every manifest digest is verified and the tagged LanceDB generations are
checked out; any mismatch aborts with `RestoreError`.

```bash
# Stop the stack first
docker compose down
# Restore + verify into your data dir
python scripts/restore.py "${BACKUP_DIR}/${BACKUP_NAME}" --dest "${DATA_DIR}"
```

1. Stop KnowledgeVault:
   ```bash
   docker compose down
   ```

2. Extract backup:
   ```bash
   # Linux/Mac
   tar -xzf knowledgevault_backup_20240101_120000.tar.gz
   
   # Windows
   Expand-Archive -Path "knowledgevault_backup_20240101_120000.zip"
   ```

3. Restore data on Linux or macOS from the project root. Move any existing
   Compose host data directory aside first, then set `BACKUP_PATH` to the
   extracted backup directory and `DATA_DIR` to the Compose host data path.
   The destination must be empty before copying data and any saved `.env`:
   ```bash
   (
     set -eu
     BACKUP_PATH="/path/to/extracted/knowledgevault_backup_..."
     DATA_DIR="./data"  # Replace with HOST_DATA_DIR if configured.
     mkdir -p -- "$DATA_DIR"
     python3 - "$DATA_DIR" <<'PY'
   import os
   import sys

   with os.scandir(sys.argv[1]) as entries:
       if next(entries, None) is not None:
           raise SystemExit("Restore destination must be empty; move existing data aside first")
   PY
     cp -a -- "$BACKUP_PATH/data/." "$DATA_DIR/"
     if [ -f "$BACKUP_PATH/.env" ]; then cp -- "$BACKUP_PATH/.env" ./.env; fi
   )
   ```

4. Start KnowledgeVault:
   ```bash
   docker compose up -d
   ```

---

## Data Locations

### Default Directory Structure

```
./data/
├── uploads/                  # [LEGACY] Flat uploads directory (deprecated, auto-migrated)
├── vaults/                   # Vault-specific directories
│   ├── 1/                    # Vault 1 (first vault)
│   │   └── uploads/          # Uploads for vault 1
│   ├── 2/                    # Vault 2
│   │   └── uploads/          # Uploads for vault 2
│   └── ...                   # Additional vaults
├── documents/                # Legacy documents directory (kept for compatibility)
├── library/                  # Library files
├── processing/               # Temporary processing
├── lancedb/                  # Vector database
│   └── chunks.lance/
│       ├── data/
│       └── _transactions/
├── app.db                    # SQLite database
└── ...                       # (no logs/ dir — see "Log Files" below)
```

**Note:** The system now stores uploads in vault-specific directories under the data directory (`./data/vaults/{vault_id}/uploads/` host-side; `/app/data/vaults/...` inside the container). On first startup, the system automatically migrates files from the legacy flat `uploads/` directory to the appropriate vault-specific directories. Files are renamed with `.migrated` suffix to create a safe backup. If a file cannot be associated with a specific vault, the migration logs a warning and skips the file — vault_id must always be explicit.

### Changing Data Location

1. Stop KnowledgeVault:
   ```bash
   docker compose down
   ```

2. Move existing data (optional):
   ```bash
   mv /old/data/path /new/data/path
   ```

3. Update `.env`:
   ```bash
   HOST_DATA_DIR=/new/data/path
   ```

4. Start KnowledgeVault:
   ```bash
   docker compose up -d
   ```

### Disk Space Monitoring

Monitor disk usage:

```bash
# Check overall usage
df -h

# Check KnowledgeVault data usage
du -sh ./data/*

# Find largest files
find ./data -type f -exec ls -lh {} \; | sort -k5 -hr | head -20
```

**Recommended minimums:**
- Documents: 5GB+ (depends on your files)
- Vector DB: 2GB+ (scales with document count)
- SQLite: 500MB
- Logs: 1GB

---

## Updates

### Updating KnowledgeVault

1. Backup current data (see Backups section)

2. Pull latest code:
   ```bash
   git pull
   ```

3. Rebuild containers:
   ```bash
   docker compose down
   docker compose build --no-cache
   docker compose up -d
   ```

4. Verify health:
   ```bash
   curl http://localhost:9090/health
   ```

### Updating Ollama Models

List available updates:
```bash
ollama list
```

Update a chat model:
```bash
ollama pull qwen2.5:32b
```

Note: The embedding service (Harrier TEI) is managed by docker-compose and updates via `docker compose pull`.


Remove old model versions:
```bash
# List all models
ollama list

# Remove specific model
ollama rm old-model:tag
```

### Docker Image Updates

From the updated project checkout, pull the pinned service images and rebuild KnowledgeVault. A pull alone cannot rebuild the local application image.
```bash
docker compose pull --ignore-buildable
docker compose build --pull knowledgevault
docker compose up -d
```

Clean up old images:
```bash
docker image prune -a
```

---

## Health Checks

### Built-in Health Endpoint

Check service health:
```bash
curl http://localhost:9090/health
```

Expected response:
```json
{
  "status": "ok",
  "version": "1.0.0",
  "components": {
    "database": "ok",
    "vector_store": "ok",
    "llm": "ok"
  }
}
```

### Component Health Checks

**Database:**
```bash
# Check SQLite
docker compose exec knowledgevault sqlite3 /app/data/app.db ".tables"
```

**Vector Store:**
```bash
# Check LanceDB
docker compose exec knowledgevault python -c "import lancedb; db = lancedb.connect('/app/data/lancedb'); print([t for t in db.list_tables().tables])"
```

**LLM Connection:**
```bash
# Check Ollama
curl http://localhost:11434/api/tags
```

### Automated Health Monitoring

**health_check.sh:**
```bash
#!/bin/bash

HEALTH_URL="http://localhost:9090/health"
WEBHOOK_URL="https://hooks.slack.com/services/YOUR/WEBHOOK/URL"

response=$(curl -s -o /dev/null -w "%{http_code}" $HEALTH_URL)

if [ $response -ne 200 ]; then
    message="KnowledgeVault health check failed (HTTP $response)"
    curl -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"$message\"}" \
        $WEBHOOK_URL
fi
```

---

## Logs

Access-log records (`http_request`) carry request_id, method, path,
status_code, client_ip, duration_ms, and a redacted `query` field
(free-text search values and credential parameters). Every shipped launch
path disables uvicorn's duplicate access log (`--no-access-log` — the
Dockerfile, `start-services.ps1`, and the documented `uvicorn` commands), so
the middleware record is the access log for requests that reach the
application stack, including maintenance-window 503s: the access-logging
middleware sits outside the maintenance and rate-limit middleware, so a
maintenance 503 still gets an application access line and an `X-Request-ID`
header. That is equally true for native (non-container) runs, which carry
the same flag. Unhandled 500s also get an application access line (with
`status_code: 500`) since #1179: the access-logging middleware's exception
arm emits exactly one `http_request` record before re-raising — though the
500 response itself carries no `X-Request-ID` header, because the exception
path produces no response object inside that middleware. Still outside the
middleware's reach — on every launch path, so these requests produce no
access line anywhere: CORS preflight OPTIONS responses (the CORS layer,
outermost of the always-registered core, answers them itself) and
invalid-Host 400s (answered by the host-header validator, which registers
outside CORS when allowed_hosts is configured; health endpoints are exempt
from host validation so probes without the probe hostname in
ALLOWED_HOSTS keep working).

Operators who want uvicorn's own access lines back (for example to
correlate raw connection behavior) can re-enable them by launching without
`--no-access-log` (or with `--access-log`). Be aware that uvicorn-format
access lines carry the raw request line — including the full query string
(`GET /api/v1/search?q=...`), i.e. user free-text search values and
credential parameters — unfiltered by the application's redaction. Treat
any log produced that way as sensitive: restrict who can read it, and
rotate or delete it promptly.

### Viewing Logs

**Docker Compose:**
```bash
# View all logs
docker compose logs

# Follow logs in real-time
docker compose logs -f

# View last 100 lines
docker compose logs --tail 100

# View logs since specific time
docker compose logs --since 10m
```

**Docker:**
```bash
# View specific container
docker logs knowledgevault

# Follow logs
docker logs -f knowledgevault
```

### Log Files

The application writes structured JSON logs to **stdout** — there is no log file on disk under `{DATA_DIR}`. Docker captures stdout via the default `json-file` driver.

View live logs from host:
```bash
docker compose logs -f knowledgevault
```

Pipe through `jq` to filter on the structured fields (e.g. `request_id`, `status_code`, `duration_ms`):
```bash
docker compose logs --no-log-prefix knowledgevault | jq -R 'fromjson? | objects | select(.status_code >= 400)'
```

### Log Levels

Configure in `.env`:
```bash
LOG_LEVEL=INFO  # DEBUG, INFO, WARNING, ERROR, CRITICAL
```

> **Sensitive logs at DEBUG.** Default-level redaction bounds provider
> bodies, user filenames/paths, vault names and email senders at INFO and
> above. Enabling `DEBUG` deliberately restores the full values (including
> provider response bodies that can echo prompt/document text) for
> troubleshooting. Treat DEBUG logs as sensitive, restrict access and do not
> retain them longer than needed — the same caution that applies to
> re-enabled uvicorn access lines above.

### Log Rotation

Docker automatically rotates logs. Configure in `docker-compose.yml`:
```yaml
services:
  knowledgevault:
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
```

### Common Log Messages

| Message | Meaning | Action |
|---------|---------|--------|
| `Processing file: ...` | Document being processed | Normal |
| `Embedding generation failed` | Ollama embedding error | Check Ollama |
| `LLM unavailable` | Cannot connect to chat model | Check Ollama |
| `Vector search returned N results` | Search completed | Normal |
| `Memory saved: ...` | Memory stored successfully | Normal |

---

## Performance Tuning

### System Requirements

| Usage Level | RAM | CPU | Disk | GPU |
|-------------|-----|-----|------|-----|
| Light (<1000 docs) | 8GB | 4 cores | 50GB | Optional |
| Medium (1000-5000) | 16GB | 8 cores | 100GB | Recommended |
| Heavy (>5000 docs) | 32GB+ | 16 cores | 500GB+ | Strongly recommended |

### Optimization Settings

**In `.env`:**

```bash
# Document chunking (affects memory and vector store size)
CHUNK_SIZE_CHARS=1000      # Smaller chunks = more embeddings, better granularity
# NOTE: CHUNK_SIZE_CHARS / CHUNK_OVERLAP_CHARS apply only when MULTI_SCALE_INDEXING_ENABLED=false;
# multi-scale indexing (the default) uses MULTI_SCALE_CHUNK_SIZES instead
CHUNK_OVERLAP_CHARS=100    # Faster processing (less accurate)
CHUNK_OVERLAP_CHARS=400    # Slower processing (more accurate)
MULTI_SCALE_INDEXING_ENABLED=true
MULTI_SCALE_CHUNK_SIZES=768,1536  # Fewer default scales for faster indexing

# Existing deployments can keep MULTI_SCALE_CHUNK_SIZES=512,1024,2048
# if they want the previous three-scale indexing footprint.

# Embedding batch processing (critical for performance)
# Default: 32 (safe for most TEI deployments)
# Valid range: 1-128
# Increase for higher throughput if your embedding service has capacity
# Decrease if you see "batch size exceeds maximum" errors
EMBEDDING_BATCH_SIZE=32

# Retrieval tuning
RETRIEVAL_TOP_K=5          # Fewer results = faster retrieval
MAX_DISTANCE_THRESHOLD=0.3 # Improve response quality
```

#### Embedding Batch Size Tuning

The `EMBEDDING_BATCH_SIZE` setting controls how many document chunks are sent to the embedding service in a single request:

| Setting | Best For | Notes |
|---------|----------|-------|
| 1-16 | Memory-constrained environments | Slowest throughput, minimal memory impact |
| 32 (default) | Most production deployments | Good balance of speed and stability |
| 64-128 | High-capacity embedding services | Faster throughput if your service allows it |

**Important:** TEI (Text Embeddings Inference) and similar services have hard limits on batch sizes:
- Exceeding the limit will cause `422 Validation: batch size X > maximum allowed batch size Y` errors
- Default TEI limit is 32 sequences per request
- When using remote embedding services, verify their batch size limit before increasing this setting

#### Spreadsheet Handling

Wide spreadsheets (100+ columns) are automatically split into column groups to ensure chunks stay within the embedding model's input limit (8192 characters):

- **No data loss:** All columns are preserved; only extremely wide cell values (>8192 chars) are truncated
- **Pre-embedding validation:** Check logs for warnings about oversized chunks
- **Column-group metadata:** Each chunk is tagged with `col_group` index for identification

If you process many wide spreadsheets, monitor logs for chunk size warnings and consider adjusting `CHUNK_SIZE_CHARS` if needed (only effective with multi-scale indexing disabled — see the note under Optimization Settings).

#### Shared Embedding Cache (Redis L2)

KnowledgeVault uses a two-tier embedding cache to reduce redundant embedding requests across the cluster:

- **L1 — In-process LRU cache:** Fastest, per-worker in-memory cache. Evicted under memory pressure.
- **L2 — Shared Redis cache:** Cluster-wide cache backed by Redis. Reduces duplicate embedding work when multiple workers handle the same query.

Redis is **already used** for query transforms and CSRF token storage — enabling the shared embedding cache introduces no new dependencies. If Redis is unavailable, the system falls back to the L1 in-process cache only. No data is lost; cache hit rate may be lower until Redis is restored.

To control how long cached embeddings are stored:

```bash
EMBEDDING_CACHE_TTL_SECONDS=604800   # 7 days (default)
```

Lower values reduce Redis memory usage but increase duplicate embedding requests. Higher values improve cache hit rates for repeated queries but consume more Redis memory.

### Database Optimization

**SQLite:**
```bash
# Optimize database
docker compose exec knowledgevault sqlite3 /app/data/app.db "VACUUM;"

# Analyze for query optimization
docker compose exec knowledgevault sqlite3 /app/data/app.db "ANALYZE;"
```

**LanceDB:**
```bash
# Compact vector database
docker compose exec knowledgevault python -c "
import lancedb
db = lancedb.connect('/app/data/lancedb')
table = db.open_table('chunks')
table.compact_files()
"
```

### Monitoring Performance

**Resource Usage:**
```bash
# Container stats
docker stats knowledgevault

# System resources
htop  # Linux/Mac
Task Manager  # Windows
```

**Response Times:**
```bash
# Time API response
time curl http://localhost:9090/health

# Load test
ab -n 100 -c 10 http://localhost:9090/health
```

---

## Evaluation

### Heuristic Answer Evaluation

The `/api/eval/heuristic` endpoint reports faithfulness as the claim-support ratio (supported claims / (claims checked + claims left unevaluated by the work budget)). Skipped sentences and claims with unresolvable citations are excluded from that denominator. Skips appear in `details.skipped_sentences`. When every checked claim is supported and sentences were skipped, `details.support_state` is `partial` even though faithfulness is 1.0 (provided no claim was left unevaluated by the work budget; unevaluated claims are counted in the denominator and lower faithfulness); an answer whose sentences are all skipped (and that is not a recognized refusal, which is reported as `refused`) is `unscored`, and an answer whose checked claims are all unsupported stays `unsupported`. A deterministic per-request work budget covers claim/evidence comparisons and preprocessing of answer/context text; the provisional ceiling is 4,096 comparisons and 1,020,000 input characters (the existing maximum answer plus context payload). If exhausted, the endpoint remains HTTP 200, sets `details.work_budget_exhausted` to `true`, and records every unevaluated resolvable claim with verdict `unevaluated` and reason `request work budget exhausted`; these claims remain in `details.claim_verdicts` and are counted in `details.claims_unevaluated`. `details.claims_checked` counts only claims actually evaluated. Faithfulness divides supported claims by checked plus unevaluated claims; if no claims are evaluated but some are unevaluated, `details.support_state` is `partial`. This ceiling is conservative and provisional, not a measured optimum. The former faithfulness overlap diagnostic and the answer-relevancy, context precision/recall/relevancy diagnostics are retained under `details.lexical_overlap`; `answer_similarity` is an embedding cosine on `[-1, 1]` (negative means anti-correlated). These are deterministic sanity-check heuristics, not library-computed reference metrics or an independent judge.

**Access:** Admin-only (`require_admin_role`), CSRF-protected: send the `X-CSRF-Token` header together with the CSRF cookie from `GET /api/csrf-token` (double-submit; a bearer token alone gets 403). See the reindex curl example in `README.md`.
**Feature flag:** Requires `EVAL_ENABLED=true` in `.env` (defaults to `false`).

The legacy `/api/eval/ragas` path remains as a **deprecated alias** of `/api/eval/heuristic` (identical responses; marked deprecated in OpenAPI).

### Quality Reports and Replayable Evaluation Cases

Users report quality problems per chat message (`incorrect_answer`, `missing_source`, `stale_source`, `bad_extraction`) from the chat UI via `POST /api/quality/reports`; each report is bound to the message's turn identity and provenance (config/release reference plus the file hashes of the cited sources). Operators:

1. list reports with `GET /api/quality/reports?session_id=<id>`;
2. convert a report into a replayable evaluation case with an expected outcome via `POST /api/quality/reports/{id}/convert` (admin);
3. compare before/after replays of the case via `POST /api/quality/eval-cases/{id}/compare` (admin), which returns fact-coverage and citation-validity deltas.

See `docs/eval-operator-workflow.md` for the full labeling workflow, the tuning/held-out discipline, baseline/candidate run comparison, and the opt-in live-judge adapter (never used in CI).

### Live Retrieval Benchmark

The `/api/eval/live` endpoint runs a retrieval-quality benchmark against the **live** RAG pipeline, computing MRR, nDCG@k, and recall@k from ground-truth query results. This bridges the offline eval harness with production retrieval quality measurement.

**Access:** Admin-only (`require_admin_role`), CSRF-protected: send the `X-CSRF-Token` header together with the CSRF cookie from `GET /api/csrf-token` (double-submit; a bearer token alone gets 403). See the reindex curl example in `README.md`.
**Feature flag:** Requires `EVAL_ENABLED=true` in `.env` (defaults to `false`).

When disabled, the endpoint returns HTTP 501:
```
Set EVAL_ENABLED=true to enable.
```

**Run records** (timestamp, release ID, per-query and aggregate metrics) are persisted twice under `data/eval-runs/`: the append-only audit log `runs.jsonl`, and a per-run report `runs-<run_id>.json` — load the per-run reports with `load_run_report` when comparing runs across releases (`compare_runs` consumes the loaded `RunReport` objects).

**Regression attribution.** Each per-query record also carries `retrieved_ids` (the file ids retrieved within `top_k`) and `evidence`, the query's evidence ledger in the same shape as the chat trace's `evidence` (see Evidence traces), with stages from `search` through `supersession`, `visibility` and `threshold`; a retrieval outage sets the `search_error` gate. Pass `baseline_run_id` (the `run_id` of an earlier run) to compare against a stored run: for each benchmark item in both runs, every `relevant_ids` entry the baseline retrieved and this run did not is listed in that item's `divergence` as `{"file_id", "stage"}`, where `stage` is the first ledger stage at which the two runs differ for that file (`null` if the ledgers agree, for example when the file was lost to the final `top_k` cut). `divergence` is `[]` when nothing regressed, and `null` for an item missing from the baseline or recorded before ledgers existed. A `baseline_run_id` that is not 8 lowercase hex characters is a `400`; an unknown one is a `404`; a baseline run recorded with a different `vault_id` (an unscoped run counts as its own scope) is a `400`. All three are checked before any query runs. The run record now also stores `vault_id`. The ledger names chunk and file ids only, never query or passage text; `indexed_file_ids` lists the indexed files of the run's `vault_id`, or of every vault when the run is unscoped.

**Metrics computed:**

| Metric | Description |
|--------|-------------|
| MRR (Mean Reciprocal Rank) | Average reciprocal rank of the first relevant result |
| nDCG@k | Normalized Discounted Cumulative Gain at k |
| recall@k | Fraction of relevant docs retrieved in top-k results |

Metrics are computed in `backend/app/services/eval_metrics.py`.

---

## Advanced Retrieval

### Feedback-Driven Re-Ranking (FR-010)

User feedback on chat messages (thumbs up/down via `PATCH /api/chat/sessions/{id}/messages/{message_id}/feedback`) is used to adjust retrieval rankings for that session.

**Behavior:**
- Feedback is stored as `"up"` or `"down"` on the message record, scoped to the current user's signal on sessions they own
- A positive vote (`"up"`) boosts the ranking score of cited documents by **+0.10** for that session
- A negative vote (`"down"`) penalizes the ranking score by **−0.10** for that session
- Re-ranking is applied per-session and does not affect other users or persist across sessions
- Admins and superadmins with write access to a session can moderate feedback on any message within it

**Effect:** Over multiple turns, sessions with consistent feedback gradually surface more relevant documents and deprioritize less useful ones.

### Agentic RAG (FR-008)

Agentic RAG replaces the standard single-step retrieval with a multi-step iterative loop using a tool registry and an LLM-driven planner.

**Feature flag — off by default:**
```env
AGENTIC_RAG_ENABLED=true
```

**How it works:**
1. The planner receives the user query and decides which tools to call (e.g., `search`, `memory_lookup`, `document_retrieve`)
2. Each tool call returns intermediate results
3. The planner evaluates results and decides whether to call additional tools or proceed to answer distillation
4. Iteration continues until the planner signals done or the maximum step count is reached

**Tools available to the planner:**
- Vector search (semantic similarity)
- Memory retrieval
- Document lookup by ID or vault
- (Extensible via the tool registry)

**Enabling:**
```bash
# In .env
AGENTIC_RAG_ENABLED=true
```

Restart the container after changing the flag. When disabled (default), the standard single-step retrieval pipeline is used.

### Supersession, retrieval visibility and evidence traces (issue #1343)

**Marking a newer revision.** A vault admin can record that a document replaces an older one, either from the document detail page or through the API:

```http
PUT /api/documents/{file_id}/supersedes
Content-Type: application/json
X-CSRF-Token: <token>

{"supersedes_file_id": 42}
```

Send `{"supersedes_file_id": null}` to clear the link. The call requires admin permission on the document's vault and returns the updated document. `GET /api/documents` and `GET /api/documents/{file_id}` report the link as `supersedes_file_id`. The request is refused with:

- `404` when the document does not exist. A target that does not exist or is in another vault returns the same `404`, whether or not you can read that vault.
- `400` when the target is the document itself or would create a cycle. The cycle check and the write run in one write transaction, so two concurrent opposite links (A supersedes B, B supersedes A) cannot both succeed.
- `403` without vault admin permission.
- `422` when `supersedes_file_id` is not a positive SQLite integer (at most 2^63 - 1).

Each change writes a `supersedes_set` or `supersedes_clear` row to the document action audit log.

**What retrieval does with it.** Once the newer document is fully `indexed`, the older document is hidden from retrieval. While the newer document is still processing or only `partial`, the older one stays retrievable and answers keep showing the currency warning. A request that explicitly selects the older document (`document_ids`) still retrieves it, on the standard and the agentic path. An explicitly selected `partial` document is retrievable on both paths too.

The same rules apply on every retrieval path: chat (both routes), the agentic retrieval tool, MCP retrieval, `POST /api/search`, and the retrieval evaluation helpers. Results from documents that are not `indexed` are dropped on all of these paths too. That includes pending or processing uploads, and deleted documents whose vectors were not purged. As a result, `POST /api/search` can return fewer results than `limit`. When the visibility lookup fails, results are returned unfiltered (fail-open), as chat already did. On `POST /api/search` the indexed and superseded lookups fail together: if either fails, neither filter applies. Chat, the agentic tool and MCP retrieval fail open per lookup.

**Agentic `top_k`.** The agentic retrieval tool's `top_k` now applies to that one call only. Before, it changed the shared engine's `retrieval_top_k`, which could leak into concurrent chat requests.

**Evidence traces.** With `RAG_TRACE_IN_RESPONSE=true`, the trace in the streaming chat `done` payload (standard and agentic) gains three fields. The non-stream `POST /api/chat` response carries no trace.

- `evidence`, a per-stage ledger of which passages survived. **It is returned only to admins** (`admin` or `superadmin`); other users get the trace without `evidence`. The stages are `search`, `fuse`, `rerank`, `token_pack`, `top_k_cap`, `supersession`, `visibility`, `threshold`, `group_dedup`, `window_expand`, `feedback_rerank`, `distill`, `parent_expand`, `prompt_shed` and `cited`, plus the multi-query stages (`subquery_fuse` with one child ledger per sub-query) and, on the agentic path, `agent_rounds` with one child ledger per retrieval round (`round_0`, `round_1`, ...).
- `timings`, with `first_progress_ms`, `first_text_ms`, `first_supported_text_ms` and `completion_ms` on the standard path. The agentic path reports only `first_text_ms` and `completion_ms`: it emits no progress stage and does not mark supported text.
- `reference`, which records how a pronoun in the question was classified.

The same `evidence` object is returned by `POST /api/search` as `trace.evidence` (stages `search`, `supersession` and `visibility`), again only to admins and only with `RAG_TRACE_IN_RESPONSE=true`; otherwise `trace` is `null`. The agentic retrieval tool's ledger is the agentic chat trace's per-round children.

To find where one passage went, read `evidence` alone:

1. `scope` if `scope_file_ids` is set and the passage's file is not in it;
2. otherwise the `gate` (`wiki_gate`, `maintenance`, `search_error`) if one is set;
3. otherwise `omissions[chunk_id]` if the search surfaced the passage: the first stage that dropped it, or `null` when it survived every stage;
4. otherwise `search_cutoff` if its file is in `indexed_file_ids` (indexed but never surfaced), else `absent`.

`indexed_file_ids` is the snapshot of indexed files in the vault the request was authorized for, so it names only files the caller can read. A file id is the part of a chunk id before the first `_`. Comparing this answer for the same passage across two payloads (for example ordinary chat, selected chat, the agentic trace and `POST /api/search`) shows the stage where the paths first diverge.

Default logs carry only stage counts (`<redacted stage_counts=...>`) and a reference summary. No question text or passage text is logged. The supersession warning log names file ids and counts, not file names.

**Pronoun clarification.** The assistant never guesses who he, she, him, her, his or hers means: the question is searched as asked unless the user picked a name. When the conversation changed topic and two or more people named earlier could be meant, it does not search and asks instead (*Your question uses "her", which could refer to Avery Chen or Rowan. Which person do you mean?*). The `done` payload carries a `clarification` marker (`candidates`, `pending_question` and `pending_question_hash`), stored on the assistant message. If the very next message is exactly one of the offered names, that name is put into the original question, which is then searched and answered; any other reply is a new question, as is a name whose rendered question would exceed 2000 characters or `CHAT_MESSAGE_MAX_CHARS`. `pending_question_hash` is an HMAC-SHA256 over the asking user, the pending question and the candidates, keyed from the deployment secret (`JWT_SECRET_KEY` when changed from its default, otherwise `ADMIN_SECRET_TOKEN`; the same key source as the audit-HMAC fallback). A client cannot forge a marker, and a marker resumes only for the user it was issued to: the same user's reload or fork resumes it, while another user who forks a shared session gets the reply handled as a new question. Changing that secret ends pending clarifications the same way. Only the last 20 history entries (the turns the prompt includes) are read for names, and the client echoes only the last history item's marker. Nothing is asked when a word such as "the", "a", "my" or "every" plus a noun, or "someone", "anyone" or "whoever", precedes the pronoun (a plural noun right before it, as in "the employees she manages", does not count), when the question says "he or she" or "his/her", or for a "remember ..." instruction. Short follow-ups with these pronouns ("What about her limit?") skip the follow-up rewrite. The trace's `reference` records `unambiguous` (with the one person found), `needs_clarification` or `clarification_resolved`, and the earlier entities. Names are recognised by capitalisation, so one can be missed or another term taken for a name; this changes only whether a clarification is offered and the trace label. The startup migrations add the `chat_messages.clarification` column (older rows read `null`).

### Image Ingestion (issue #460)

**Standalone raster images** can be uploaded and indexed through the normal
document path. Accepted formats: `.png`, `.jpg`, `.jpeg`, `.gif`, `.bmp`,
`.tif`, `.tiff`, `.webp`. Uploads are content-verified by decoding the image
before injection — corrupt, spoofed (mismatched extension), SVG/HTML, and
oversized (decompression-bomb / too many frames) payloads are rejected and the
partial upload is removed. The raster bytes are stored as a content-addressed
binary asset under the vault artifact root and OCR'd into searchable text.

> **Not included in this release:** extraction of images *embedded inside* PDFs
> or other document formats. That is scheduled for the later multimodal RAG
> stages; this release only indexes standalone image files. Do not expect
> embedded-image OCR today.

**Requirements:**
```bash
# Install optional OCR dependencies
pip install Pillow pytesseract

# On Linux, also install Tesseract OCR:
# sudo apt-get install tesseract-ocr

# On macOS:
# brew install tesseract

# On Windows:
# Download and install from https://github.com/UB-Mannheim/tesseract/wiki
```

**Behavior:**
- Standalone raster images are decoded/verified at upload, stored as assets, and
  OCR'd via Tesseract; the OCR text is chunked and embedded like any other content.
- If Pillow and pytesseract are both absent, image uploads are rejected with a
  stable error and the partial upload is removed rather than accepted unvalidated.
- Valid images whose OCR returns no text are recorded but not searchable.

**Verification:**
```bash
# Check that tesseract is installed and reachable
tesseract --version
```

### Document atoms and asset storage (issue #460)

Parsed documents are normalized into ordered, typed **document atoms**
(`title`, `text`, `list`, `image`, `chart`, `table`, `equation`, `code`) with
stable opaque ids, schema versioning, page/bbox/section metadata, and durable
stage-state tracking in SQLite (`document_atoms`, `document_assets`,
`ingestion_stage_states`). Extracted binary assets are stored beneath the
per-vault artifact root (`data/vaults/{id}/artifacts`), represented outside the
storage layer only by opaque ids (never raw paths or bytes), and are
garbage-collected after commit via a durable reconciler. No external multimodal
provider is called and query-time behavior is unchanged.

## Query Intelligence

### Query Planner (FR-002 pt1)

The query planner automatically decomposes complex, multi-facet questions into distinct sub-queries for independent retrieval, then fuses the results before answer distillation.

**Behavior:**
- **Complex queries** (multi-facet or requiring multiple pieces of information): The LLM generates 2–3 semantically distinct sub-queries covering different aspects of the original question
- **Simple queries** (single-facet): Bypass the planner entirely and use standard single retrieval
- The planner runs once per chat query at the start of the RAG pipeline

**How it works:**
1. User submits a chat query
2. If the query is determined to be multi-facet, the LLM generates sub-queries
3. Each sub-query runs independent retrieval against the vector store
4. Results are fused using Reciprocal Rank Fusion (RRF, k=60)
5. The fused, deduplicated result set is passed to the answer distillation step

**Sub-Query RRF Fusion (FR-002 pt2):**
- Each sub-query检索 independently retrieves its own candidate set
- Results from all sub-queries are combined using RRF with k=60
- RRF score = Σ 1/(k + rank) across all sub-query result lists
- Duplicates by (file_id, text) are removed, preserving highest-ranked occurrence
- Single-facet queries skip fusion entirely (RRF applied to single list is a no-op)

### Chunk Enrichment

Chunk enrichment adds metadata (title, section headers, concept tags) to document chunks during ingestion, improving retrieval precision and answer quality.

**Global toggle:** `CHUNK_ENRICHMENT_ENABLED=true` in `.env` enables enrichment globally.

**Per-Vault Enrichment Toggle (FR-006):**

Override enrichment at the vault level. The effective enrichment state follows this precedence:

```
file override > vault override > global CHUNK_ENRICHMENT_ENABLED
```

**PUT /api/vaults/{id}/enrichment-toggle**

Set or clear a vault's enrichment override.

```bash
# Enable enrichment for this vault
curl -X PUT http://localhost:9090/api/vaults/1/enrichment-toggle \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": true}'

# Disable enrichment for this vault
curl -X PUT http://localhost:9090/api/vaults/1/enrichment-toggle \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'

# Clear override (inherit global)
curl -X PUT http://localhost:9090/api/vaults/1/enrichment-toggle \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": null}'
```

Response includes `enrichment_enabled` (the override value) and `effective_enrichment_enabled` (the resolved state accounting for file/vault/global precedence).

Requires vault admin permission.

**Per-File Enrichment Toggle (FR-006):**

Override enrichment at the individual document level.

**PUT /api/documents/{id}/enrichment-toggle**

```bash
# Disable enrichment for a specific file (overrides vault/global)
curl -X PUT http://localhost:9090/api/documents/42/enrichment-toggle \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'

# Clear override (inherit vault/global)
curl -X PUT http://localhost:9090/api/documents/42/enrichment-toggle \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": null}'
```

Requires vault admin permission on the file's vault.

---

## Prompt Versioning & A/B Testing

KnowledgeVault supports versioned prompts with per-organization overrides and A/B experimentation for prompt evaluation.

### Prompt Versioning (FR-007 pt1)

All prompt versions are stored in the `prompt_versions` table. The effective prompt for any query is resolved in this order:

```
org override > global active > built-in
```

> The **built-in** tier differs per pipeline: the standard chat pipeline uses
> the built-in default prompt below, while the agentic RAG pipeline (when
> `AGENTIC_RAG_ENABLED=true`) serves its own built-in synthesis prompt. Both
> pipelines resolve stored versions and org overrides identically. When an
> active version omits a needed wrapper-tag declaration from its SECURITY
> BOUNDARY clause, a `prompt-declaration-audit` warning is logged at
> activation and when the standard pipeline serves it (the agentic pipeline
> instead auto-completes the missing declaration on the served prompt).

**Admin Endpoints:**

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/prompts` | List all prompt versions (metadata only) |
| GET | `/api/prompts/active` | Get the currently active prompt version (includes content) |
| POST | `/api/prompts` | Create a new prompt version |
| POST | `/api/prompts/{version}/activate` | Activate a specific version by name |
| GET | `/api/prompts/{version}` | Recover a prior version by name (returns full content) |

**List prompt versions:**
```bash
curl http://localhost:9090/api/prompts \
  -H "Authorization: Bearer $TOKEN"
```

**Create a new version:**
```bash
curl -X POST http://localhost:9090/api/prompts \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"version": "v2", "content": "You are a helpful assistant...", "activate": true}'
```

**Activate a specific version:**
```bash
curl -X POST http://localhost:9090/api/prompts/v2/activate \
  -H "Authorization: Bearer $TOKEN"
```

**Recover a prior version:**
```bash
curl http://localhost:9090/api/prompts/v1 \
  -H "Authorization: Bearer $TOKEN"
```

All prompt endpoints require `admin:config` scope.

**Prompt contract warnings.** Create (`POST /api/prompts`) and activate
(`POST /api/prompts/{version}/activate`) responses carry an optional
`warning` string (`null` when the content is complete). It is advisory —
the version is still stored and activated — and names only what is missing:

- the required citation-label families `[S#]` (documents) and `[M#]`
  (memories); `[W#]` (wiki) and `[K#]` (KMS) labels are optional and never
  reported, and Draft Room `[D#]` labels are not checked. A family counts
  when one numbered label (such as `[S1]`) appears anywhere in the content,
  including inside a code fence or in prose; placeholder-only labels such
  as `[S#]` or `[S]` do not count;
- an affirmative `SECURITY BOUNDARY:` clause: a line that starts with
  `SECURITY BOUNDARY:` (optionally as a `-`/`*`/`+` list item or in bold)
  whose paragraph, from the clause on (up to the next empty line; a line
  holding only spaces does not end it), contains the word `untrusted`. A
  mention mid-line, inside quotes, in a `>` blockquote or after a negation
  on the same line (`There is no SECURITY BOUNDARY: …`) does not count.
  This is a textual heuristic, not a parser:
  - only the `SECURITY BOUNDARY:` literal is case-sensitive; the word
    `untrusted` matches in any case (`UNTRUSTED` qualifies);
  - the body is a keyword check, so a clause that negates or disclaims
    the marking (`SECURITY BOUNDARY: content is NOT untrusted`) is not
    detected and does not warn;
  - code fences are not recognised, and a negation on a preceding line is
    ignored;
  - only `\n` and `\r\n` end a line: lone-`\r` (CR-only) line endings
    are not recognised as line or paragraph breaks, so in such content a
    clause after the first line is not found and the content gets a
    missing-boundary warning;
  - any one qualifying clause satisfies it.

The warning does not check wrapper-tag declarations (which tags the clause
names); those are reported by the separate `prompt-declaration-audit` log
described above. The warning never echoes the prompt content.

### Per-Org Prompt Overrides (FR-007 pt2)

Organizations can override the global active prompt version with their own version. The override applies to all queries from users belonging to that organization.

**Org Override Resolution:** org override > global active > built-in

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/organizations/{id}/prompt-override` | Get effective prompt for org (any org member) |
| PUT | `/api/organizations/{id}/prompt-override` | Set org's prompt override (org admin+) |
| DELETE | `/api/organizations/{id}/prompt-override` | Clear org override (org admin+) |

**Set an org override:**
```bash
curl -X PUT http://localhost:9090/api/organizations/1/prompt-override \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"version": "org-special-v1"}'
```

**Clear an org override:**
```bash
curl -X DELETE http://localhost:9090/api/organizations/1/prompt-override \
  -H "Authorization: Bearer $TOKEN"
```

**Get effective prompt:**
```bash
curl http://localhost:9090/api/organizations/1/prompt-override \
  -H "Authorization: Bearer $TOKEN"
```

Response includes `is_override: true` if the org has an active override, or `is_override: false` if using the global active version.

PUT and GET responses also carry `warning`: the same prompt contract warning
as `POST /api/prompts` (see above), computed from the org's override content.
It is `null` when the override is complete, when the org has no override
(the global active version is reported), and always on DELETE.

Requires org admin or owner for PUT/DELETE; any org member can read the effective version.

### A/B Prompt Experiments (FR-007 pt3)

A/B experiments compare two prompt versions (control vs. challenger) by assigning users to each variant. Assignment is deterministic and sticky — the same user always receives the same variant.

**Experiment Management:**

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/prompts/ab-experiments` | Create a new A/B experiment |
| GET | `/api/prompts/ab-experiments` | List all experiments with exposure counts |
| POST | `/api/prompts/ab-experiments/{id}/end` | End an experiment and declare winner |

**Create an experiment:**
```bash
curl -X POST http://localhost:9090/api/prompts/ab-experiments \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "helpful-vs-concise", "control_version": "v1", "challenger_version": "v2", "split_pct": 50}'
```

- `split_pct`: Percentage of users assigned to the challenger variant (default 50). Control gets the remainder.
- Only one active experiment should exist at a time. End the current experiment before creating a new one.

**List experiments:**
```bash
curl http://localhost:9090/api/prompts/ab-experiments \
  -H "Authorization: Bearer $TOKEN"
```

Response includes per-variant exposure counts tracking how many users have been assigned to each arm.

**End an experiment:**
```bash
curl -X POST http://localhost:9090/api/prompts/ab-experiments/1/end \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"winner": "challenger"}'
```

**Chat Response Metadata:**

Chat responses served under an active experiment include these fields:

| Field | Type | Description |
|-------|------|-------------|
| `prompt_version` | string | The prompt version actually used |
| `ab_experiment_id` | int | The active experiment ID (if any) |
| `ab_variant` | string | `"control"` or `"challenger"` |

In streaming responses, these fields appear in the final `done` SSE event alongside sources and memories.

All A/B endpoints require `admin:config` scope.

---

## Security

### Authentication

KnowledgeVault has built-in JWT-based authentication with role-based access control.

**User Roles:**
- `superadmin` — Full system access, manages other admins
- `admin` — Full system access, can manage members and viewers
- `member` — Can create and update documents
- `viewer` — Read-only access

**Role assignment rule (one rule, all surfaces):** Only a `superadmin` can create `admin` or `superadmin` accounts, and only a `superadmin` can change any existing user's role (via `PATCH /api/users/{id}/role` or `PATCH /api/users/{id}`). Admins can create `member` and `viewer` accounts and edit user details; re-saving a user with their current role is a no-op, not a role change. A non-superadmin cannot modify a superadmin target at all — even a no-op role field on a superadmin account is rejected. This rule is enforced identically by every role-mutating route and by the admin UI's role dropdowns.

**Group membership implies organization membership (one invariant, all surfaces):** a user can only be a member of a group whose organization they belong to. Every membership writer enforces this — including superadmin callers assigning a user's groups — and removing a user from an organization (directly or via an org-membership replace) always revokes their group memberships in that organization's groups and the vault access derived from them. Effective vault permission resolves a group grant only while the org membership holds.

### Vault permission matrix

Vault access is granted per-vault as one of three permission levels with a strict numeric hierarchy: `read` (1) < `write` (2) < `admin` (3). An operation succeeds when the caller's effective permission level is greater than or equal to the operation's required level, so `admin` implies `write`, and `write` implies `read`. Effective permission resolves from (strongest wins): the `superadmin` app role (admin everywhere) → the app-role `admin` baseline (write everywhere) → an explicit `vault_members` row → `vault_group_access` via group membership (only while the user is a member of the group's organization) → vault visibility (`public`/`org` grants read). Org-less vaults (`org_id` NULL) are global: they accept groups from any organization, and org-visible vaults require org membership as usual. `DELETE /api/users/{id}` refuses 400 naming vaults where the target is the last effective admin (direct or group-derived). The same invariant guards the membership and organization cascade routes (#1028): `PUT /api/groups/{id}/members`, `DELETE /api/groups/{id}`, `PUT /api/users/{id}/groups`, `PUT /api/users/{id}/organizations`, `DELETE /api/organizations/{id}/members/{uid}`, and `DELETE /api/organizations/{id}` each refuse 409 naming the vault(s) whose effective-admin coverage under the grant-row inventory (direct `vault_members` admins union group-derived admins) would drop to zero, rolling the whole mutation back. That inventory counts grant rows only: it does not model the `superadmin` role baseline or `users.is_active` (see the #1025 release notes' Known caveats), so a vault whose only counted coverage would vanish is refused even while a superadmin exists, and a vault whose sole counted coverage is a deactivated account still passes. A vault already at zero grant-row admins keeps the normal success behavior on these routes so repairs are never blocked (unlike `DELETE /api/users/{id}`, whose 400 refusal has no already-broken exemption). The #1027 guards (vault-member routes, vault-side group-access writers) are the other half of the same class. `PUT /api/vaults/{id}` rejects visibility `org` on org-less vaults (400) and adopts org-less vaults into an organization via `org_id` (NULL→org only; org-to-org reassignment is not supported). See `docs/engineering/conventions.md` for the resolution-order contract.

| Operation | Minimum vault permission |
|---|---|
| List documents | read |
| Search documents | read |
| View or fetch a single document or its raw artifact | read |
| View or list chat sessions | read |
| Upload documents | write |
| Create chat sessions or send chat messages | write |
| Create, update, delete, rename, move, or import wiki pages, KMS entries, and folders; create or update memories | write |
| Delete documents | admin |
| Manage vault members (add, remove, update membership) | admin |
| Grant or revoke group access to the vault | admin |
| Update, delete, rename, or reconfigure a vault (settings, enrichment and multimodal toggles) | admin |

Memory deletion is deliberately not in the `write` row: deleting a vault memory (`DELETE /api/memories/{id}`) needs `admin` on its vault, like deleting a document. Taking a vault memory out of its vault (re-scoping it to personal or global, or moving it to another vault) needs vault `admin` too, unless the caller is the memory's author: the author may withdraw their own memory with `write` (plus whatever the target scope requires — `write` on a target vault, app admin for global).

Note the deliberate asymmetry: **viewing** chat sessions requires only `read`, but **creating** a chat session or sending messages requires `write`. A vault member granted only `read` can read documents and conversations but cannot chat, upload, or mutate content. This matrix is pinned by `backend/tests/test_vault_matrix_doc.py` and `backend/tests/test_vault_matrix_contract.py`, which parse the table above and assert each cell against the live policy evaluator (`evaluate()`), so the documentation and the code cannot drift apart.

**Memory scope (#1168).** A memory is *personal* (used only in answers to its author, `memories.created_by`; nobody else, admins included, can list, search, edit, delete or promote it), *vault* (used in answers to every reader of its vault — creating or editing one needs `write`; deleting one needs vault `admin`, as stated under the table above) or *global* (no vault, admin-only). Pre-#1168 memories were migrated to *vault* (when they had a vault) or stayed *global*. Deleting a vault deletes its vault memories (migrated ones included), preserves personal memories that carried it by detaching them (`vault_id` set to NULL), and leaves global and other-vault memories untouched; `GET /api/vaults` reports `vault_memory_count` (to be deleted) and `personal_memory_count` (to be preserved) beforehand. Only a memory's author can make it personal (vault admins and app admins get `403`; a pre-#1168 memory has no recorded author and cannot be made personal), and a memory that still has wiki claims or pages in any vault cannot be made personal (`409`) until they are removed from the wiki. Deleting a user account deletes that user's personal memories in the same transaction; their vault and global memories stay.

Admins do not see another user's personal memories in chat sessions, nor the answer sentences citing them (they are removed for everyone but the memory's author). A turn's author is the user who ran it (recorded on its rows as `chat_messages.runner_id`; for rows saved before that, the session owner; a streamed turn whose rows were never written has no known author, so it is redacted for every viewer), so an admin's own turn in another user's session is redacted for that session's owner too. For anyone but the turn's author, an answer sentence citing an `[M#]` that no visible entry of the turn's memories covers is removed as well — a failed or interrupted turn records no memories, so all of its `[M#]`-citing sentences are withheld from other viewers. Answers saved before this release (rows with no recorded runner) are exempt from this unknown-label rule: they predate personal memories. A memory's current scope applies: one withdrawn to personal after the turn is hidden in that turn, and one shared later is shown. Sentence removal follows citations: a sentence that restates a personal memory without citing it, or cites it in an unrecognised form, is not detected (best-effort); where a citation's attachment is ambiguous, the neighbouring text is removed too (fail closed).

**Setup:**
- When `USERS_ENABLED=True`, set `ADMIN_SECRET_TOKEN` in `.env` to create the first admin user
- The initial admin can then invite existing users via a shareable invite token or create accounts manually (no email delivery — see Organization Invites below)
- JWT tokens are stored in httpOnly refresh cookies for security

**Password Hashing:**
- New passwords are hashed with **Argon2id** (memory-hard, CPU-intensive)
- Existing **bcrypt** hashes are verified transparently and upgraded to Argon2id on next successful login — no forced password resets required
- **This upgrade is one-way.** Argon2id hashes cannot be verified by older bcrypt-only releases (e.g. v1.1.0): after any user logs in on this version, rolling back to an older release locks that account out with 401s until their hash is restored. Recovery options: restore the pre-upgrade database backup, or (per account) have an admin set a new password from the older release, which re-hashes it with that release's algorithm.

**Token Revocation:**
- Access tokens are **short-lived (15 minutes)** and can be **denylisted before expiry** (e.g., on logout)
- A signed-in user can revoke their other sessions via `DELETE /api/auth/refresh/sessions` and keep the current session.
- **Password-change token invalidation (FR-007):** Changing a user's password via `change_password` or `admin_reset_password` updates the `password_changed_at` epoch. Any access token issued before that epoch is rejected — users must re-authenticate after a password change. This is by design and ensures compromised credentials cannot be used with old tokens.
- **Deactivation revokes sessions:** deactivating a user (`PATCH /api/users/{id}/active` with `is_active: false`) deletes their `user_sessions` rows in the same transaction as the flag flip, so a refresh cookie issued before deactivation can never mint access tokens again — including after reactivation. A password reset revokes sessions the same way.

**Client Fingerprint Binding:**
- Access tokens are bound to the client fingerprint (User-Agent + other signals)
- Requests with a mismatched fingerprint are **rejected fail-closed** (HTTP 401)

**Options:**
1. **Single-Admin Mode** (`USERS_ENABLED=false`): The `ADMIN_SECRET_TOKEN` is the sole authentication mechanism — whoever possesses the token is the admin.

2. **Multi-User Mode** (`USERS_ENABLED=true`): Requires `ADMIN_SECRET_TOKEN` to be set for the initial admin account, then allows user management via the UI.

### Security Audit Events

KnowledgeVault writes security-relevant events to a **tamper-evident** `security_audit_log` table. Each row carries an HMAC-SHA256 digest (`hmac_sha256`) computed over the canonical event fields with the current `audit_hmac_key_version`, so any in-place modification of a row can be detected by recomputing the digest. Rows are append-only by convention — nothing in the application deletes or rewrites them.

**Schema** (`backend/app/models/database.py`):

| Column | Type | Notes |
|--------|------|-------|
| `id` | INTEGER PK | Auto-increment |
| `event_type` | TEXT | One of the types listed below |
| `actor_user_id` / `actor_username` | INTEGER / TEXT | Who performed the action (NULL for system/anonymous) |
| `target_user_id` / `target_username` | INTEGER / TEXT | The user the action affects (NULL when N/A) |
| `ip_address` | TEXT | Proxy-aware via `_request_ip()` (honors `X-Forwarded-For` when `TRUST_PROXY_HEADERS=true`) |
| `user_agent` | TEXT | Request `User-Agent` |
| `metadata_json` | TEXT | JSON object with event-specific detail (e.g. `{"session_id": ..., "reason": ...}`) |
| `key_version` / `hmac_sha256` | TEXT | HMAC key version and digest for tamper-evidence |
| `created_at` | TIMESTAMP | Defaults to `CURRENT_TIMESTAMP` |

Indexes exist on `event_type`, `actor_user_id`, `target_user_id`, and `created_at`.

**Event catalogue:**

| `event_type` | Emitted by | Meaning |
|--------------|-----------|---------|
| `auth.login_success` | `POST /api/auth/login` | Successful login (JWT issued) |
| `auth.login_failed` | `POST /api/auth/login` | Failed login (bad credentials, inactive user, etc.) |
| `auth.logout` | `POST /api/auth/refresh/logout` (browser) or `POST /api/auth/logout` (legacy) | Sign-out attempt. Only `general_chat_revoked: true` confirms General Chat revocation. A conflicting account’s cookie stays intact and a failed session update may retain a cookie for retry. See [General Chat](general-chat.md). |
| `auth.refresh_reuse_detected` | `POST /api/auth/refresh` | A previously-rotated refresh token was replayed — the entire session family is revoked. `metadata.reason` is `stale_token_fetchone` (session already rotated) or `integrity_error` (duplicate-session collision on rotation) |
| `auth.password_changed` | `POST /api/auth/change-password` | User changed their own password (invalidates prior access tokens via `password_changed_at`) |
| `auth.session_revoked` | `DELETE /api/auth/sessions/{session_id}` | One session was revoked |
| `auth.sessions_revoked` | `DELETE /api/auth/refresh/sessions` (legacy: `DELETE /api/auth/sessions`) | Other sessions for a user were revoked; the current device remains signed in |
| `user.register` | `POST /api/auth/register` | A new user self-registered |
| `user.created` | `POST /users` | An admin created a user |
| `user.updated` | `PATCH /users/{id}` | An admin updated a user's profile |
| `user.password_reset` | `PATCH /users/{id}/password` | An admin reset a user's password |
| `user.role_updated` | `PATCH /users/{id}/role` | A superadmin changed a user's role |
| `user.active_updated` | `PATCH /users/{id}/active` | An admin enabled/disabled a user |
| `user.deleted` | `DELETE /api/users/{id}` | A superadmin deleted a user (metadata snapshots the pre-delete role/username) |
| `membership.organizations_replaced` | `PUT /users/{id}/organizations` | A user's org membership set was replaced (the payload lists the requested memberships; a caller who is not a superadmin only replaces memberships in their own organizations, and group memberships in dropped orgs are revoked with them). A replacement that would leave a vault with zero effective admins is refused (409) and no event is recorded. |
| `membership.groups_replaced` | `PUT /users/{id}/groups` | A user's group membership set was replaced. A replacement that would leave a vault with zero effective admins is refused (409) and no event is recorded. |
| `vault.visibility_updated` | `PUT /api/vaults/{id}` (visibility field) | A vault's visibility was updated (metadata carries old and new values) |
| `vault.org_id_updated` | `PUT /api/vaults/{id}` (org_id field) | An org-less vault was adopted into an organization (NULL->org only; metadata carries `vault_id`, `old_org_id`, `new_org_id`, `old_visibility`, `new_visibility`; recorded after the adoption commit — for a public org-less vault this NARROWS reads to the org's members) |
| `vault.deleted` | `DELETE /api/vaults/{id}` | A vault admin deleted the vault (recorded after the durable delete) |
| `vault.group_access_replaced` | `PUT /api/vaults/{id}/groups` | A vault's group-access list was replaced or cleared (metadata carries the resulting deduplicated group ids; an empty list is a full revoke). A clear that would leave the vault with zero effective admins is refused (409) and no event is recorded. |

The `PATCH` routes listed here are also served as `POST` on the same path and
emit the same event. The "Emitted by" column names the PATCH form.

**Deactivation revokes sessions:** disabling a user (`PATCH /api/users/{id}/active`
with `is_active: false`) deletes all of that user's refresh sessions in the same
transaction — a refresh cookie issued before deactivation can never mint new
access tokens, including after the account is reactivated.

**Querying** (example — find all reuse-detection events for a user):

```sql
SELECT created_at, ip_address, user_agent, metadata_json
FROM security_audit_log
WHERE event_type = 'auth.refresh_reuse_detected'
  AND target_user_id = ?
ORDER BY created_at DESC;
```

**HMAC verification** (optional, for forensic integrity): recompute the digest using the message format in `security_audit._build_digest` (`event_type|actor_user_id|actor_username|target_user_id|target_username|ip_address|user_agent|metadata_json|key_version`) and the key returned by `_audit_key()` (derived from `JWT_SECRET_KEY` when changed from the insecure default, falling back to `ADMIN_SECRET_TOKEN` — an unchanged-default JWT secret is treated as unset, see the #987-993-995 release note), then compare against the stored `hmac_sha256`.

### Service Accounts

Service accounts provide scoped, rotatable API keys for programmatic access (CI/CD, automation, server-to-server integrations).

**Key Properties:**
- API keys are prefixed `sak_` and stored as SHA-256 hashes (keys themselves are shown only once at creation)
- Keys are scoped to specific permissions and can be rotated without disrupting other keys
- Rotation keeps the old key valid until the new key is first used or 24 hours
  elapse, whichever comes first — so a lost rotation response is recoverable.
  Rotation is NOT a revoke: to invalidate a suspected-leaked key immediately,
  use Revoke

**Managing Service Accounts:**

| Action | How |
|--------|-----|
| Create | `POST /api/service-accounts` — returns the raw key once; store it securely |
| List | `GET /api/service-accounts` — shows metadata only, not keys |
| Rotate | `POST /api/service-accounts/{id}/rotate` — issues a new key; the old key stays valid until first use of the new key or 24h (see grace note above) |
| Revoke | `POST /api/service-accounts/{id}/revoke` — permanently invalidates the key |

**Route Authorization (sak_ key acceptance):**

Service accounts with the `documents:read` scope can authenticate to the following read routes using a Bearer token (`Authorization: Bearer sak_<key>`). The SA key is mapped to a superadmin-equivalent principal, bypassing per-vault scoping for read operations.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/documents` | List documents |
| GET | `/api/documents/{file_id}` | Fetch a single document |
| GET | `/api/documents/{file_id}/status` | Get document ingest status |
| GET | `/api/documents/{file_id}/raw` | Stream original document bytes |
| GET | `/api/documents/stats` | Get document/chunk statistics |
| POST | `/api/search` | Semantic search |
| GET | `/api/search/chunks/{chunk_id}/context` | Fetch chunk context |
| GET | `/api/tags/documents/{file_id}` | List tags for a document |
| GET | `/api/wiki/pages` | List wiki pages (any vault — see the global-read note) |
| GET | `/api/wiki/pages/{page_id}` | Fetch one wiki page (any vault) |
| GET | `/api/search/unified` | Unified cross-type search (wiki, documents, chat titles scoped to unowned sessions) |
| GET | `/api/mcp/tools` | List the read-only MCP-style tool allowlist (`retrieval`, `wiki_read`) |
| POST | `/api/mcp/tools/call` | Invoke one allowlisted read-only tool (`retrieval` for any vault, `wiki_read` for any page) |

Because the SA principal bypasses per-vault scoping for reads, the wiki and
MCP routes above return wiki content from **every** vault for a
`documents:read` key — the same global-read model the document and search
routes already had. Per-vault service-account entitlement is not
implemented (the `service_accounts` table carries scopes, not vault
bindings); the unified-search chat arm is the one exception and never
returns other users' chat-session rows to an SA key.

**MCP `retrieval` pages (#1348).** `retrieval` requires `query` and
`vault_id` and accepts three optional arguments; any other key, including
`top_k`, is a `400`.

- `max_bytes` caps the whole response body. The default and ceiling is 16384
  bytes. The minimum is the envelope floor, which `GET /api/mcp/tools`
  publishes as the schema `minimum`. Values outside that range are a `400`.
  The floor is the smallest budget that fits every fixed error result and
  one result whose chunk id is at most 128 bytes (the app generates far
  shorter ids). A stored row whose id is too long to fit even with an empty
  preview is skipped and counted under `omitted.budget`.
- `cursor` continues from a previous page (`result.metadata.cursor`). A
  cursor for another query or vault, or with an offset past the end of its
  result set, is a `400`. Argument validation, including the cursor's
  decoding and its query and vault binding, runs before the vault-read
  check, so a malformed or foreign cursor is a `400` even without read
  access. Only the `stale` and offset checks run after authorization.
- `open` takes a result's chunk id and returns that passage as a span
  bounded by the budget, with its source label and revision. Pass the page's
  `result.metadata.page_cursor` to get the label back. A missing chunk, a
  chunk in another vault and a chunk the caller cannot read all return the
  same `success: false`, `error: "match not found"` result. `open` applies
  the search page's visibility: a chunk of a document that is not `indexed`,
  or that is superseded, returns that same result. When the visibility
  lookup fails, nothing is hidden, as on the search page. The no-engine
  fallback, which has no visibility stage, applies none to `open` either.
  `GET /api/search/chunks/{chunk_id}/context` does not apply this filter. A
  fault in the vault-policy check during `open` returns `success: false`,
  `error: "retrieval unavailable"`. A readable match that cannot fit the
  budget even with an empty span returns `error: "match exceeds max_bytes"`.

Each result row has a byte-clipped `preview` and a `revision` (`file_hash`,
`chunk_hash8`). `score_type` is `distance`, `rerank`, `fts`, `positional`
(a neighbouring passage added by the retrieval window, whose `score` is a
1.0 placeholder rather than a distance) or `null`.

A `success: false` result names its `error` (`match not found`, `retrieval
unavailable` or `match exceeds max_bytes`) and may carry an empty
`metadata`. Check `success` first. For a successful result,
`result.metadata` reports:

- `status`: `complete`, `empty`, `incomplete` (retrieval degraded; `degraded`
  names why), `clipped` (the budget withheld rows or shortened a preview) or
  `stale`.
- `considered`, `unique_documents`, `eligible`, `offset`, `returned` and
  `remaining`, and `omitted`, a count per reason: `rank_cap`, `token_pack`,
  `group_dedup`, `rerank_cut`, `threshold`, `visibility`, `supersession` or
  `budget`.
- `next_action`: `continue`, `open_match`, `narrow_query`, `restart` or
  `none`.

On every page except `stale`, `considered == offset + returned + remaining +
sum(omitted)`. When the search itself failed (`degraded` includes
`search_error`), the searched rows are discarded and `considered` and
`unique_documents` are `0`.

Cursors are unsigned and hold no server state. A continuation runs the
search again, and if the ordered result list or the effective retrieval
settings changed, it returns `stale` with no rows and `next_action:
restart`. The `output` text no longer repeats the query.

Engine-path rows no longer carry `snippet`, `metadata`, `chunk_bbox` or a
top-level `file_hash`. This is a breaking change for MCP clients: read
`preview` and `revision.file_hash` instead. Rows from the no-engine fallback
changed too: they gain `preview`, `preview_clipped` and `revision`, report
`vault_id` as the requested integer and `file_id` as a string.

### Organization Invites

Organization invites allow admins to invite users via a token-based flow with expiry and revocation.

**Invite Properties:**
- Tokens are prefixed `inv_` and expire after a configurable window (default 7 days)
- Invites can be **resent** (new expiry) or **revoked** (immediate invalidation)
- Each invite is tied to the inviting organization
- The invite identifier must be the invitee's **username** — acceptance matches it against the invitee's username (user accounts have no email column). Email-form identifiers are rejected at creation unless they match an existing username, so a token that nobody can ever redeem is never minted. A username that does not exist yet may still be invited (the future user registers with that exact username to redeem)
- **Renaming a user keeps their invites consistent**: the rename re-binds the user's own pending invites to the new username (they stay redeemable by the renamed user) and revokes any pending invite already addressed to the new name. This lookup is **cross-organization by design** — an invite for another org addressed to the new username is revoked too, because leaving it alone would silently re-bind someone else's token to the renamed user

**Managing Invites:**

| Action | How |
|--------|-----|
| Create | `POST /api/organizations/{id}/invites` — returns the raw `inv_` token to share |
| List | `GET /api/organizations/{id}/invites` — shows all invites and their status |
| Resend | `POST /api/organizations/{id}/invites/{invite_id}/resend` — resets expiry; applies the same redeemability checks as create and returns **400** when the invite can no longer be redeemed (email-shaped identifier with no matching username, or the invitee's role has dropped below member) |
| Revoke | `POST /api/organizations/{id}/invites/{invite_id}/revoke` — invalidates token |
| Accept | `POST /api/organizations/invites/accept` — redeems the `inv_` token (no `{id}`) |

### Network Security

Deploy KnowledgeVault behind a reverse proxy for additional security layers:

**Option 1: Localhost Only (Safest)**
- Keep default configuration
- Access only from the same machine

**Option 2: Reverse Proxy with TLS**
```nginx
# nginx.conf
server {
    listen 443 ssl http2;
    server_name knowledgevault.example.com;
    # Must be larger than MAX_FILE_SIZE_MB to allow multipart overhead.
    client_max_body_size 125m;
    
    # TLS configuration
    ssl_certificate /etc/ssl/certs/knowledgevault.crt;
    ssl_certificate_key /etc/ssl/private/knowledgevault.key;
    
    # Optional: additional auth layer (beyond app-level JWT)
    auth_basic "KnowledgeVault";
    auth_basic_user_file /etc/nginx/.htpasswd;
    
    location / {
        proxy_pass http://localhost:9090;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

#### Subpath Deployment

For a subpath deployment such as `https://example.com/knowledgevault/`, configure these variables and rebuild the Docker image:

| Variable | Type | Purpose |
|----------|------|---------|
| `APP_ROOT_PATH` | Runtime env | Cookie paths and OpenAPI docs (backend) |
| `VITE_APP_BASENAME` | Build arg | Frontend base path and asset URLs |
| `VITE_API_URL` | Build arg (optional) | API URL override. Derived from `VITE_APP_BASENAME` when empty |
| `BACKEND_CORS_ORIGINS` | Runtime env | Allowed CORS origins for your domain |
| `FORWARDED_ALLOW_IPS` | Runtime env | Trusted proxy IPs for forwarded headers |
| `ALLOWED_HOSTS` | Runtime env | Allowed Host header values for TrustedHostMiddleware; health endpoints (`/health`, `/api/health`, `/api/healthz`) are exempt so probes without the probe hostname in `ALLOWED_HOSTS` keep working |

**Minimal configuration** (`.env` or environment):

```env
APP_ROOT_PATH=/knowledgevault
VITE_APP_BASENAME=/knowledgevault
BACKEND_CORS_ORIGINS=https://example.com
FORWARDED_ALLOW_IPS=172.16.0.0/12
```

> **Security:** `FORWARDED_ALLOW_IPS` must be the CIDR or IP of your **trusted
> reverse proxy** — never `*`. With `*`, uvicorn trusts `X-Forwarded-*` from any
> peer, making `X-Forwarded-For` and `X-Forwarded-Proto` attacker-controlled. The
> Docker bridge subnet (commonly `172.16.0.0/12`) is safe for a Docker-Compose
> deployment where the proxy runs in a sibling container; substitute the
> appropriate IP or CIDR for your environment (e.g. `10.0.0.5` for a host-level
> nginx). Only use `*` inside a trusted private network where untrusted clients
> cannot connect directly to port 9090.

`VITE_API_URL` is automatically derived as `/knowledgevault/api` when left empty. To set it explicitly (e.g., for a custom API gateway), add it to your config:

```env
VITE_API_URL=/knowledgevault/api
```

**Rebuild and restart** after changing build args:

```bash
docker compose build --no-cache
docker compose up -d
```

> **Important:** `VITE_APP_BASENAME` and `VITE_API_URL` are baked into the JavaScript bundle at Docker build time. Changing them at runtime has no effect — you must rebuild the image.

##### Changing the Prefix

To change from `/knowledgevault` to `/meridian` (or any path, including multi-segment like `/apps/meridian`):

1. Update `.env`:
   ```env
   APP_ROOT_PATH=/meridian
   VITE_APP_BASENAME=/meridian
   ```
2. Update your reverse proxy config to strip `/meridian` instead of `/knowledgevault`.
3. Rebuild: `docker compose build --no-cache`
4. Restart: `docker compose up -d`

##### Reverse Proxy Configuration

The reverse proxy **must strip the prefix** before forwarding to the container. The backend receives bare paths (`/api`, `/assets`, `/health`).

**NGINX:**

```nginx
location = /knowledgevault {
    return 301 /knowledgevault/;
}

location /knowledgevault/ {
    # Must be larger than MAX_FILE_SIZE_MB to allow multipart overhead.
    client_max_body_size 125m;
    proxy_pass http://knowledgevault:9090/;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 3600;
}
```

**Caddy:**

```caddyfile
handle_path /knowledgevault/* {
    reverse_proxy knowledgevault:9090
}
```

> `handle_path` strips the prefix automatically. No additional rewrite configuration is needed.

##### Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `Failed to load module script: MIME type "text/html"` | Docker image built without `VITE_APP_BASENAME` | Rebuild with `--build-arg VITE_APP_BASENAME=/yourprefix` (under Windows Git Bash, prefix the command with `MSYS_NO_PATHCONV=1` — MSYS otherwise rewrites the leading-slash value into a Windows path before docker sees it; see `docs/engineering/testing.md`) |
| 404 with "Proxy misconfiguration" message | Reverse proxy not stripping prefix | Add trailing `/` to `proxy_pass` (nginx) or use `handle_path` (Caddy). Note: the detection is case-sensitive — `APP_ROOT_PATH` must exactly match the casing of the path forwarded by the proxy. |
| SSE/streaming appears in bursts | nginx buffering enabled | Add `proxy_buffering off;` to nginx location block |
| Login/auth failures after prefix change | `APP_ROOT_PATH` doesn't match `VITE_APP_BASENAME` | Ensure both use the same prefix value |
| Blank page, no console errors | `VITE_APP_BASENAME` set but image not rebuilt | Run `docker compose build --no-cache` |

##### Deployment Compatibility Matrix

| Frontend Build | Backend Config | Proxy | Result |
|---------------|---------------|-------|--------|
| Root (default) | Root | None | Works |
| Prefixed | Prefixed (matching) | Stripping | Works |
| Root | Prefixed | Stripping | Assets 404 — rebuild frontend |
| Prefixed | Root | Stripping | Cookie/auth failures |
| Prefixed | Prefixed | Non-stripping | MIME errors, 404 diagnostic |

##### Multi-Instance Deployments

Multiple KnowledgeVault instances can share a domain using distinct prefixes (e.g., `/team-a` and `/team-b`). Cookies are scoped to each prefix path, preventing unintentional cross-instance interference. However, path-scoped cookies are not a strong security boundary — for actual tenant isolation, use separate domains.

**Option 3: VPN/Private Network**
- Deploy behind corporate VPN
- Use private subnet access controls

### Rate Limiting

KnowledgeVault uses `slowapi` for per-IP rate limiting. The default limits are:

| Endpoint | Limit |
|----------|-------|
| Chat endpoints | 30/minute |
| Search endpoints | 30/minute |
| Vault creation | 30/minute |
| Memory mutations | 30/minute |

**Multi-worker deployments:** The rate limiter stores its counters in Redis (the same `REDIS_URL` used for CSRF tokens and the embedding cache), so configured limits hold correctly when the app runs under multiple workers (e.g. `uvicorn --workers N`). If Redis becomes unreachable at runtime, the limiter falls back to per-worker in-memory counters, which weakens the effective limit by roughly the worker count until Redis recovers (slowapi re-probes with exponential backoff). When `REDIS_URL` is empty (e.g. CI), the limiter uses in-memory storage only.

**Trusting reverse proxy headers:** When deployed behind a reverse proxy, you may want the rate limiter to use the `X-Forwarded-For` header to identify clients instead of the direct connection IP. Set `TRUST_PROXY_HEADERS=true` in `.env`:

```env
TRUST_PROXY_HEADERS=true
```

> **Security note:** Only enable `TRUST_PROXY_HEADERS` when behind a trusted reverse proxy (nginx, Caddy, etc.) that you control. The direct connection IP is used by default to prevent IP spoofing.

### Reverse Proxy Purpose
- TLS termination (HTTPS)
- Optional additional authentication layer (e.g., Basic Auth for extranet access)
- Request rate limiting
- DDoS protection

> **Proxies or portals that block PATCH:** every PATCH route (user, role, active, password, organization,
> org member, vault member and group permission, profile, draft and
> chat-feedback edits) also accepts a plain `POST` on the same path with the
> same body, auth, CSRF, and rate limits. The web UI uses POST. API clients
> behind a proxy that rejects PATCH or `X-HTTP-Method-Override` should POST
> instead.

### File Upload Security

Upload restrictions are configured in the application. Monitor for:
- Large file uploads (>100MB)
- Executable file uploads
- Path traversal attempts

Binary formats (`.pdf`, `.docx`, `.xlsx`, `.xls`) are validated against their magic byte signatures at upload time. A file with a mismatched extension (e.g. a renamed executable with a `.pdf` extension) is rejected with HTTP 400 before being written to disk.

### Data Encryption

**At Rest:**
- Encrypt data directory at OS level
- Use LUKS (Linux), BitLocker (Windows), or FileVault (Mac)

**In Transit:**
- Use HTTPS with reverse proxy
- Example with Caddy:
```
knowledgevault.example.com {
    reverse_proxy localhost:9090
}
```

### Regular Security Tasks

- [ ] Review access logs monthly
- [ ] Update Docker images quarterly
- [ ] Rotate backup encryption keys annually
- [ ] Rotate `ADMIN_SECRET_TOKEN` and `JWT_SECRET_KEY` annually
- [ ] Audit user roles (superadmin/admin/member/viewer) quarterly
- [ ] Rotate JWT secret key when team members with admin access leave
- [ ] Audit service account keys quarterly — revoke any unused keys and rotate annually
- [ ] Audit org invites monthly — revoke expired or superseded invites

---

## Chat UX Features

### Per-Pane Error Boundaries (FR-017)

The chat workspace is divided into three isolated panes — Session Rail, Transcript, and Sources. Each pane runs in its own error boundary. If one pane encounters an unhandled error and crashes, the other two continue operating normally. A "Retry" button appears on the crashed pane to reset it without disrupting the rest of the session.

### KaTeX + Mermaid Rendering (FR-016)

Chat responses render LaTeX math (inline `$...$` and block `$$...$$`) and Mermaid diagrams directly in the message body. Mermaid diagrams are rendered with `securityLevel='strict'`, disabling scripts and external resource access.

Supported KaTeX contexts:
- **Inline math:** `$E = mc^2$`
- **Block math:** `$$\int_0^\infty e^{-x^2} dx$$`

Supported Mermaid diagram types: flowchart, sequence diagram, class diagram, state diagram, entity relationship diagram, gantt chart, pie chart, and others supported by the Mermaid `strict` mode.

### Inline Composer Controls (FR-018)

The message composer contains inline selectors for three per-session settings:

| Control | Description | Persistence |
|---------|-------------|-------------|
| **Temperature** | LLM creativity/randomness slider (0–1 scale) | Per session, wired to the LLM on every request |
| **Retrieval Mode** | Controls retrieval strategy (e.g., `thinking`, `instant`) | Per session |
| **Citation Mode** | Toggles citation display style | Per session |

Settings are stored with the session and restored when the session is reopened.

### Reconnecting Banner (FR-019)

When the SSE connection to the backend is lost during a streaming chat response, a prominent banner appears at the top of the chat pane:

- **Red banner:** Connection dropped unexpectedly (server error, network failure)
- **Amber banner:** Connection is being re-established (temporary outage)

The banner uses accessible color coding and labeling so it remains distinguishable even for users with color vision deficiencies. When connectivity is restored, the banner dismisses automatically.

### SSE Staged Progress (FR-015)

Before the first token of a streaming answer arrives, the UI displays a stage indicator showing the current RAG pipeline stage:

1. **Searching** — Query decomposition and vector retrieval in progress
2. **Reading** — Retrieved chunks are being read and scored
3. **Drafting** — Answer is being generated and streamed

Stage events arrive as SSE comments or a dedicated field before the answer token stream begins. The stage indicator updates in real time as the pipeline transitions between stages.

### Citation Confidence (FR-003/FR-004 Frontend)

Citations in chat responses include a confidence indicator:

- **Colored dots:** Green (high confidence), Amber (medium), Red (low/unverifiable)
- **Citation popover:** Clicking a `[S#]` citation opens a popover showing the exact source span, document name, and relevance score
- **Unverifiable claims:** When a sentence in the answer cannot be traced to a retrieved chunk, the sentence is flagged and listed separately in the RAG trace panel

---

## Troubleshooting

### Container Won't Start

**Check logs:**
```bash
docker compose logs --tail 50
```

**Common causes:**
1. Port conflict - Change PORT in .env
2. Permission denied - Fix data directory permissions
3. Out of disk space - Clean up old files

### Database Corruption

**Symptoms:** SQLite errors, missing data

**Recovery:**
1. Stop KnowledgeVault
2. Backup corrupted database
3. Attempt recovery:
   ```bash
   sqlite3 knowledgevault.db ".recover" | sqlite3 knowledgevault_recovered.db
   ```
4. Replace database:
   ```bash
   mv knowledgevault_recovered.db knowledgevault.db
   ```
5. Start KnowledgeVault

### Vector Search Not Working

**Check LanceDB:**
```bash
docker compose exec knowledgevault python -c "
import lancedb
db = lancedb.connect('/app/data/lancedb')
print('Tables:', db.list_tables().tables)
table = db.open_table('chunks')
print('Rows:', len(table))
"
```

**Rebuild if corrupted:**
1. Stop KnowledgeVault
2. Backup and remove lancedb directory
3. Restart - documents will be re-indexed

### Ollama Connection Issues

**Test connection:**
```bash
curl http://localhost:11434/api/tags
```

**Docker network issues (Linux):**
```bash
# Use host IP instead of host.docker.internal
OLLAMA_CHAT_URL=http://192.168.1.100:11434
```

### Performance Degradation

**Check for:**
- Large log files (rotate logs)
- Fragmented database (run VACUUM)
- Memory leaks (restart container)
- Too many documents (increase RAM or reduce RETRIEVAL_TOP_K)

### Reset to Clean State

**WARNING: This deletes all data!**

```bash
# Stop and remove containers
docker compose down

# Remove all data
rm -rf ./data/*

# Start fresh
docker compose up -d
```

---

## Quick Reference

### Essential Commands

```bash
# Start
docker compose up -d

# Stop
docker compose down

# Restart
docker compose restart

# View logs
docker compose logs -f

# Check health
curl http://localhost:9090/health

# Backup
tar -czf backup.tar.gz ./data .env

# Update
docker compose pull && docker compose up -d
```

### File Locations

| File | Path |
|------|------|
| Config | `./.env` (at project root) |
| Database | `{DATA_DIR}/app.db` |
| Vectors | `{DATA_DIR}/lancedb/` |
| Documents | `{DATA_DIR}/documents/` |
| Logs | stdout (`docker compose logs knowledgevault`) |

### Support Resources

- Main README: `README.md`
- Setup Guide: `docs/non-technical-setup.md`
- Draft Room Guide: `docs/draft-room.md`
- API Docs: `http://localhost:9090/docs`

## Inference budgets, telemetry and maintenance windows

Runtime controls for inference admission, telemetry and maintenance live in
`docs/operations.md` (Workstream E3, issue #518): per-device
`ADMISSION_*` budgets shared across processes, the measured
`GET /metrics` Prometheus surface with optional OTLP export, backup/restore
drills, and maintenance-window semantics (which routes stay reachable and
how flag toggles propagate). `TELEMETRY_ENABLED=false` makes the telemetry
surface fully inert. See that guide before changing budgets or running a
maintenance window.
