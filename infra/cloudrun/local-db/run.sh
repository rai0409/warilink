#!/usr/bin/env bash
# Runs only against resources created by this invocation. Requires Docker, OpenSSL and locked API dependencies.
set -euo pipefail
root=$(cd "$(dirname "$0")/../../.." && pwd)
run_id=$(openssl rand -hex 8)
name="warilink-phase2a-${run_id}"
test_db="warilink_phase2a_${run_id}"
unknown_db="warilink_unknown_${run_id}"
export POSTGRES_DB="$test_db"
fixture=$(mktemp -d /tmp/warilink-phase2a-fixture-XXXXXXXX)
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
export WARILINK_APP_PASSWORD="$(openssl rand -hex 24)"
export WARILINK_MIGRATOR_PASSWORD="$(openssl rand -hex 24)"
export WARILINK_BACKUP_PASSWORD="$(openssl rand -hex 24)"
container_id=''
cleanup() {
  if [[ -n "$container_id" ]] && [[ "$(docker inspect -f '{{.Id}} {{index .Config.Labels "warilink.phase2a.run"}}' "$name" 2>/dev/null || true)" == "$container_id $run_id" ]]; then
    docker rm -f "$name" >/dev/null
  fi
  rm -f -- "$fixture/ca.key" "$fixture/ca.crt" "$fixture/ca.srl" "$fixture/server.key" \
    "$fixture/server.csr" "$fixture/server.crt" "$fixture/ext.cnf" "$fixture/unknown.log" "$fixture/rollback.log"
  rm -f -- "$fixture"/preflight-*.log "$fixture/postcondition-injection.sql" "$fixture/postcondition.log" "$fixture/third-party-injection.sql" "$fixture/third-party-post.log"
  rmdir -- "$fixture"
}
trap cleanup EXIT
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$fixture/ca.key" -out "$fixture/ca.crt" -days 1 -subj /CN=phase2a-test >/dev/null 2>&1
openssl req -newkey rsa:2048 -nodes -keyout "$fixture/server.key" -out "$fixture/server.csr" -subj /CN=localhost >/dev/null 2>&1
printf 'subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth\n' > "$fixture/ext.cnf"
openssl x509 -req -in "$fixture/server.csr" -CA "$fixture/ca.crt" -CAkey "$fixture/ca.key" -CAcreateserial -out "$fixture/server.crt" -days 1 -extfile "$fixture/ext.cnf" >/dev/null 2>&1
chmod 600 "$fixture/server.key"
container_id=$(docker run -d --name "$name" --label "warilink.phase2a.run=$run_id" -p 127.0.0.1::5432 \
  -e POSTGRES_PASSWORD -e POSTGRES_DB -v "$fixture:/fixture:ro" --entrypoint sh postgres:18-alpine \
  -c 'cp /fixture/server.key /tmp/server.key && cp /fixture/server.crt /tmp/server.crt && chmod 600 /tmp/server.key && chown postgres:postgres /tmp/server.key /tmp/server.crt && exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/server.crt -c ssl_key_file=/tmp/server.key')
for _ in $(seq 1 60); do
  if docker exec "$name" pg_isready -h 127.0.0.1 -U postgres -d "$test_db" >/dev/null 2>&1; then break; fi
  sleep 1
