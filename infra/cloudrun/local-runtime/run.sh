#!/usr/bin/env bash
# Dedicated local-only shared network namespace integration.
set -euo pipefail
root=$(cd "$(dirname "$0")/../../.." && pwd)
python_bin=${PHASE2B_PYTHON:-"$root/.venv/bin/python"}
: "${PHASE2B_API_IMAGE:?}" "${PHASE2B_WEB_IMAGE:?}" "${PHASE2B_CADDY_IMAGE:?}"
id=$(openssl rand -hex 8)
fixture=$(mktemp -d /tmp/warilink-runtime-fixture-XXXXXXXX)
chmod 755 "$fixture"
pg="warilink-runtime-db-$id"; api="warilink-runtime-api-$id"; web="warilink-runtime-web-$id"; caddy="warilink-runtime-caddy-$id"
db="warilink_runtime_$id"
pgid=''; apiid=''; webid=''; caddyid=''; badid=''
bad="warilink-runtime-bad-$id"
cleanup() {
  for item in "$bad:$badid" "$caddy:$caddyid" "$web:$webid" "$api:$apiid" "$pg:$pgid"; do
    name=${item%%:*}; cid=${item#*:}
    if [[ -n "$cid" && "$(docker inspect -f '{{.Id}} {{index .Config.Labels "warilink.phase2b.run"}}' "$name" 2>/dev/null || true)" == "$cid $id" ]]; then
      docker rm -fv "$name" >/dev/null
    fi
  done
  case "$fixture" in /tmp/warilink-runtime-fixture-*) rm -rf -- "$fixture";; esac
}
trap cleanup EXIT
export POSTGRES_PASSWORD="$(openssl rand -hex 24)" WARILINK_APP_PASSWORD="$(openssl rand -hex 24)"
export WARILINK_MIGRATOR_PASSWORD="$(openssl rand -hex 24)" WARILINK_BACKUP_PASSWORD="$(openssl rand -hex 24)"
export WARILINK_RATE_LIMIT_SECRET="$(openssl rand -hex 32)"
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$fixture/ca.key" -out "$fixture/ca.crt" -days 1 -subj /CN=fixture >/dev/null 2>&1
openssl req -newkey rsa:2048 -nodes -keyout "$fixture/server.key" -out "$fixture/server.csr" -subj /CN=localhost >/dev/null 2>&1
printf 'subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth\n' > "$fixture/ext.cnf"
openssl x509 -req -in "$fixture/server.csr" -CA "$fixture/ca.crt" -CAkey "$fixture/ca.key" -CAcreateserial -out "$fixture/server.crt" -days 1 -extfile "$fixture/ext.cnf" >/dev/null 2>&1
openssl ecparam -name prime256v1 -genkey -noout -out "$fixture/iap-private.pem"
"$python_bin" - "$fixture" <<'PY'
import json,sys
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from jwt.algorithms import ECAlgorithm
p=Path(sys.argv[1]); private=serialization.load_pem_private_key((p/'iap-private.pem').read_bytes(),None)
jwk=ECAlgorithm.to_jwk(private.public_key(),as_dict=True); jwk.update(kid='fixture',alg='ES256')
(p/'iap-public.json').write_text(json.dumps({'keys':[jwk]}))
PY
mkdir "$fixture/journal"; chmod 777 "$fixture/journal"
pgid=$(docker run -d --name "$pg" --label "warilink.phase2b.run=$id" -p 127.0.0.1::8080 \
  -e POSTGRES_PASSWORD -e "POSTGRES_DB=$db" -e POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 -v "$fixture:/fixture:ro" --entrypoint sh postgres:18-alpine \
  -c 'cp /fixture/server.key /tmp/server.key && cp /fixture/server.crt /tmp/server.crt && chmod 600 /tmp/server.key && chown postgres:postgres /tmp/server.key /tmp/server.crt && exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/server.crt -c ssl_key_file=/tmp/server.key')
