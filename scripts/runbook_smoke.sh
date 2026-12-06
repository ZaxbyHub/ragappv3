#!/usr/bin/env bash
set -Eeuo pipefail
if ! command -v docker >/dev/null 2>&1; then
  echo 'runbook smoke requires Docker Engine and Docker Compose >= 2.19' >&2
  exit 1
fi
if ! version=$(docker compose version --short) || ! docker info --format '{{.OSType}}' >/dev/null; then
  echo 'runbook smoke requires a running Docker Engine and Docker Compose >= 2.19' >&2
  exit 1
fi
version=${version#v}
IFS=. read -r major minor _ <<< "$version"
if [[ ! $major =~ ^[0-9]+$ || ! $minor =~ ^[0-9]+$ ]] || (( major < 2 || (major == 2 && minor < 19) )); then
  echo 'runbook smoke requires Docker Compose >= 2.19' >&2
  exit 1
fi
if ! sudo -n true 2>/dev/null; then
  echo 'runbook smoke requires passwordless sudo for disposable data ownership and cleanup' >&2
  exit 1
fi
if [[ ${1:-} == --check-prerequisites ]]; then exit 0; fi
cd -- "${BASH_SOURCE[0]%/*}/.."
repo=$PWD
if missing=$(PATH=/nonexistent "$BASH" scripts/runbook_smoke.sh --check-prerequisites 2>&1); then
  echo 'missing Docker prerequisite unexpectedly succeeded' >&2
  exit 1
fi
[[ $missing == *'requires Docker Engine'* ]]
temp_root=$(cd -- "${RUNNER_TEMP:-${TMPDIR:-/tmp}}" && pwd -P)
scratch=$(mktemp -d "$temp_root/ragapp-runbook.XXXXXXXX")
project=''
compose=()
stack_started=false
cleanup() {
  status=$?
  trap - EXIT
  if [[ $stack_started == true ]]; then
    if (( status != 0 )); then
      "${compose[@]}" logs --no-color --tail=150 2>&1 || true
    fi
    docker rm -f "$project-probe" >/dev/null 2>&1 || true
    timeout 180 "${compose[@]}" down --volumes --remove-orphans --timeout 160 || status=1
  fi
  if [[ $scratch == "$temp_root"/ragapp-runbook.* ]]; then
    sudo -n rm -rf -- "$scratch" || status=1
  else
    status=1
  fi
  exit "$status"
}
trap cleanup EXIT
project="ragapp-runbook-$(basename "$scratch" | tr '[:upper:].' '[:lower:]-')"
export HOST_DATA_DIR="$scratch/live"
export RERANKING_ENABLED=false
export EMBEDDING_DIM=3
export ADMIN_SECRET_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
export JWT_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
export REDIS_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
export AES_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
if [[ ${GITHUB_ACTIONS:-} == true ]]; then
  for secret in "$ADMIN_SECRET_TOKEN" "$JWT_SECRET_KEY" "$REDIS_PASSWORD" "$AES_KEY"; do
    printf "::add-mask::%s\n" "$secret"
  done
fi
export RUNBOOK_SMOKE_IMAGE="$project:local"
mkdir -p "$scratch/live" "$scratch/artifacts"
chmod 711 "$scratch"
: > "$scratch/empty.env"
sudo -n chown 1000:1000 "$scratch/live" "$scratch/artifacts"
compose=(docker compose --project-name "$project" --env-file "$scratch/empty.env" -f docker-compose.yml -f docker-compose.cpu.yml -f scripts/runbook_smoke/compose.yml)
"${compose[@]}" config --format json | python3 -c '
import json, sys
from pathlib import Path
config = json.load(sys.stdin)
services = config["services"]
expected_data, project = sys.argv[1:]
for item in config.get("volumes", {}).values():
    assert not item.get("external") and item["name"].startswith(project + "_")
assert sum(m["target"] == "/app/data" for m in services["knowledgevault"]["volumes"]) == 1
for service, definition in services.items():
    for mount in definition.get("volumes", []):
        if mount["type"] != "bind":
            continue
        if service == "knowledgevault" and mount["target"] == "/app/data":
            assert Path(mount["source"]).resolve() == Path(expected_data).resolve()
        else:
            assert service == "harrier-embed" and mount["target"] == "/smoke/stub.py" and mount.get("read_only")
for name in ("harrier-embed", "reranker"):
    assert not services[name].get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices")
for name in ("harrier-embed", "knowledgevault", "redis"):
    assert not services[name].get("ports") and not services[name].get("container_name")
' "$HOST_DATA_DIR" "$project"
timeout 1800 "${compose[@]}" build knowledgevault
stack_started=true
timeout 300 "${compose[@]}" up -d --wait --wait-timeout 240 knowledgevault
app_id=$("${compose[@]}" ps -q knowledgevault)
[[ -n "$app_id" ]]
"${compose[@]}" logs --no-color harrier-embed | grep -F 'INFO_PROBE_RECEIVED'
"${compose[@]}" exec -T knowledgevault curl -fsS --max-time 15 http://localhost:9090/api/healthz

# Extract the documented fence exactly; fail if it is absent or ambiguous.
python3 - "$scratch/embedding.sh" "$scratch/maintenance.sh" <<'PY'
from pathlib import Path
import re, sys
text = Path('docs/release.md').read_text(encoding='utf-8')
blocks = re.findall(r'(?m)^\x60\x60\x60bash\r?\n(.*?)^\x60\x60\x60\s*$', text, re.S | re.M)
matches = [b for b in blocks if '# test-embedding.sh' in b]
if len(matches) != 1:
    raise SystemExit('expected exactly one test-embedding.sh fence')
Path(sys.argv[1]).write_text(matches[0], encoding='utf-8')
maintenance = text.split('### Preparing the Maintenance Request\n', 1)[1].split('### Maintenance Mode Best Practices\n', 1)[0]
maintenance_blocks = re.findall(r'(?m)^\x60\x60\x60bash\r?\n(.*?)^\x60\x60\x60\s*$', maintenance, re.S | re.M)
if len(maintenance_blocks) != 4:
    raise SystemExit('expected preparation, enable, status, and disable maintenance examples')
Path(sys.argv[2]).write_text('\n'.join(maintenance_blocks), encoding='utf-8')
PY
output=$("${compose[@]}" exec -T -e OLLAMA_EMBEDDING_URL=http://harrier-embed:8080/v1/embeddings knowledgevault bash -s < "$scratch/embedding.sh")
printf '%s\n' "$output"
[[ "$output" == *'Embedding service OK'* && "$output" == *'Embedding dimension: 3'* ]]
for mode in malformed unavailable; do
  if output=$("${compose[@]}" exec -T -e "OLLAMA_EMBEDDING_URL=http://harrier-embed:8080/$mode" knowledgevault bash -s < "$scratch/embedding.sh" 2>&1); then
    echo "embedding check incorrectly accepted $mode response" >&2
    exit 1
  fi
  case "$mode:$output" in
    malformed:*"no usable vector"*|unavailable:*"500"*) ;;
    *) echo "embedding check reported the wrong diagnostic for $mode" >&2; exit 1 ;;
  esac