done
[[ "$(docker inspect -f '{{.Id}} {{index .Config.Labels "warilink.phase2a.run"}}' "$name")" == "$container_id $run_id" ]]
[[ "$(docker exec "$name" psql -U postgres -d "$test_db" -Atc 'SELECT current_database()')" == "$test_db" ]]
port=$(docker inspect -f '{{(index (index .NetworkSettings.Ports "5432/tcp") 0).HostPort}}' "$name")
[[ "$(docker inspect -f '{{(index (index .NetworkSettings.Ports "5432/tcp") 0).HostIp}}' "$name")" == 127.0.0.1 ]]
export PHASE2A_TEST_CONTAINER="$name" PHASE2A_TEST_RUN_ID="$run_id" PHASE2A_TEST_CONTAINER_ID="$container_id" PHASE2A_TEST_DB="$test_db"
ca=$(python -c 'import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1],safe=""))' "$fixture/ca.crt")
python_bin=${PHASE2A_PYTHON:-"$root/.venv/bin/python"}
if [[ "${PHASE2A_EXISTING_SCHEMA:-0}" == 1 ]]; then
  (
    cd "$root/apps/api"
    export WARILINK_DATABASE_URL="postgresql+psycopg://postgres:${POSTGRES_PASSWORD}@localhost:${port}/${test_db}?sslmode=verify-full&sslrootcert=${fixture}/ca.crt"
    "$python_bin" -m alembic upgrade head
  )
fi
# Verify that unknown objects are rejected before roles or ownership are changed.
docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres -c "CREATE DATABASE $unknown_db"
docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$unknown_db" \
  -c 'CREATE TABLE public.phase2a_unknown(id integer)'
if docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
  psql -q -v ON_ERROR_STOP=1 -U postgres -d "$unknown_db" \
  < "$root/infra/cloudrun/postgres-roles.sql" > "$fixture/unknown.log" 2>&1; then
  echo 'unexpected object was accepted' >&2
  exit 1
fi
[[ "$(docker exec "$name" psql -U postgres -d "$unknown_db" -Atc \
  "SELECT to_regclass('public.phase2a_unknown') IS NOT NULL AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('warilink_migrator','warilink_app','warilink_backup'))")" == t ]]
# Hash only catalog identity and ACL state, never passwords or row data.
snapshot_catalog() {
  docker exec "$name" psql -U postgres -d "$1" -Atc "
    SELECT 'schema:'||oid::text||':'||nspowner::text||':'||COALESCE(nspacl::text,'NULL') FROM pg_namespace WHERE nspname='public'
    UNION ALL SELECT 'db:'||datdba::text||':'||COALESCE(datacl::text,'NULL') FROM pg_database WHERE datname=current_database()
    UNION ALL SELECT 'object:'||c.oid::text||':'||c.relowner::text||':'||COALESCE(c.relacl::text,'NULL')
      FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','p','S')
    UNION ALL SELECT 'column:'||a.attrelid::text||':'||a.attnum::text||':'||COALESCE(a.attacl::text,'NULL')
      FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
      WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
    UNION ALL SELECT 'default:'||d.oid::text||':'||d.defaclrole::text||':'||d.defaclnamespace::text||':'||d.defaclacl::text
      FROM pg_default_acl d ORDER BY 1" | sha256sum | cut -d' ' -f1
}
# Preflight failures are checked in clones of the dedicated database. All changes
# in each clone are synthetic and the container is removed by the ownership guard.
if [[ "${PHASE2A_EXISTING_SCHEMA:-0}" == 1 ]]; then
  for case_name in column missing_sequence rls column_acl; do
    clone="warilink_${case_name}_${run_id}"
    docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres -c "CREATE DATABASE $clone TEMPLATE $test_db"
    case "$case_name" in
      column) mutation='ALTER TABLE public.groups ADD COLUMN phase2a_unexpected integer'; probe="SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='public.groups'::regclass AND attname='phase2a_unexpected' AND NOT attisdropped)" ;;
      missing_sequence) mutation='DROP SEQUENCE public.rate_limit_events_id_seq CASCADE'; probe="SELECT to_regclass('public.rate_limit_events_id_seq') IS NULL" ;;
      rls) mutation='ALTER TABLE public.groups ENABLE ROW LEVEL SECURITY'; probe="SELECT relrowsecurity FROM pg_class WHERE oid='public.groups'::regclass" ;;
      column_acl) mutation='GRANT UPDATE (version_num) ON public.alembic_version TO PUBLIC'; probe="SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='public.alembic_version'::regclass AND attname='version_num' AND attacl IS NOT NULL)" ;;
    esac
    docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$clone" -c "$mutation"
    [[ "$(docker exec "$name" psql -U postgres -d "$clone" -Atc "$probe")" == t ]]
    before=$(snapshot_catalog "$clone")
    if docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
      psql -q -v ON_ERROR_STOP=1 -U postgres -d "$clone" < "$root/infra/cloudrun/postgres-roles.sql" > "$fixture/preflight-$case_name.log" 2>&1; then
      echo "bootstrap preflight $case_name unexpectedly accepted" >&2; exit 1
    fi
    case "$case_name" in column) reason='unexpected column set';; missing_sequence) reason='unexpected sequence set';; rls) reason='unexpected row security';; column_acl) reason='unexpected column ACL';; esac
    grep -q "$reason" "$fixture/preflight-$case_name.log"
    after=$(snapshot_catalog "$clone")
    [[ "$before" == "$after" ]]
    [[ "$(docker exec "$name" psql -U postgres -d "$clone" -Atc "$probe")" == t ]]
    [[ "$(docker exec "$name" psql -U postgres -d "$clone" -Atc "SELECT count(*) FROM pg_roles WHERE rolname IN ('warilink_migrator','warilink_app','warilink_backup')")" == 0 ]]
    echo "bootstrap preflight $case_name: rejected; catalog before=$before after=$after; product roles absent"
  done
