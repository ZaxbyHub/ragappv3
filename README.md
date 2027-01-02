# KnowledgeVault

A self-hosted web service for ingesting thousands of technical documents and interacting with them through natural language chat powered by RAG (Retrieval-Augmented Generation).

## Overview

KnowledgeVault enables you to:
- Upload and index documents in formats: docx, xlsx, pptx, pdf, csv, sql, txt, and code files
- Chat with your documents using AI-powered RAG responses
- Store and retrieve memories for persistent knowledge across sessions
- Search your knowledge base with semantic similarity
- Self-host everything on your own infrastructure with local LLMs

## Features

**[General Chat](docs/general-chat.md)** is a separate workspace for conversation, writing, coding and research with local models. Auto can check current public information through Donsetch. Users can keep projects and file versions or start a temporary chat. General Chat is disabled by default and has no access to vaults or memory.

| Feature | Description |
|---------|-------------|
| **Multi-Format Support** | Process Word, Excel, PowerPoint, PDF, CSV, SQL, and text documents |
| **Semantic Chunking** | Structure-aware document processing preserves tables and code blocks |
| **Vector Search** | LanceDB-powered semantic search with relevance scoring |
| **Memory System** | SQLite FTS5-backed memory storage with natural language retrieval |
| **Streaming Chat** | Real-time AI responses with source, wiki, and KMS citations (`[S#]`, `[W#]`, `[K#]`) |
| **Knowledge Management** | User-curated documentation entries per vault with FTS search; surfaced in chat as `[K#]` citations |
| **Document Content Search** | Full-text search across document body text, not just metadata |
| **Auto-Titling** | LLM-generated session titles from first message |
| **File Watcher** | Automatic detection and processing of new documents |
| **Email Ingestion** | Ingest documents via email with IMAP polling and vault routing |
| **Web UI** | Modern React interface with responsive three-zone chat workspace |
| **API Access** | Full REST API with OpenAPI documentation |
| **JWT Authentication** | Login, registration, token refresh with httpOnly cookie sessions |
| **Role-Based Access** | Superadmin, admin, member, viewer roles with route guards |
| **Multi-Tenancy** | Organization management with member CRUD |
| **Setup Wizard** | One-time admin account creation on first launch |
| **Citation Grounding** | Sentence-level source provenance with character offsets, surfaced per answer sentence |
| **Shared Embedding Cache** | Redis L2 embedding cache (cluster-wide) with in-process LRU L1 fallback; configurable TTL |
| **Citation Confidence** | Lexical-overlap confidence score per citation; unverifiable answer claims listed separately in the RAG trace |
| **Live Retrieval Benchmark** | Admin endpoint runs MRR/nDCG/recall against the live pipeline; runs persisted for trend tracking |
| **Query Decomposition** | Complex questions are automatically decomposed into distinct sub-queries via LLM; simple single-facet queries bypass decomposition and use standard retrieval |
| **Sub-Query RRF Fusion** | Per-sub-query independent retrieval with Reciprocal Rank Fusion (k=60) before answer distillation; single-facet queries are unchanged |
| **Per-Vault Enrichment Toggle** | Enable or disable enrichment per vault (file>vault>global precedence); `PUT /api/vaults/{id}/enrichment-toggle` |
| **Per-File Enrichment Toggle** | Enable or disable enrichment per document, overriding vault and global settings; `PUT /api/documents/{id}/enrichment-toggle` |
| **Prompt Versioning** | Versioned prompt store with admin lifecycle management (list/active/create/activate/recover); resolution order: org override > global active > built-in |
| **Per-Org Prompt Overrides** | Organizations can override the global active prompt version; `PUT/DELETE /api/organizations/{id}/prompt-override` |
| **A/B Prompt Variants** | Deterministic sticky user assignment to prompt A/B experiments with exposure tracking; `POST /api/prompts/ab-experiments`; chat responses tagged with prompt version and experiment metadata |
| **Per-Pane Error Boundaries** | Each chat pane (sessions, transcript, sources) is isolated — a crash in one pane does not take down others; a retry button resets the affected pane |
| **KaTeX + Mermaid Rendering** | Inline and block LaTeX math and Mermaid diagrams render in chat responses; Mermaid uses `securityLevel='strict'` |
| **Inline Composer Controls** | Temperature, retrieval-mode, and citation-mode selectors inline in the composer; settings persist per session and temperature is wired to the LLM |
| **Reconnecting Banner** | Prominent, severity-colored banner (red/amber) displayed on SSE connection loss; accessible labeling |
| **SSE Staged Progress** | Searching/Reading/Drafting stage events arrive before answer streams begin; visible stage indicator in the UI |
| **Citation Inspection & Confidence** | Click a citation to open a source-span popover; confidence shown as colored dots (green/amber/red); unverifiable claims listed separately in the RAG trace |
| **Feedback-Driven Re-Ranking** | User feedback (thumbs up/down on chat messages) adjusts retrieval ranking by ±0.10 per session, personalizing results over time |
| **Agentic RAG** | Multi-step retrieval via a tool registry and iterative planner; feature-flagged (`AGENTIC_RAG_ENABLED`), off by default |
| **Image Ingestion** | OCR and embedding of images within documents via optional Pillow + pytesseract dependencies |
## Architecture

### System Overview

```
+------------------+     +------------------+     +------------------+
|   React Frontend |---->|  FastAPI Backend |---->|   LanceDB Vector |
|   (Port 3000*)   |     |   (Port 9090)    |     |   Store          |
+------------------+     +------------------+     +------------------+
                               |                           |
                               |                    +------v------+
                               |                    |  SQLite     |
                               |                    |  Memories   |
                               |                    +-------------+
                               |
                        +------v---------------------------+
                        |  Ollama (External)               |
                        |  - Chat (your choice of model)   |
                        +----------------------------------+
                        |  Harrier TEI (harrier-embed)     |
                        |  - Embeddings (dense, 1024-dim)  |
                        +----------------------------------+

*Port 3000 is for development only. In Docker, the combined app runs on port 9090.
```

### Backend Structure