for _ in $(seq 1 60); do docker exec "$pg" pg_isready -U postgres -d "$db" >/dev/null 2>&1 && break; sleep 1; done
[[ "$(docker inspect -f '{{.Id}} {{index .Config.Labels "warilink.phase2b.run"}} {{(index (index .NetworkSettings.Ports "8080/tcp") 0).HostIp}}' "$pg")" == "$pgid $id 127.0.0.1" ]]
[[ "$(docker exec "$pg" psql -U postgres -d "$db" -Atc 'select current_database()')" == "$db" ]]
printf 'isolated namespace=%s run=%s database=%s\n' "$pgid" "$id" "$db"
docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$pg" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$db" < "$root/infra/cloudrun/postgres-roles.sql"
migrator="postgresql+psycopg://warilink_migrator:${WARILINK_MIGRATOR_PASSWORD}@localhost:5432/${db}?sslmode=verify-full&sslrootcert=%2Ffixture%2Fca.crt"
app_url="postgresql+psycopg://warilink_app:${WARILINK_APP_PASSWORD}@localhost:5432/${db}?sslmode=verify-full&sslrootcert=%2Ffixture%2Fca.crt"
docker run --rm --network "container:$pg" --label "warilink.phase2b.run=$id" -v "$fixture/ca.crt:/fixture/ca.crt:ro" -e "WARILINK_MIGRATOR_DATABASE_URL=$migrator" "$PHASE2B_API_IMAGE" python -m app.ops.cloudrun_migrate
# A failed database check must exit before the shared namespace exposes API HTTP.
bad_url="postgresql+psycopg://warilink_app:synthetic-invalid-password@localhost:5432/${db}?sslmode=verify-full&sslrootcert=%2Ffixture%2Fca.crt"
badid=$(docker run -d --name "$bad" --network "container:$pg" --label "warilink.phase2b.run=$id" \
 -v "$fixture/ca.crt:/fixture/ca.crt:ro" -e WARILINK_ENVIRONMENT=test -e WARILINK_DATABASE_PROFILE=managed \
 -e "WARILINK_DATABASE_URL=$bad_url" "$PHASE2B_API_IMAGE" \
 uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --lifespan on \
 --timeout-keep-alive 65 --no-proxy-headers --no-access-log)
for _ in $(seq 1 30); do
 [[ "$(docker inspect -f '{{.State.Running}}' "$bad")" == false ]] && break
 sleep 1
done
[[ "$(docker inspect -f '{{.State.Running}}' "$bad")" == false ]]
[[ "$(docker wait "$bad")" != 0 ]]
docker logs "$bad" > "$fixture/bad-db.log" 2>&1
grep -q 'managed database startup check failed' "$fixture/bad-db.log"
docker logs "$pg" 2>&1 | grep -q 'password authentication failed for user "warilink_app"'
! grep -Fq 'synthetic-invalid-password' "$fixture/bad-db.log"
! grep -Fq "$bad_url" "$fixture/bad-db.log"
! docker exec "$pg" wget -q -O /dev/null http://127.0.0.1:8000/api/v1/health 2>/dev/null
echo 'managed DB failure: API exited before HTTP'
apiid=$(docker run -d --name "$api" --network "container:$pg" --label "warilink.phase2b.run=$id" \
 -v "$fixture/ca.crt:/fixture/ca.crt:ro" -v "$fixture/iap-public.json:/fixture/iap-public.json:ro" \
 -v "$fixture/journal:/journal" -v "$root/infra/cloudrun/local-runtime/sitecustomize.py:/fixture-py/sitecustomize.py:ro" \
 -e PYTHONPATH=/fixture-py:/app -e WARILINK_ENVIRONMENT=production -e WARILINK_DATABASE_PROFILE=managed \
 -e "WARILINK_DATABASE_URL=$app_url" -e WARILINK_COOKIE_SECURE=true -e 'WARILINK_ALLOWED_ORIGINS=["https://warilink.test.invalid"]' \
 -e WARILINK_RATE_LIMIT_SOURCE=iap -e WARILINK_IAP_AUDIENCE=/projects/123/locations/test-region/services/fixture \
 -e WARILINK_RATE_LIMIT_SECRET -e 'WARILINK_TRUSTED_PROXIES=["127.0.0.1/32"]' \
 -e 'WARILINK_RATE_LIMIT_OVERRIDES={"guest_create:ip":[2,3600]}' -e WARILINK_DELETION_JOURNAL=local:/journal \
 "$PHASE2B_API_IMAGE" uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --lifespan on --timeout-keep-alive 65 --no-proxy-headers --no-access-log)