else
  clone="warilink_seq_${run_id}"
  docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres -c "CREATE DATABASE $clone"
  docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$clone" -c 'CREATE SEQUENCE public.rate_limit_events_id_seq'
  if docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
    psql -q -v ON_ERROR_STOP=1 -U postgres -d "$clone" < "$root/infra/cloudrun/postgres-roles.sql" > "$fixture/preflight-sequence.log" 2>&1; then
    echo 'bootstrap empty DB unexpected sequence accepted' >&2; exit 1
  fi
  grep -q 'unexpected sequence set' "$fixture/preflight-sequence.log"
  [[ "$(docker exec "$name" psql -U postgres -d "$clone" -Atc "SELECT to_regclass('public.rate_limit_events_id_seq') IS NOT NULL AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('warilink_migrator','warilink_app','warilink_backup'))")" == t ]]
  echo 'bootstrap preflight empty sequence: rejected; sequence and roles unchanged'
fi
# Inject only into a temporary SQL copy; the genuine postcondition must reject it.
python - "$root/infra/cloudrun/postgres-roles.sql" "$fixture/postcondition-injection.sql" <<'PYINJECT'
import pathlib, sys
src=pathlib.Path(sys.argv[1]).read_text()
marker='-- POSTCONDITIONS_BEGIN\n'
assert src.count(marker)==1
pathlib.Path(sys.argv[2]).write_text(src.replace(marker,marker+'GRANT CREATE ON SCHEMA public TO PUBLIC;\n',1))
PYINJECT
before=$(snapshot_catalog "$test_db")
if docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
  psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" < "$fixture/postcondition-injection.sql" > "$fixture/postcondition.log" 2>&1; then
  echo 'bootstrap postcondition unexpectedly accepted' >&2; exit 1
fi
grep -q 'invalid public or column ACL' "$fixture/postcondition.log"
after=$(snapshot_catalog "$test_db")
[[ "$before" == "$after" ]]
[[ "$(docker exec "$name" psql -U postgres -d "$test_db" -Atc "SELECT count(*) FROM pg_roles WHERE rolname IN ('warilink_migrator','warilink_app','warilink_backup')")" == 0 ]]
echo "bootstrap postcondition: rejected; catalog before=$before after=$after; product roles absent"
# Third-party ACLs must be rejected before bootstrap without altering the catalog.
docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" -c 'CREATE ROLE phase2a_acl_probe NOLOGIN'
if [[ "${PHASE2A_EXISTING_SCHEMA:-0}" == 1 ]]; then
  acl_cases='table column sequence'
else
  acl_cases='database schema'