done

"${compose[@]}" exec -T -e "ADMIN_TOKEN=$ADMIN_SECRET_TOKEN" knowledgevault bash -euo pipefail -s <<'SH'
endpoint=http://localhost:9090
csrf_token=$(curl -fsS --max-time 15 "$endpoint/api/csrf-token" | python3 -c 'import json,sys; print(json.load(sys.stdin)["csrf_token"])')
headers=$(mktemp)
trap 'rm -f -- "$headers"' EXIT
status=$(curl -sS --max-time 15 -D "$headers" -o /dev/null -w "%{http_code}" -X POST "$endpoint/api/admin/maintenance" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "X-CSRF-Token: $csrf_token" \
  -H "Content-Type: application/json" -d '{"enabled": true}')
[[ "$status" == 403 ]] || { echo "cookie-less maintenance returned HTTP $status" >&2; exit 1; }
grep -qi "^x-csrf-error: true" "$headers"
curl -fsS --max-time 15 -H "Authorization: Bearer $ADMIN_TOKEN" "$endpoint/api/admin/maintenance" | \
  python3 -c 'import json,sys; assert json.load(sys.stdin)["enabled"] is False'
SH

"${compose[@]}" exec -T -e "ADMIN_TOKEN=$ADMIN_SECRET_TOKEN" knowledgevault bash -euo pipefail -s \
  < "$scratch/maintenance.sh" | python3 -c '
import json, sys
decoder = json.JSONDecoder()
pending = sys.stdin.read().strip()
values = []
while pending:
    value, end = decoder.raw_decode(pending)
    values.append(value["enabled"])
    pending = pending[end:].lstrip()
assert values == [True, True, False], values
'

"${compose[@]}" exec -T knowledgevault curl -fsS --max-time 15 http://localhost:9090/api/healthz

# The shipped image does not contain scripts/; mount repository read-only.
runner=(timeout 180 docker run --rm --name "$project-probe" --pull never --network none --memory 3g --cpus 2 -e DATA_DIR=/work/live -e ADMIN_SECRET_TOKEN -e JWT_SECRET_KEY -e AES_KEY -v "$repo:/repo:ro" -v "$scratch:/work" -w /repo --entrypoint python "$RUNBOOK_SMOKE_IMAGE")
"${runner[@]}" -c "import sqlite3; c=sqlite3.connect('/work/live/app.db'); c.execute('CREATE TABLE runbook_smoke_marker (value TEXT NOT NULL)'); c.execute(\"INSERT INTO runbook_smoke_marker VALUES ('before-backup')\"); c.commit(); c.close()"
"${runner[@]}" scripts/backup_set.py --output /work/artifacts/backup
"${runner[@]}" -c "import sqlite3; c=sqlite3.connect('/work/live/app.db'); c.execute(\"UPDATE runbook_smoke_marker SET value='after-backup'\"); c.commit(); c.close()"
timeout 165 "${compose[@]}" stop knowledgevault
[[ $(docker inspect --format '{{.State.ExitCode}}' "$app_id") == 0 ]]
"${compose[@]}" logs --no-color knowledgevault | grep -F 'Shutting down'
[[ ! -e "$scratch/artifacts/restored" ]]
"${runner[@]}" scripts/restore.py /work/artifacts/backup --dest /work/artifacts/restored
"${runner[@]}" -c "import sqlite3; c=sqlite3.connect('/work/artifacts/restored/app.db'); assert c.execute('SELECT value FROM runbook_smoke_marker').fetchone() == ('before-backup',); print('verify-restored: SQLite marker matches backup')"