```
backend/app/
├── main.py                 # FastAPI entry point
├── lifespan.py             # Application lifecycle management
├── config.py               # Configuration settings
├── security/               # Authentication & authorization (package)
├── limiter.py              # Rate limiting
│
├── api/                    # REST API routes
│   ├── routes/
│   │   ├── chat.py         # Chat endpoints
│   │   ├── documents.py    # Document management
│   │   ├── search.py       # Search endpoints
│   │   ├── memories.py     # Memory management
│   │   ├── vaults.py       # Vault management
│   │   ├── groups.py       # Groups management (admin panel)
│   │   ├── settings.py     # App settings
│   │   ├── email.py        # Email ingestion
│   │   ├── health.py       # Health checks
│   │   └── admin.py        # Admin endpoints
│   └── deps.py             # Dependencies (DB, auth)
│
├── services/               # Business logic
│   ├── document_retrieval.py   # Document search & retrieval
│   ├── prompt_builder.py       # LLM prompt construction
│   ├── rag_engine.py           # RAG orchestration
│   ├── vector_store.py         # Vector DB operations
│   ├── embeddings.py           # Embedding generation
│   ├── document_processor.py   # File parsing & chunking
│   ├── memory_store.py         # Memory storage/retrieval
│   ├── file_watcher.py         # Directory monitoring
│   ├── llm_client.py           # LLM API client
│   ├── email_service.py        # IMAP email ingestion
│   ├── reranking.py            # Result reranking
│   └── ...                     # Additional services
│
├── models/                 # Data models
│   └── database.py         # Database schemas
│
├── middleware/             # FastAPI middleware
│   ├── logging.py          # Request logging
│   └── maintenance.py      # Maintenance mode
│
└── utils/                  # Utility functions
    ├── file_utils.py       # File operations
    └── retry.py            # Retry logic
```

### Technology Stack

| Component | Technology |
|-----------|------------|
| Frontend | React 18, TypeScript, Vite, shadcn/ui, Tailwind CSS |
| Backend | Python 3.11, FastAPI, Pydantic |
| Auth | JWT (access + httpOnly refresh cookies), Argon2id password hashing, revocable access tokens, service-account API keys |
| Vector DB | LanceDB (embedded) |
| Memory DB | SQLite with FTS5 |
| Document Processing | Unstructured.io |
| LLM Integration | Ollama API (OpenAI-compatible) |
| Deployment | Docker Compose |

## Quick Start

### Prerequisites