fi
for acl_case in $acl_cases; do
  clone="warilink_acl_${acl_case}_${run_id}"
  if [[ "${PHASE2A_EXISTING_SCHEMA:-0}" == 1 ]]; then
    docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres -c "CREATE DATABASE $clone TEMPLATE $test_db"
  else
    docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres -c "CREATE DATABASE $clone"
  fi
  case "$acl_case" in
    database) grant="GRANT CONNECT ON DATABASE $clone TO phase2a_acl_probe"; probe="SELECT has_database_privilege('phase2a_acl_probe',current_database(),'CONNECT')"; reason='unexpected direct ACL' ;;
    schema) grant='GRANT USAGE ON SCHEMA public TO phase2a_acl_probe'; probe="SELECT has_schema_privilege('phase2a_acl_probe','public','USAGE')"; reason='unexpected direct ACL' ;;
    table) grant='GRANT SELECT ON public.groups TO phase2a_acl_probe'; probe="SELECT has_table_privilege('phase2a_acl_probe','public.groups','SELECT')"; reason='unexpected direct ACL' ;;
    column) grant='GRANT SELECT (title) ON public.groups TO phase2a_acl_probe'; probe="SELECT has_column_privilege('phase2a_acl_probe','public.groups','title','SELECT')"; reason='unexpected column ACL' ;;
    sequence) grant='GRANT SELECT ON SEQUENCE public.rate_limit_events_id_seq TO phase2a_acl_probe'; probe="SELECT has_sequence_privilege('phase2a_acl_probe','public.rate_limit_events_id_seq','SELECT')"; reason='unexpected direct ACL' ;;
  esac
  docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$clone" -c "$grant"
  [[ "$(docker exec "$name" psql -U postgres -d "$clone" -Atc "$probe")" == t ]]
  before=$(snapshot_catalog "$clone")
  if docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
    psql -q -v ON_ERROR_STOP=1 -U postgres -d "$clone" < "$root/infra/cloudrun/postgres-roles.sql" > "$fixture/preflight-acl-$acl_case.log" 2>&1; then
    echo "third-party $acl_case ACL unexpectedly accepted" >&2; exit 1
  fi
  grep -q "$reason" "$fixture/preflight-acl-$acl_case.log"
  after=$(snapshot_catalog "$clone")
  [[ "$before" == "$after" ]]
  [[ "$(docker exec "$name" psql -U postgres -d "$clone" -Atc "$probe")" == t ]]
  [[ "$(docker exec "$name" psql -U postgres -d "$clone" -Atc "SELECT count(*) FROM pg_roles WHERE rolname IN ('warilink_migrator','warilink_app','warilink_backup')")" == 0 ]]
  echo "bootstrap third-party $acl_case ACL: rejected ($reason); catalog before=$before after=$after; product roles absent"
done
# Inject third-party schema ACL only into a temporary SQL copy at the postcondition boundary.
python - "$root/infra/cloudrun/postgres-roles.sql" "$fixture/third-party-injection.sql" <<'PYACL'
import pathlib, sys
src=pathlib.Path(sys.argv[1]).read_text()
marker='-- POSTCONDITIONS_BEGIN\n'
assert src.count(marker)==1
pathlib.Path(sys.argv[2]).write_text(src.replace(marker,marker+'GRANT USAGE ON SCHEMA public TO phase2a_acl_probe;\n',1))
PYACL
before=$(snapshot_catalog "$test_db")
if docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
  psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" < "$fixture/third-party-injection.sql" > "$fixture/third-party-post.log" 2>&1; then
  echo 'third-party postcondition ACL unexpectedly accepted' >&2; exit 1