for _ in $(seq 1 120); do docker exec "$pg" wget -q -O /dev/null http://127.0.0.1:8000/api/v1/health 2>/dev/null && break; [[ "$(docker inspect -f '{{.State.Running}}' "$api")" == true ]] || { docker logs "$api"; exit 1; }; sleep 1; done
docker exec "$pg" wget -q -O /dev/null http://127.0.0.1:8000/api/v1/health
webid=$(docker run -d --name "$web" --network "container:$pg" --label "warilink.phase2b.run=$id" "$PHASE2B_WEB_IMAGE")
for _ in $(seq 1 120); do docker exec "$pg" wget -q -O /dev/null http://127.0.0.1:3000/ 2>/dev/null && break; [[ "$(docker inspect -f '{{.State.Running}}' "$web")" == true ]] || exit 1; sleep 1; done
docker exec "$pg" wget -q -O /dev/null http://127.0.0.1:3000/
caddyid=$(docker run -d --name "$caddy" --network "container:$pg" --label "warilink.phase2b.run=$id" -e PORT=8080 "$PHASE2B_CADDY_IMAGE")
for _ in $(seq 1 120); do docker exec "$pg" wget -q -O /dev/null http://127.0.0.1:8080/api/v1/health 2>/dev/null && break; [[ "$(docker inspect -f '{{.State.Running}}' "$caddy")" == true ]] || exit 1; sleep 1; done
port=$(docker inspect -f '{{(index (index .NetworkSettings.Ports "8080/tcp") 0).HostPort}}' "$pg")
PHASE2B_SECRET_SCAN_FILE="$fixture/scan-secrets" PHASE2B_TEST_SIGNING_KEY="$fixture/iap-private.pem" PHASE2B_TEST_HTTP_ORIGIN="http://127.0.0.1:$port" "$python_bin" "$root/infra/cloudrun/local-runtime/http_check.py"
# A real image must reject a Service marker before loading any settings.
set +e
docker run --rm --network "container:$pg" --label "warilink.phase2b.run=$id" -e K_SERVICE= \
 "$PHASE2B_API_IMAGE" python -c 'import app.main' > "$fixture/cloudrun-marker.log" 2>&1
marker_status=$?
set -e
[[ "$marker_status" != 0 ]]
grep -q 'Cloud Run service startup is disabled' "$fixture/cloudrun-marker.log"
echo 'Cloud Run service marker: rejected'
for name in "$caddy" "$web" "$api"; do docker stop -t 15 "$name" >/dev/null; done
for name in "$caddy" "$web" "$api"; do
 docker logs "$name" > "$fixture/$name.log" 2>&1
 for secret in "$WARILINK_APP_PASSWORD" "$WARILINK_MIGRATOR_PASSWORD" "$WARILINK_RATE_LIMIT_SECRET" "$app_url"; do ! grep -Fq "$secret" "$fixture/$name.log"; done
 while IFS= read -r secret; do [[ -n "$secret" ]] && ! grep -Fq "$secret" "$fixture/$name.log"; done < "$fixture/scan-secrets"
done
echo 'three-container stop and secret log checks: PASS'
