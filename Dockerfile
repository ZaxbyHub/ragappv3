# Stage 1: Build Frontend
# Pinned to node 22.22 (current LTS line; node 20 is EOL since 2026-04-30) to match
# CI (ci.yml node-version "22.22.2") so a green CI run proves the shipped image
# builds. Parity across this FROM, frontend/Dockerfile, ci.yml, package.json
# engines and CONTRIBUTING.md is enforced by scripts/check_runtime_contract.py
# (Quality contracts job) — move majors through that gate, not by editing here.
# Digest pin (issue #404 / #391) freezes the base image for supply-chain
# integrity; dependabot (docker ecosystem, "/") opens PRs on new digests.
FROM node:22.24-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS frontend-builder
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
ARG VITE_APP_BASENAME=/
ARG VITE_API_URL=
ENV VITE_APP_BASENAME=${VITE_APP_BASENAME}
ENV VITE_API_URL=${VITE_API_URL}
# validate_vite_env inlined; the inlined copy is the sole authority
# (standalone script removed for having no caller, issue #754).
# BuildKit heredoc form: the previous unquoted multi-line `RUN node -e "..."`
# was un-parseable Dockerfile syntax (every JS line read as a Dockerfile
# instruction — "unknown instruction: const"); nothing exercised it until the
# docker build smoke job (BUILD-002, #258).
RUN <<'NODEJS' node
const raw = process.env.VITE_APP_BASENAME ?? '';
const hasCtrl = function(s) {
  for (const ch of s) { const c = ch.charCodeAt(0); if (c < 32 || c === 127) return true; }
  return false;
};
const validate = function(raw) {
  if (!raw || raw === '/') return;
  if (raw !== raw.trim()) throw new Error('VITE_APP_BASENAME cannot contain leading or trailing whitespace');
  if (/^https?:\/\//i.test(raw) || (raw.startsWith('//') && /[^/]/.test(raw))) throw new Error('VITE_APP_BASENAME must be a path, not a URL');
  if (/[\s;\\\\?#]/.test(raw) || hasCtrl(raw)) throw new Error('VITE_APP_BASENAME contains unsafe characters');
  const inner = raw.replace(/^\/+|\/+$/g, '');
  if (/\/{2,}/.test(inner)) throw new Error('VITE_APP_BASENAME cannot contain duplicate slashes');
  if (inner && inner.split('/').some(function(p) { return p === '.' || p === '..'; })) throw new Error('VITE_APP_BASENAME cannot contain relative path segments');
};
try {
  validate(raw);
  const d = raw || '(empty - root deployment)';
  console.log('validate_vite_env: VITE_APP_BASENAME=' + d + ' OK');
} catch (e) {
  console.error('validate_vite_env: FATAL: ' + e.message);
  console.error('Fix VITE_APP_BASENAME and rebuild.');
  process.exit(1);
}
NODEJS
RUN npm run build

# Stage 2: General Chat and the isolated parser and research workers
# Pinned to python 3.11 to match CI (ci.yml python-version "3.11") so a green
# CI run proves the shipped image builds and runs (B6-2, #289). Parity is
# enforced by scripts/check_runtime_contract.py (Quality contracts job).
# Digest pin (issue #404 / #391); dependabot (docker, "/") maintains updates.
FROM python:3.11-slim@sha256:9534e5a8e315485d4061ed659af0fd78a284c015f9b73661b41d6bab25604534 AS general-chat
WORKDIR /app
# Resolve local-day research cutoffs using the user's IANA zone.
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY backend/requirements-lock.txt .
# Select complete hashed entries from the production lock. pip still resolves
# dependencies and fails if any transitive requirement is absent or unpinned.
RUN python - <<'PY'
import pathlib
packages = set("""
annotated-doc annotated-types anyio certifi click fastapi h11 httpcore httptools
httpx idna opentelemetry-api pydantic pydantic-core pypdf python-dotenv
python-multipart pyyaml starlette typing-extensions typing-inspection uvicorn
uvloop watchfiles websockets
""".split())
with open("general.lock", "w") as selected:
    keep = False
    for line in pathlib.Path("requirements-lock.txt").read_text().splitlines():
        if not line.startswith(" "):
            name = line.split("==")[0].split("[")[0]
            keep = name in packages
            packages.discard(name)
        if keep:
            print(line, file=selected)
if packages:
    raise SystemExit(f"Missing locked dependencies: {sorted(packages)}")
PY
RUN pip install --no-cache-dir --require-hashes -r general.lock && pip check
COPY backend/general_chat ./general_chat
COPY --from=frontend-builder /app/frontend/dist ./static
RUN adduser --disabled-password --gecos '' appuser && mkdir -p /app/grants /app/general-data /app/general-deletions /app/research /app/parser /app/general-api /app/general-donsetch /app/general-runner /app/general-media && chown -R appuser:appuser /app
USER appuser

# The networkless parser alone needs rendering libraries and native decoders.
FROM python:3.11-slim@sha256:9534e5a8e315485d4061ed659af0fd78a284c015f9b73661b41d6bab25604534 AS general-parser
WORKDIR /app
COPY --from=general-chat /app/general.lock /app/requirements-lock.txt ./
RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-dejavu-core tesseract-ocr ffmpeg \
    && rm -rf /var/lib/apt/lists/*
RUN python - <<'PY'
import pathlib
packages = set("""
charset-normalizer defusedxml et-xmlfile lxml openpyxl pillow pypdfium2
python-docx python-pptx reportlab xlsxwriter
""".split())
with open("parser.lock", "w") as selected:
    keep = False
    for line in pathlib.Path("requirements-lock.txt").read_text().splitlines():
        if not line.startswith(" "):
            name = line.split("==")[0].split("[")[0]
            keep = name in packages
            packages.discard(name)
        if keep:
            print(line, file=selected)
if packages:
    raise SystemExit(f"Missing locked dependencies: {sorted(packages)}")
PY
RUN pip install --no-cache-dir --require-hashes -r general.lock -r parser.lock && pip check
COPY backend/general_chat ./general_chat
RUN adduser --disabled-password --gecos '' appuser \
    && mkdir -p /app/parser /app/general-media \
    && chown appuser:appuser /app/parser /app/general-media
ENV OMP_THREAD_LIMIT=1
USER appuser

# Stage 3: Backend with Unstructured dependencies
FROM python:3.11-slim@sha256:9534e5a8e315485d4061ed659af0fd78a284c015f9b73661b41d6bab25604534 AS backend

# Install system dependencies for Unstructured
# Note: libmagic1 needed for python-magic on Linux
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils \
    tesseract-ocr \
    libreoffice \
    pandoc \
    curl \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender1 \
    libmagic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies (--require-hashes enforces the universal lock's
# hash pinning at the real consumer — issue #567)
COPY backend/requirements-lock.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements-lock.txt

# Pre-download the spaCy model used by unstructured's NLP paths. spaCy installs
# models into root-owned site-packages, so a first-parse runtime download as the
# non-root appuser fails with a permission error. Fetching it here (as root)
# bakes it into the image so document parsing works on a fresh container.
# Like the apt/pip steps above, this needs network access at build time; for
# restricted/airgapped builds pass a proxy via Docker's standard build args
# (HTTP_PROXY/HTTPS_PROXY) or pre-seed the model from a mirror.
# requirements-lock.txt does not carry spacy (it arrives with the
# unstructured[all-docs] extras the nightly tier installs); download the
# model only when spacy is actually present so the locked-dependency
# image stays buildable (BUILD-002 docker smoke, #258).
RUN python -c "import spacy" 2>/dev/null     && python -m spacy download en_core_web_sm     || echo "spacy not installed - skipping en_core_web_sm download"

# Bake the NLTK data packages unstructured's partitioners load lazily at
# first parse. nltk ships as a locked library (via unstructured in
# requirements-lock.txt) but pip has no artifact for the tokenizer corpora,
# so an offline `--no-index` install can never provide them — without this
# bake a fresh container either hangs on the lazy download or silently
# returns zero elements per document (issue #1008). Unlike the optional
# spaCy model above there is NO skip fallback: nltk is a locked dependency,
# so a missing corpus is a build defect and the pre-flight nltk.data.find
# assertions below fail the build when the downloader could not reach a
# mirror. Like the apt/pip steps above this needs network access at build
# time; restricted/airgapped builds pass a proxy via Docker's standard
# build args or pre-seed a mirror. /usr/local/nltk_data persists into the
# runtime image and is world-readable, so the non-root appuser resolves it
# via NLTK_DATA on first parse.
ENV NLTK_DATA=/usr/local/nltk_data
RUN python -m nltk.downloader -d /usr/local/nltk_data punkt punkt_tab \
        averaged_perceptron_tagger averaged_perceptron_tagger_eng \
    && python -c "import nltk.data; nltk.data.find('tokenizers/punkt'); nltk.data.find('tokenizers/punkt_tab'); nltk.data.find('taggers/averaged_perceptron_tagger'); nltk.data.find('taggers/averaged_perceptron_tagger_eng')"

# Copy backend code
COPY backend/app ./app
# The inference broker uses the same fixed response schema as the isolated chat.
COPY backend/general_chat/claims.py ./general_chat/claims.py
COPY backend/general_chat/protocol.py backend/general_chat/local_model.py ./general_chat/

# Copy built frontend
COPY --from=frontend-builder /app/frontend/dist ./static

# Create the data directory the compose stack pins (DATA_DIR=/app/data; the
# host bind ${HOST_DATA_DIR:-./data} mounts here)
RUN mkdir -p /app/data /app/grants /app/general-api /app/general-donsetch /app/research

# Create non-root runtime user
RUN adduser --disabled-password --gecos '' appuser

# Set ownership for runtime user (recursive over /app covers /app/data)
RUN chown -R appuser:appuser /app

# Switch to non-root user
USER appuser

EXPOSE 9090

# Bounded tail exit (#799/#854): after every recovery-critical workflow has
# completed, the lifespan's final step exits immediately instead of joining
# whatever non-critical worker threads are alive — the only sound way to
# bound the interpreter-exit join tail. Set ONLY here and in the native
# launchers; the test suite pops it (conftest) so embedded lifespans never
# take this path.
ENV RAGAPP_BOUNDED_EXIT=1

# `exec` makes uvicorn replace sh as PID 1 so `docker stop` delivers SIGTERM and
# the graceful-shutdown path (queue drain, admission release, final optimize)
# actually runs instead of being SIGKILLed at the grace-period boundary
# (issue #748, T1-04-S-01). `--workers 1` pins the single-process topology the
# app's in-process state assumes: a forwarded WEB_CONCURRENCY>1 cannot silently
# enable multi-worker mode (uvicorn reads that env only when --workers is absent).
# `--timeout-graceful-shutdown 20` (integer seconds, #799 AC5) bounds uvicorn's
# in-flight request drain so open streams cannot hold off lifespan shutdown
# past the envelope (docker-compose.yml carries the derivation).
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 9090 --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --no-access-log --timeout-graceful-shutdown 20 --workers 1"]