- Docker and Docker Compose installed
- Ollama installed and running (see Ollama Setup below)
- At least 8GB RAM (16GB+ recommended)
- An NVIDIA GPU reserved by the bundled embedding and reranker containers —
  CPU-only hosts run the CPU image override instead (see
  [CPU-only hosts](#cpu-only-hosts))

### 1. Clone and Configure

```bash
git clone <repository-url>
cd ragappv3
cp .env.example .env
```

Edit `.env` to match your setup:
```bash
# Required: Set your data directory
HOST_DATA_DIR=/path/to/your/data

# Required: Point chat at your own inference (no model ships with the
# system). Any OpenAI-compatible endpoint works — Ollama, LM Studio, vLLM,
# or a remote API:
OLLAMA_CHAT_URL=http://192.168.1.50:11434
CHAT_MODEL=gemma4:26b   # example — use the model YOUR endpoint serves
```

**Native Linux, before the first start:** the app container runs as uid 1000
and the Docker daemon creates a missing bind-mount source root-owned, so
create the data directory yourself and hand it to uid 1000 — using the same
path you configured above:

```bash
# default data directory (HOST_DATA_DIR unset):
mkdir -p data
sudo chown -R 1000:1000 data

# or, for a custom path such as HOST_DATA_DIR=/path/to/your/data:
mkdir -p /path/to/your/data
sudo chown -R 1000:1000 /path/to/your/data
```

Skip this and startup fails with a message naming the directory, the current
uid, and the owner uid, together with the ownership remediation.

### 2. Start Your Inference Endpoint

Meridian does not bundle or prescribe a chat model. Run your own endpoint on
any machine (it does not have to be the Docker host) and pull/serve your
chosen model there. For a local Ollama, for example:

```bash
ollama serve          # or install as a service
# then serve your chosen model on it, e.g.:
# ollama pull gemma4:26b
```

### 3. Start KnowledgeVault

```bash
docker compose up -d
```

Until `OLLAMA_CHAT_URL` + `CHAT_MODEL` are set (env or admin Settings →
Models), chat requests answer 409 with setup guidance; embeddings and
reranking work out of the box via the bundled TEI containers.

### 5. Access the Application

Open your browser to: `http://localhost:9090`

On first launch, you'll be redirected to the **Setup Wizard** (`/setup`) to create the initial superadmin account. After setup, log in with your credentials.

> **Security:** In production, set `JWT_SECRET_KEY` to a random value and change the default admin password immediately.

> **Startup order:** `knowledgevault` waits for the `harrier-embed` container
> to report healthy before starting (so the strict embedding-model check runs
> against a ready service). First boot downloads the embedder model; the
> healthcheck budget is roughly 120 s of download grace plus 5 probes at
> 30 s intervals (~270 s total). If the embedder is not healthy within that
> budget, compose ABORTS with `dependency failed to start` and
> `knowledgevault` is NOT started — its restart policy does not cover a
> dependency that never came up, so this does not recover by itself. Fix the
> embedder (check `docker compose logs harrier-embed`; a slow first download
> is the usual cause) and re-run `docker compose up -d`. Operators pointing
`OLLAMA_EMBEDDING_URL` at an external embedding endpoint (not the bundled
containers) can start the app without that gate:
`docker compose up -d knowledgevault --no-deps`.

## CPU-only hosts

The bundled `harrier-embed` and `reranker` containers run CUDA builds and
reserve an NVIDIA GPU. On a host without one, start with the CPU override:

```bash
docker compose -f docker-compose.yml -f docker-compose.cpu.yml up -d
```

The override swaps both services to the CPU build of text-embeddings-inference
(`cpu-latest`) and removes the GPU reservations (`!reset []` — required under
compose merge semantics; a plain empty list would keep the inherited devices).
The `!reset` tag needs **Docker Compose v2.19 or newer** (check with
`docker compose version`); older releases reject or mis-merge the file.
Models, ports, and healthchecks are unchanged, so startup gating and the app
behave identically. Expect meaningfully slower embedding/rerank throughput on
CPU. Before relying on this in production, pin the CPU image digest the same
way the shipped CUDA images are pinned (see the comments in
`docker-compose.cpu.yml`).

## Environment Setup

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | 9090 | Web server port |
| `HOST_DATA_DIR` | ./data | Host path for data persistence |
| `DATA_DIR` | /app/data | Container data path |
| `OLLAMA_EMBEDDING_URL` | http://harrier-embed:8080/v1/embeddings | Embedding service endpoint (TEI) |
| `OLLAMA_CHAT_URL` | *(empty — configure at setup)* | Thinking chat endpoint (any OpenAI-compatible server) |
| `INSTANT_CHAT_URL` | *(empty — optional)* | Instant chat endpoint (second, faster server) |
| `EMBEDDING_MODEL` | microsoft/harrier-oss-v1-0.6b | Embedding model name |
| `CHAT_MODEL` | *(empty — configure at setup)* | Thinking chat model name, as your endpoint knows it |
| `INSTANT_CHAT_MODEL` | *(empty — optional)* | Instant chat model name |
| `LLM_TOPOLOGY` | split | `split`: Thinking and Instant on separate endpoints. `unified`: one hybrid model (the Thinking pair) serves both modes, with reasoning switched off per request for Instant. Switches live; concurrency (admission) budgets regroup on restart |
| `THINKING_REASONING_CONTROL` / `INSTANT_REASONING_CONTROL` | auto | How each lane's chat template switches reasoning off: `auto` (by model family), `enable_thinking`, `reasoning`, or `none` |
| `THINKING_REASONING_EFFORT` | high | `reasoning_effort` sent on Thinking requests; empty omits it |
| `DEFAULT_CHAT_MODE` | thinking | Default mode for new chats (`thinking` or `instant`) |
| `LLM_MAX_CONNECTIONS` | 100 | Maximum HTTP connections in the LLM client pool (httpx.AsyncClient) |
| `LLM_MAX_KEEPALIVE_CONNECTIONS` | 50 | Maximum keep-alive connections in the LLM client pool |
| `INSTANT_INITIAL_RETRIEVAL_TOP_K` | 10 | Instant-mode initial retrieval candidate count |
| `INSTANT_RERANKER_TOP_N` | 4 | Instant-mode reranked document count |
| `INSTANT_MEMORY_CONTEXT_TOP_K` | 2 | Instant-mode memory context count |
| `INSTANT_MAX_TOKENS` | 4096 | Instant-mode completion token budget |
| `CHUNK_SIZE_CHARS` | 2000 | Document chunk size in characters (~500 tokens) |
| `CHUNK_OVERLAP_CHARS` | 200 | Chunk overlap in characters (~50 tokens) |
| `RETRIEVAL_TOP_K` | 12 | Number of chunks to retrieve for RAG context |
| `MAX_DISTANCE_THRESHOLD` | 0.75 | Maximum distance threshold for relevance (cosine: 0=identical, 1=orthogonal) |
| `LOG_LEVEL` | INFO | Logging level |
| `AUTO_SCAN_ENABLED` | true | Enable auto-scanning |
| `AUTO_SCAN_INTERVAL_MINUTES` | 60 | Scan interval |
| `IMAP_ENABLED` | false | Enable email ingestion |
| `IMAP_HOST` | - | IMAP server hostname |
| `IMAP_PORT` | 993 | IMAP server port (993 for SSL, 143 for non-SSL) |
| `IMAP_USE_SSL` | true | Use SSL/TLS for IMAP connection |
| `IMAP_USERNAME` | - | IMAP account username |
| `IMAP_PASSWORD` | - | IMAP account password |
| `IMAP_POLL_INTERVAL` | 60 | Email poll interval (seconds) |
| `USERS_ENABLED` | true | Enable multi-user JWT authentication |
| `JWT_SECRET_KEY` | change-me-... | Secret key for JWT signing (generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"`) |
| `JWT_ALGORITHM` | HS256 | JWT signing algorithm — one of `HS256`, `HS384`, `HS512` (exact case); any other value fails closed at the first token operation. Rotating the algorithm invalidates tokens minted under the previous one |
| `ADMIN_SECRET_TOKEN` | "" | Admin bootstrap/API token. **Required** when `USERS_ENABLED=true` (JWT mode) and when `USERS_ENABLED=false` (single-admin bearer-token mode) |
| `PARENT_RETRIEVAL_ENABLED` | `true` | Enable small-to-big context expansion (parent window retrieval) |
| `MULTI_SCALE_INDEXING_ENABLED` | `true` | Index two chunk sizes for broader recall without the previous three-scale write cost |
| `MULTI_SCALE_CHUNK_SIZES` | `768,1536` | Multi-scale chunk sizes. Existing deployments may keep `512,1024,2048` to preserve the prior indexing footprint |
| `INGESTION_LLM_MODE` | `instant` | Optional ingestion LLM client: `instant`, `thinking`, or `disabled` |
| `PARENT_WINDOW_CHARS` | `6000` | Total parent window size in characters (±3000 around matched chunk) |
| `NEW_DEDUP_POLICY` | `true` | Use group-aware dedup (caps per-doc chunks and distinct docs in results) |
| `PER_DOC_CHUNK_CAP` | `5` | Max chunks per document in retrieval results |
| `UNIQUE_DOCS_IN_TOP_K` | `5` | Max distinct documents in retrieval result set |
| `INDEX_REBUILD_DELTA` | `0.2` | Delete churn fraction (0–1) that triggers ANN index rebuild |
| `REUPLOAD_SAFE_ORDER` | `true` | Insert new chunks before deleting old on re-upload (eliminates zero-chunk window) |
| `MEMORY_DENSE_MIN_SIMILARITY` | `0.30` | Minimum cosine similarity for dense memory retrieval. Candidates below this score are discarded before prompt injection. Raise to reduce noise; lower to surface more memories. |
| `MEMORY_RRF_MIN_SCORE` | `0.005` | Minimum fused RRF score for hybrid memory retrieval. Candidates below this are discarded. |
| `MEMORY_CONTEXT_TOP_K` | `3` | Maximum number of memories injected into each prompt after relevance filtering. |
| `CHAT_RATE_LIMIT` | `30` | Maximum chat requests per minute per user (0 = unlimited) |
| `CHAT_MESSAGE_MAX_CHARS` | `20000` | Maximum length in characters of a live chat message (POST /api/chat and the final message of POST /api/chat/stream). Prior-turn history is not bounded. |
| `SEARCH_RATE_LIMIT` | `30` | Maximum search requests per minute per user (0 = unlimited) |
| `VAULT_CREATE_RATE_LIMIT` | `30` | Maximum vault creation requests per minute per user (0 = unlimited) |
| `MEMORY_MUTATION_RATE_LIMIT` | `30` | Maximum memory create/update/delete requests per minute per user (0 = unlimited) |
| `ACTIVE_USER_CACHE_TTL_SECONDS` | `30` | TTL in seconds for cached active-user lookups. Range 5–300. Lower values reduce stale-data window; higher values reduce database load on frequently-accessed endpoints. |
| `VECTOR_SEARCH_CONCURRENCY` | `32` | Maximum concurrent vector search operations (1-64). Controls search throughput under load. |
| `EMBEDDING_CACHE_TTL_SECONDS` | `604800` | TTL in seconds for shared Redis embedding cache entries (default 7 days). Redis is optional — falls back to in-process LRU cache when unavailable. |
| `EVAL_ENABLED` | `false` | Enable the `/api/eval/live` live retrieval benchmark endpoint (admin-only). |
| `SEARCH_SEMAPHORE_TIMEOUT_SECONDS` | `30.0` | Timeout in seconds for search semaphore acquisition (1.0-300.0). On timeout, `/search` and `/chat` endpoints return HTTP 503. |
| `KMS_ENABLED` | `true` | Master switch for the KMS (Knowledge Management) subsystem |
| `KMS_COMPILE_ON_INGEST` | `true` | Create/refresh a KMS document entry when a document finishes indexing |
| `WIKI_ENABLED` | `true` | Master switch for the wiki subsystem. When `false`, all wiki routes return HTTP 503. |
| `WIKI_COMPILE_ON_INGEST` | `true` | Enqueue a wiki compile job when a document finishes indexing (requires `WIKI_ENABLED=true`) |
| `WIKI_COMPILE_ON_QUERY` | `true` | Run wiki compile on-the-fly during chat queries (requires `WIKI_ENABLED=true`) |
| `WIKI_COMPILE_AFTER_INDEXING` | `true` | Trigger wiki compilation after background indexing completes (requires `WIKI_ENABLED=true`) |

### Data Directory Structure

```
data/                    # Host-side default (./data; compose binds it at /app/data)
├── uploads/              # [LEGACY] Legacy flat uploads directory (deprecated)
├── vaults/               # Vault-specific data directories
│   ├── 1/                # Vault directory (ID-based)
│   │   └── uploads/      # Per-vault upload directory
│   ├── 2/                # Vault 2
│   │   └── uploads/      # Uploads for vault 2
│   └── ...               # Additional vaults
├── documents/            # Documents (legacy, kept for compatibility)
├── library/              # Library files
├── lancedb/              # Vector database
│   └── chunks.lance/
└── app.db                # SQLite database
```

> **Logs:** the application writes structured JSON logs to **stdout** (there is no log file on disk). Docker captures them via the default `json-file` driver; retrieve them with `docker compose logs knowledgevault` (or `docker logs <container>`). Configure a Docker logging driver or redirect output if you need file-based persistence.

**Note:** The system stores uploads in vault-specific directories under the configured data directory (`./data/vaults/{vault_id}/uploads/` host-side; `/app/data/vaults/{vault_id}/uploads/` inside the container). On first startup, the system automatically migrates files from the legacy flat `uploads/` directory to vault-specific directories. Files are renamed with `.migrated` suffix to create a safe backup. If a file cannot be associated with a specific vault, the migration logs a warning and skips the file — vault_id must always be explicit.

## Ollama Models

### Recommended Models

#### Embedding Model

**microsoft/harrier-oss-v1-0.6b** (via HuggingFace TEI — pre-configured in docker-compose)
- 1024 dimensions
- 32K token context
- Served by the `harrier-embed` TEI service (auto-downloaded on first start)
- No Ollama required for embeddings

#### Chat Models

Nothing is preconfigured — bring your own endpoint and model. Any
OpenAI-compatible server works (Ollama, LM Studio, vLLM, llama-server, or a
remote API), and inference can live on a different machine than the app.
If you serve chat yourself, these are current local-serving families and
their honest footprints (sizes read from the Ollama library, Sept 2026;
see [docs/gpu-host-layouts.md](docs/gpu-host-layouts.md) for the
multi-GPU placement guide):

| Model | Download | Context | Notes |
|-------|----------|---------|-------|
| gemma4:26b | 19 GB | 256K | MoE (4B active); strongest local choice; wants a 24 GB card or reduced context on 16 GB |
| gemma4:12b | 7.6 GB | 256K | Comfortable on a 16 GB card |
| qwen3.5:9b | 6.6 GB | — | Current general-purpose pick; fits almost anywhere |
| minicpm5-2b | ~2 GB (Q4) | 131K | Instant-mode class; tiny and fast |

```bash
# Example: serve chat locally with Ollama, then point the app at it
ollama pull gemma4:26b
```

### Verifying Connections

```bash
# Test Ollama (chat) is running
curl http://localhost:11434/api/tags

# Test Harrier embedding service (TEI)
curl http://localhost:8080/health

# Test embedding endpoint
curl http://localhost:8080/v1/embeddings \
  -H "Content-Type: application/json" \
  -d '{"model": "microsoft/harrier-oss-v1-0.6b", "input": "test"}'
```

## Troubleshooting

### Container Won't Start

**Problem:** `docker compose up` fails

**Solutions:**
```bash
# Check Docker is running
docker info

# Check port availability
lsof -i :9090  # macOS/Linux (backend)
lsof -i :8080  # macOS/Linux (harrier-embed)
netstat -ano | findstr :9090  # Windows

# View logs
docker compose logs knowledgevault
```

### LLM Unavailable Error

**Problem:** Health check shows "LLM unavailable"

**Solutions:**
1. Verify Ollama is running: `ollama list`
2. Check Ollama URL in `.env` matches your setup
3. For Linux, use host IP instead of `host.docker.internal`:
   ```bash
   OLLAMA_CHAT_URL=http://192.168.1.100:11434
   ```

### Documents Not Processing

**Problem:** Uploaded files stay in "pending" status

**Solutions:**
1. Check logs: `docker compose logs -f knowledgevault`
2. Verify file format is supported
3. Check disk space in data directory
4. Restart container: `docker compose restart`

### Out of Memory

**Problem:** Container crashes during document processing

**Solutions:**
1. Reduce `CHUNK_SIZE_CHARS` in `.env` (e.g., 1000)
2. Process fewer files at once
3. Increase Docker memory limit
4. Use smaller chat model

### Slow Responses

**Problem:** Chat responses are very slow

**Solutions:**
1. Use a smaller/faster chat model
2. Reduce `RETRIEVAL_TOP_K` in `.env`
3. Adjust `MAX_DISTANCE_THRESHOLD` to filter results (lower = more strict)
4. Ensure Ollama has GPU access if available

## Upgrading

### Upgrading from v1.1.0 or any pre-#353 store (embedding identity fail-closed)

If your data directory was created by v1.1.0 or any version before the embedding
identity sidecar landed (#353, resolving #220), the vector store intentionally
**fails closed** on the first boot after upgrading: chat and search return
**503 "Embedding model mismatch — admin reindex required"** because the stored
index predates embedding-model identity tracking, and serving it against an
unknown model would silently corrupt retrieval. This is by design.

To clear it, start a full reindex. The route is admin- and CSRF-protected
(double-submit: fetch a token, send the cookie it sets plus the same value as
an `X-CSRF-Token` header), and it takes a JSON body — `vault_id` omitted means
all vaults:

```bash
# 1) Fetch a CSRF token (prints {"csrf_token": "..."} and saves the matching
#    cookie into kv.cookies)
curl -s -c kv.cookies http://localhost:9090/api/csrf-token

# 2) Start the reindex. <admin token> is the access_token from
#    POST /api/auth/login, or ADMIN_SECRET_TOKEN when USERS_ENABLED=false.
#    Returns immediately: {"job_id": 1, "status": "pending", "vault_id": null}
curl -X POST http://localhost:9090/api/documents/reindex \
  -H "Authorization: Bearer <admin token>" \
  -H "X-CSRF-Token: <csrf token>" -b kv.cookies \
  -H "Content-Type: application/json" \
  -d '{}'

# 3) Poll the job (the same bearer header) until "status": "completed".
# The job-status GET is read-only: no CSRF handshake and no cookie are
# needed, the admin bearer is sufficient.
curl -H "Authorization: Bearer <admin token>" \
  http://localhost:9090/api/documents/reindex/jobs/<job_id>
```

The POST returns immediately with a `job_id`; the background job re-embeds
every vault into a fresh index and records the embedding identity, and chat
and search come back up once its status reaches `completed`. (The Harrier
dimension-change migration below is the heavier, offline variant of the same
re-index requirement.)

One caveat: the job only re-embeds files whose status is `indexed` or `error`.
A store with no such rows reports `completed` with `"processed": 0` **without**
recording an identity, so the 503 persists and re-running changes nothing — in
that case use the offline migration script below, which replaces the index
(keeping a timestamped rollback copy of the previous one — see below; the
next start records the identity on the fresh table).

### Embedding Dimension Change (Harrier Migration)

If you are upgrading from a version that used BGE-M3 (768-dim) embeddings to Harrier
(`microsoft/harrier-oss-v1-0.6b`, 1024-dim), **existing documents are not automatically
re-indexed**. The LanceDB vector store cannot be converted in-place because embeddings are
dimension-incompatible.

**Symptom:** Chat returns no document results or the `/api/health?deep=true` response
includes `"stale_embeddings": true` in the `vector_store` section.

**Prerequisites:** run these from the repo root with the backend
dependencies installed — the script needs the `lancedb` package to read
the index (`pip install -r backend/requirements-lock.txt`). On a fresh
deployment where neither path exists yet the script exits 7 (nothing to
migrate) — that is expected.

**Required steps:**

```bash
# 1. Backup your data before proceeding
cp -r /your/data/dir/lancedb /your/data/dir/lancedb.bak
cp /your/data/dir/app.db /your/data/dir/app.db.bak

# 2. Stop the application — the script refuses to run while another
#    process holds the database
docker compose stop knowledgevault

# 3. Run the migration script to clear stale embeddings
#    (dry-run first to see what will change). Pass the paths as seen from
#    the host — with the default HOST_DATA_DIR unset that is ./data/...;
#    adjust if you configured a custom HOST_DATA_DIR.
python scripts/migrate_embeddings.py --dry-run \
    --lancedb-path ./data/lancedb --sqlite-path ./data/app.db

# 4. Run the actual migration — this resets file statuses to pending,
#    then replaces the LanceDB index: the previous index is preserved as a
#    timestamped rollback directory next to the live one (see the run
#    summary) and the live directory is recreated empty. The reset runs
#    first so a crash or a locked database leaves the old vectors intact
#    instead of stranding 'indexed' rows over an empty index.
python scripts/migrate_embeddings.py \
    --lancedb-path ./data/lancedb --sqlite-path ./data/app.db

# 5. Start the application — the background processor will re-index all files
docker compose start knowledgevault
```

The background processor automatically re-embeds all files with `status='pending'`.
Depending on the number of documents and your hardware, this may take several minutes.

Rollback directories (`<index-dir-name>.rollback-YYYYMMDD-HHMMSS` — e.g.
`lancedb.rollback-...` when the directory is named `lancedb`) accumulate next
to the live index until you remove them manually once the rebuilt index is
verified (`scripts/cleanup_backups.py` does not manage them). A rollback
directory holds the previous index's full contents — including all document
chunk text — is NOT covered by in-app document/vault deletion, and each
migration/reset run leaves one more full-size copy, so rebuilding temporarily
needs space for BOTH indexes and repeated runs grow the volume until you
delete the rollback directories yourself.

If a migration run is interrupted (crash, Ctrl-C, lock error), re-run the
script **before** restarting the application: after the status reset, an app
boot against the still-old-dimension index would fail every re-embed and
leave files in `error`/retry states that no recovery sweep picks up. Because
the replacement renames (rather than deletes) the index, there is no
partially-deleted state: the previous index survives under its live name or
its rollback name. If the interruption landed between the rename and the
recreation, the rollback directory printed by that run is the recovery copy —
recreate the live directory (or rename the rollback directory back) and
re-run; renaming the rollback directory back restores the index only, so
re-running the script afterwards is the documented completion path.

**Health check after migration:**

```bash
# Verify embedding dimension is correct.
# Since issue #551, deep=true requires authentication: send the monitoring
# API key (HEALTH_CHECK_API_KEY) or an authenticated user session.
# (The ${VAR:?...} guard below requires bash/zsh; in PowerShell inline the
# key value instead, e.g. -H "X-API-Key: <your-key>".)
curl -H "X-API-Key: ${HEALTH_CHECK_API_KEY:?set HEALTH_CHECK_API_KEY}" \
  "http://localhost:9090/api/health?deep=true" | jq .vector_store
# Expected: {"ok": true, "rows": <N>, "stale_embeddings": null or absent}
```

> **Note:** `scripts/migrate_embeddings.py` is safe to run multiple times. On a clean
> deployment (no existing LanceDB data and no indexed files), it is a no-op, and a re-run
> after an interrupted migration detects the leftover state (empty index with files still
> marked `indexed`/`partial`) and repairs it by re-queuing those files for re-indexing.
> The script refuses (instead of destroying data) with these exit codes:
> **3** — the stored dimension cannot be read on a non-empty index; **4** — the
> configured `EMBEDDING_DIM` cannot be loaded; **5** — another process holds the
> database, the database is unreadable/corrupt at the writer probe, or the
> claimed-id identity probe itself could not read the SQLite database (a probe
> failure is a refusal, never a pass); **6** — the
> database is unreadable/corrupt during repair detection (restore `app.db` from your
> backup); **7** — neither the `--lancedb-path` nor the `--sqlite-path` exists (wrong
> paths — typically container-side DATA_DIR paths used from the host);
> **8** — an unsafe reset/wipe path (dry runs included): the resolved
> LanceDB path contains or equals the SQLite database's parent, or the SQLite
> file is unusable: missing, no `files` table, a `files` table without
> the reset contract's core columns (`id`, `status`), an obvious backup copy
> such as `app.db.bak`
> (rotated and `.copy` names like `app.db.bak.1`, a file directly inside a
> `backups/` directory, and a path that resolves to one
> included), or rows claiming vectors that
> share no file id with the index's chunks (a database that does not
> describe this index). These are heuristics, not proof of identity: a
> byte-identical copy of the live database under a live-looking name, or
> another deployment's database whose file ids happen to overlap this
> index's (ids number from 1 in every deployment), passes them — always
> point `--sqlite-path` at the live file. When the migration does run, the
> wipe preserves the previous index as a timestamped rollback directory, so
> even a passed-heuristic wrong database leaves a recoverable copy instead
> of destroying the index.
> A database where NO rows claim vectors gets a loud WARNING (live run
> and dry-run) instead (that state is indistinguishable from the
> documented re-run after an interrupted migration). Pass `--force` to
> override exits 3 and 4 only; the lock/corruption/wrong-path refusals
> (5, 6, 7 and 8) always stop the run.
>
> `scripts/reset_embeddings.py` (configured via `DATA_DIR`; no CLI flags)
> refuses with **exit 8** — naming both the SQLite path and the LanceDB
> path — when the configured database cannot be the application database:
> missing, a directory, an obvious backup copy (`app.db.bak`, a
> `backups/` parent — the same tokens migrate refuses), a lock-shaped or
> permission failure while opening it, corruption, no `files` table, or a
> `files` table without the core `id`/`status` columns. It also refuses with
> exit 8 before resetting or renaming when LanceDB's resolved path contains
> or equals the SQLite database's parent, or when a live writer holds the
> SQLite write lock (with stop-the-application guidance). Exit 8 is dual-use: after
> the reset commits, a rollback preservation failure (rename/recreate)
> also exits 8 and names the rollback copy; migrate's equivalent
> preservation failures exit 5 through `main()`.

---

## API Endpoints

### Health & Status

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/health` | Service health status |
| GET | `/api/healthz` | Lightweight readiness probe — returns 503 if critical services (db, vector store, embedding) are not initialised, if the startup database migration failed, if the upload migration failed at startup, if the vector store is not ready (embedding-model mismatch) unless a staged rebuild is serving the previous generation (then 200 with warnings), or if the DB pool recently saturated; reports an enabled maintenance flag as a non-blocking warning; suitable for Kubernetes readiness probes |

### Authentication

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/auth/setup-status` | Check if initial admin setup is needed |
| POST | `/api/auth/register` | Register new user, returns JWT for auto-login |
| POST | `/api/auth/login` | Login with username/password (returns JWT); transparently upgrades legacy bcrypt hashes to Argon2id |
| POST | `/api/auth/refresh/logout` | Browser sign-out with the scoped refresh cookie. Check `general_chat_revoked` for confirmation. See [sign-out and recovery](docs/general-chat.md). |
| POST | `/api/auth/logout` | Legacy sign-out. A scoped refresh cookie may be unavailable on this path. |
| POST | `/api/auth/refresh` | Refresh access token using httpOnly cookie |
| GET | `/api/auth/me` | Get current authenticated user profile |
| PATCH | `/api/auth/me` | Update current user profile (full_name only; use POST /change-password for password) |
| POST | `/api/auth/change-password` | Change current user's password (requires fingerprint-bound access token). Changing the password bumps the `password_changed_at` epoch, invalidating all previously-issued access tokens — users must re-authenticate. |
| DELETE | `/api/auth/refresh/sessions` | Revoke the signed-in user's other sessions and keep the current session |

### Service Accounts

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/service-accounts` | Create a service account and issue a scoped API key (`sak_` prefix) |
| GET | `/api/service-accounts` | List service accounts for the current org |
| POST | `/api/service-accounts/{id}/rotate` | Rotate a service account's API key (old key invalidated immediately) |
| POST | `/api/service-accounts/{id}/revoke` | Revoke a service account and invalidate its API key |

> **Note:** SA keys with `documents:read` scope authenticate to 8 read routes (list/fetch documents, document status, document raw bytes, document stats, search, chunk context, document tags) via `Authorization: Bearer sak_<key>`. The SA principal is mapped to superadmin-equivalent read access, bypassing per-vault scoping.

### Users (Admin)

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/users/` | List all users (admin+) |
| PATCH | `/api/users/{id}` | Update user details — username, full name, role (admin+; actual role changes require superadmin) |
| PATCH | `/api/users/{id}/role` | Change a user's role (superadmin only) |
| PATCH | `/api/users/{id}/active` | Activate or deactivate a user (admin+) |
| DELETE | `/api/users/{id}` | Delete user (superadmin only) |

### Organizations

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/orgs/` | List all organizations |
| POST | `/api/orgs/` | Create organization |
| GET | `/api/orgs/{id}` | Get organization details |
| PUT | `/api/orgs/{id}` | Update organization |
| DELETE | `/api/orgs/{id}` | Delete organization |
| POST | `/api/orgs/{id}/members` | Add member to organization |
| DELETE | `/api/orgs/{id}/members/{user_id}` | Remove member from organization |
| POST | `/api/orgs/{id}/invites` | Create an organization invite (returns expiring `inv_` token) |
| POST | `/api/orgs/{id}/invites/{invite_id}/resend` | Resend an existing invite |
| POST | `/api/orgs/{id}/invites/{invite_id}/revoke` | Revoke an invite (invalidates token immediately) |
| GET | `/api/orgs/{id}/invites` | List all invites for an organization |
| POST | `/api/orgs/{id}/invites/accept` | Accept an organization invite using an `inv_` token |

### Groups

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/groups/` | List all groups (admin+) |
| POST | `/api/groups/` | Create a new group (admin+) |
| GET | `/api/groups/{id}` | Get group details (admin+) |
| PUT | `/api/groups/{id}` | Update group (admin+) |
| DELETE | `/api/groups/{id}` | Delete group (admin+) |
| GET | `/api/groups/{id}/members` | List group members (admin+) |
| PUT | `/api/groups/{id}/members` | Replace group members (admin+) |
| GET | `/api/groups/{id}/vaults` | List vaults accessible by group (admin+) |
| PUT | `/api/groups/{id}/vaults` | Replace group vault access (admin+) |

### User-Group Associations

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/users/{id}/groups` | Get user's group memberships (admin+) |
| PUT | `/api/users/{id}/groups` | Replace user's group memberships (admin+) |

### Vault-Group Associations

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/vaults/{id}/groups` | Get groups with vault access |
| PUT | `/api/vaults/{id}/groups` | Replace vault group access |

### Chat Sessions

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/chat` | Non-streaming chat |
| POST | `/api/chat/stream` | Streaming chat (SSE) |
| GET | `/api/chat/sessions` | List all sessions (with message count) |
| GET | `/api/chat/sessions/{id}` | Get session with messages |
| POST | `/api/chat/sessions` | Create new session |
| POST | `/api/chat/sessions/{id}/messages` | Add message to session |
| PATCH | `/api/chat/sessions/{id}/messages/{message_id}/feedback` | Set or clear message feedback (`"up"`, `"down"`, or `null`) |
| PUT | `/api/chat/sessions/{id}` | Update session title |
| DELETE | `/api/chat/sessions/{id}` | Delete session (CASCADE deletes messages) |

Feedback is stored as the current user's signal on owned chat sessions. Non-admin users need vault write access and may only change feedback for sessions they own; admins and superadmins may moderate feedback on any session they can write. Legacy ownerless sessions keep the vault-write policy.

### Documents

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/documents` | List documents. Query params: `search` (filename substring), `status` (e.g. `indexed`), `page`, `per_page` |
| GET | `/api/documents/stats` | Document statistics |
| POST | `/api/documents/upload` | Upload file(s) |
| POST | `/api/documents/scan` | Trigger directory scan |
| DELETE | `/api/documents/{id}` | Delete document |

### Search

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/search` | Semantic search |
| POST | `/api/search/chunks` | Search document chunks |

### Memories

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/memories` | List the memories visible to you (your own personal memories never appear to anyone else) |
| GET | `/api/memories/search` | Search memories |
| POST | `/api/memories` | Create memory (`scope`: `personal`, `vault`, or `global`) |
| PUT | `/api/memories/{id}` | Update memory (including its scope) |
| DELETE | `/api/memories/{id}` | Delete memory |

Every memory has a scope (#1168): **personal** memories are used only in
answers to their author, and nobody else — admins included — can list,
search, edit, or delete them; **vault** memories are used in answers to
everyone who can read their vault (creating one needs vault `write`,
deleting one needs vault `admin`); **global** memories have no vault and
are admin-only. See `docs/admin-guide.md` ("Memory scope") for the full
rules.

### Settings

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/settings` | Get settings |
| POST | `/api/settings` | Apply settings update |
| PUT | `/api/settings` | Update settings |
| GET | `/api/settings/connection` | Test authenticated model service connections (infra URLs redacted for non-admin callers) |

### API Documentation

Interactive API docs available at: `http://localhost:9090/docs`

OpenAPI schema: `http://localhost:9090/openapi.json`

### Source Citations

Chat responses include source citations in the following format:

```
The answer is based on [Source: filename.pdf].
```

Sources are returned in the SSE `done` event and include:
- `id` - Unique source identifier
- `filename` - Original document filename
- `score` - Relevance score (0-1, lower is better for distance)
- `score_type` - Scoring method: `distance`, `rerank`, or `rrf`

Use `getRelevanceLabel(score, score_type)` to display descriptive relevance labels:
- `distance`: "Exact" (0-0.2), "High" (0.2-0.4), "Medium" (0.4-0.6), "Low" (0.6+)
- `rerank`: "Relevant", "Somewhat Relevant", "Marginal"
- `rrf`: Rank position (1st, 2nd, 3rd, etc.)

## Frontend Usage

### Navigation

The web interface uses a navigation rail with six sections:

1. **Chat** - Ask questions about your documents
2. **Search** - Find specific content in your knowledge base
3. **Documents** - Upload and manage documents
4. **Memory** - View and manage stored memories
5. **Vaults** - Manage vault-specific settings and members
6. **Settings** - Configure application settings

Admin users also have access to:
- **Admin > Users** (`/admin/users`) - Manage user accounts, roles, and active status
- **Admin > Organizations** (`/admin/organizations`) - Manage organizations and members

### Authentication

KnowledgeVault supports JWT-based browser authentication with httpOnly refresh cookies.

**First-Time Setup:**
1. On first launch, the app redirects to `/setup`
2. Create the initial superadmin account (username, password)
3. After setup, the system switches to JWT auth mode

**Login:**
- JWT mode: Enter username and password on the login page
- Single-admin token mode: send `Authorization: Bearer <ADMIN_SECRET_TOKEN>` to API endpoints when `USERS_ENABLED=false`
- Sessions persist across browser refreshes via httpOnly refresh cookies

**User Roles:**

| Role | Permissions |
|------|-------------|
| **Superadmin** | Full access: manage users, orgs, delete any user |
| **Admin** | Manage users (create member/viewer accounts, activate/deactivate), orgs |
| **Member** | Standard access: chat, documents, search, memory |
| **Viewer** | Read-only access to chat and search |

**Profile Management:**
- Update display name and change password at `/profile`
- Password must be at least 8 characters

**Route Protection:**
- All app routes require authentication via `ProtectedRoute`
- Admin routes use `AdminGuard` (admin + superadmin)
- Unauthenticated users are redirected to login with return URL preserved

### Chat Interface

The chat interface provides a three-zone workspace layout:

1. **Session Rail** (left) - Browse and manage chat sessions
   - Search sessions by title or content
   - Pin important sessions for quick access
   - Grouped by time: Today, Yesterday, This Week, Older
   - Inline rename, pin/unpin, and delete actions

2. **Transcript Pane** (center) - View and send messages
   - Real-time streaming AI responses
   - Inline citation chips linking to source documents
   - Evidence strip showing cited sources with relevance badges
   - Hover actions: copy, retry, debug

3. **Right Pane** (right) - View sources and evidence
   - Relevance-ranked source documents
   - Relevance scoring using `getRelevanceLabel()` (distance/rerank/rrf)
   - Workspace tab for session management
   - Resizable on desktop, bottom sheet on mobile

**Mobile Layout:**
- Session rail slides in from left as a Sheet
- Right pane slides up from bottom (75vh, or 95vh for workspace tab)
- Tap citation chips to open source in evidence panel

**Auto-Titling:**
- New chat sessions are automatically titled using LLM
- Generates 3-6 word titles from the first message
- Runs as background task (non-blocking)
- Manual rename overwrites auto-generated title permanently

### Document Upload

**Method 1: Web Upload**
1. Go to Documents page
2. Click "Upload" or drag files onto the drop zone
3. Files are automatically processed and indexed

**Method 2: Direct File Placement**
1. Place files in `data/vaults/{vault_id}/uploads/` (e.g., `data/vaults/1/uploads/`)
2. Click "Scan Directory" on Documents page
3. Or wait for auto-scan (if enabled)

### Search

1. Go to Search page
2. Enter search query
3. Use filters to narrow results:
   - File type
   - Date range
   - Relevance threshold
4. Click results to view source context

### Memory Management

1. Go to Memory page to view the memories you can see in the selected vault
2. When adding a memory, choose who can use it — this choice is required:
   **Only me (personal)**, used only in answers to you, or **This vault**,
   used in answers to everyone who can read the vault (needs write access;
   with read-only access you can add personal memories only)
3. Use search to find specific memories
4. Click edit icon to modify
5. Click delete icon to remove
6. Memories are automatically used in chat context, within their scope
7. Deleting a vault deletes its vault memories and keeps personal memories
   for their authors, detached from the deleted vault; the delete dialog
   shows both counts before you confirm

## Development

### Backend Development

There are two loops. Pick one — do not run both at once (both bind host port 9090).

#### Container-only loop (full stack, including the app)

```bash
docker compose up -d

# View logs
docker compose logs -f knowledgevault
```

#### Native-backend loop (live-reload backend, containerized dependencies)

Start only the dependency services — not the app container, which would take
host port 9090:

```bash
docker compose up -d redis harrier-embed reranker

# Run the backend natively (see CONTRIBUTING.md for the venv setup)
cd backend
uvicorn app.main:app --host 0.0.0.0 --port 9090 --reload
```

Tests run natively from `backend/`, never inside the container: the runtime
image excludes `backend/tests/` and installs no pytest.

```bash
cd backend
python -m pytest tests/
```

### Frontend Development

```bash
cd frontend
npm install
npm run dev
```

#### Chat Workspace Components

The three-zone chat workspace is built from these key components:

| Component | Path | Description |
|-----------|------|-------------|
| `ChatShell` | `src/pages/ChatShell.tsx` | Main layout with responsive sheets |
| `SessionRail` | `src/components/chat/SessionRail.tsx` | Session list with search/pin/group |
| `TranscriptPane` | `src/components/chat/TranscriptPane.tsx` | Message list and composer |
| `AssistantMessage` | `src/components/chat/AssistantMessage.tsx` | Citation chips, evidence strip, actions |
| `RightPane` | `src/components/chat/RightPane.tsx` | Sources and workspace tabs |
| `useChatShellStore` | `src/stores/useChatShellStore.ts` | Session rail, right pane state |

#### Auth Components

| Component | Path | Description |
|-----------|------|-------------|
| `useAuthStore` | `src/stores/useAuthStore.ts` | Zustand auth store: user, JWT tokens, login/logout/refresh |
| `ProtectedRoute` | `src/components/auth/ProtectedRoute.tsx` | Route guard — redirects to `/setup` or `/login` |
| `RoleGuard` | `src/components/auth/RoleGuard.tsx` | Role-based access (accepts `allowedRoles` array) |
| `AdminGuard` | `src/components/auth/RoleGuard.tsx` | Convenience wrapper for admin + superadmin |
| `SuperAdminGuard` | `src/components/auth/RoleGuard.tsx` | Convenience wrapper for superadmin only |
| `SetupPage` | `src/pages/SetupPage.tsx` | First-time admin account creation wizard |
| `LoginPage` | `src/pages/LoginPage.tsx` | JWT username/password login |
| `RegisterPage` | `src/pages/RegisterPage.tsx` | User registration form |
| `ProfilePage` | `src/pages/ProfilePage.tsx` | User profile and password change |
| `AdminUsersPage` | `src/pages/AdminUsersPage.tsx` | Admin user management (role/active/delete) |
| `OrgsPage` | `src/pages/OrgsPage.tsx` | Organization management with member CRUD |

### Building Production Images

```bash
docker compose -f docker-compose.yml build
docker compose -f docker-compose.yml up -d
```

## Documentation

### Feature Guides

- **[Email Ingestion](docs/email-ingestion.md)** - Ingest documents via email with IMAP polling and automatic vault routing
- **[Draft Room](docs/draft-room.md)** - Private, vault-grounded drafting workspace with a fact-checked review gate and promotion into the vault

### Administration

- **[Admin Guide](docs/admin-guide.md)** - Administrative tasks and configuration
- **[Release Process](docs/release.md)** - Deployment and release procedures
- **[Non-Technical Setup](docs/non-technical-setup.md)** - Setup guide for non-technical users

### Contributing

- **[Contributing Guide](CONTRIBUTING.md)** - Setup, branch/commit/PR conventions, and how to run CI gates locally
- **[Engineering Conventions](docs/engineering/conventions.md)** & **[Testing Policy](docs/engineering/testing.md)** - Codebase conventions for contributors and AI agents

## License

No license file present. Add LICENSE file or update this section as needed.

## Support

- Documentation: See `docs/` directory
- Issues: Create an issue in the repository
- Admin Guide: See `docs/admin-guide.md`
- Non-Technical Setup: See `docs/non-technical-setup.md`