fi
grep -q 'invalid direct ACL' "$fixture/third-party-post.log"
after=$(snapshot_catalog "$test_db")
[[ "$before" == "$after" ]]
[[ "$(docker exec "$name" psql -U postgres -d "$test_db" -Atc "SELECT count(*) FROM pg_roles WHERE rolname IN ('warilink_migrator','warilink_app','warilink_backup')")" == 0 ]]
[[ "$(docker exec "$name" psql -U postgres -d "$test_db" -Atc "SELECT count(*) FROM pg_roles WHERE rolname='phase2a_acl_probe'")" == 1 ]]
echo "bootstrap third-party postcondition: rejected (invalid direct ACL); catalog before=$before after=$after; product roles absent"
# The role was created by this run and grants exist only in disposable clone databases.
docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d postgres -c 'DROP OWNED BY phase2a_acl_probe'
for acl_case in $acl_cases; do
  clone="warilink_acl_${acl_case}_${run_id}"
  docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$clone" -c 'DROP OWNED BY phase2a_acl_probe'
done
docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" -c 'DROP ROLE phase2a_acl_probe'
# A deliberately conflicting role forces failure after two CREATE ROLE statements.
docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" -c 'CREATE ROLE warilink_backup NOLOGIN'
if docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
  psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" \
  < "$root/infra/cloudrun/postgres-roles.sql" > "$fixture/rollback.log" 2>&1; then
  echo 'conflicting role was accepted' >&2
  exit 1
fi
[[ "$(docker exec "$name" psql -U postgres -d "$test_db" -Atc \
  "SELECT count(*) FROM pg_roles WHERE rolname IN ('warilink_migrator','warilink_app')")" == 0 ]]
docker exec "$name" psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" -c 'DROP ROLE warilink_backup'
docker exec -i -e WARILINK_MIGRATOR_PASSWORD -e WARILINK_APP_PASSWORD -e WARILINK_BACKUP_PASSWORD "$name" \
  psql -q -v ON_ERROR_STOP=1 -U postgres -d "$test_db" < "$root/infra/cloudrun/postgres-roles.sql"
export PHASE2A_TEST_APP_URL="postgresql+psycopg://warilink_app:${WARILINK_APP_PASSWORD}@localhost:${port}/${test_db}?sslmode=verify-full&sslrootcert=${ca}"
export PHASE2A_TEST_ADMIN_URL="postgresql+psycopg://postgres:${POSTGRES_PASSWORD}@localhost:${port}/${test_db}?sslmode=verify-full&sslrootcert=${ca}"
export PHASE2A_TEST_MIGRATOR_URL="postgresql+psycopg://warilink_migrator:${WARILINK_MIGRATOR_PASSWORD}@localhost:${port}/${test_db}?sslmode=verify-full&sslrootcert=${ca}"
export PHASE2A_TEST_BACKUP_URL="postgresql+psycopg://warilink_backup:${WARILINK_BACKUP_PASSWORD}@localhost:${port}/${test_db}?sslmode=verify-full&sslrootcert=${ca}"
export WARILINK_MIGRATOR_DATABASE_URL="$PHASE2A_TEST_MIGRATOR_URL"
export PYTHONPATH="$root/apps/api"
if [[ -n "${PHASE2A_IMAGE:-}" ]]; then
  image_url="postgresql+psycopg://warilink_migrator:${WARILINK_MIGRATOR_PASSWORD}@localhost:5432/${test_db}?sslmode=verify-full&sslrootcert=%2Ffixture%2Fca.crt"
  for _ in 1 2; do
    docker run --rm --network "container:$name" --label "warilink.phase2a.run=$run_id" \
      -v "$fixture/ca.crt:/fixture/ca.crt:ro" -e "WARILINK_MIGRATOR_DATABASE_URL=$image_url" \
      "$PHASE2A_IMAGE" python -m app.ops.cloudrun_migrate
  done
  set +e
  docker run --rm --network "container:$name" --label "warilink.phase2a.run=$run_id" \
    -e WARILINK_MIGRATOR_DATABASE_URL=invalid "$PHASE2A_IMAGE" python -m app.ops.cloudrun_migrate
  invalid_status=$?
  set -e
  [[ "$invalid_status" == 3 ]]
else
  "$python_bin" -m app.ops.cloudrun_migrate
fi
"$python_bin" -m pytest "$root/infra/cloudrun/local-db/test_managed_integration.py" "$@"
