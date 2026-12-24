#!/bin/bash

mkdir -p ./minio_data
mkdir -p ./archive/python-scripts
mkdir -p ./trino_data
mkdir -p ./user_data

chmod -R 777 ./minio_data
chmod -R 777 ./archive/python-scripts
chmod -R 777 ./trino_data
chmod -R 777 ./user_data

failed() {    # service: did its container end with an error?
    local code
    code=$(docker inspect --format '{{.State.ExitCode}}' "$(docker compose ps --all --quiet "$1" 2>/dev/null)" 2>/dev/null)
    [ "${code:-0}" != 0 ]
}

if ! docker compose up -d; then
    echo "The stack did not start. Output of the start-up check (deploy/compose-preflight.sh):" >&2
    docker compose logs preflight >&2 || true
    # After a refusal by the check nothing else has run. Otherwise one of the other
    # services that run once at every start may have stopped it.
    failed preflight && exit 1
    for service in polaris-bootstrap setup_bucket polaris-setup superset-init; do
        failed "$service" || continue
        echo "Set-up service $service failed. The end of its output:" >&2
        # Superset's set-up script prints the admin password in the line left out here.
        docker compose logs --tail 40 "$service" 2>&1 | grep -v 'Setting up admin user' >&2
    done
    exit 1
fi

# The ports below listen on 127.0.0.1 unless LAKEHOUSE_BIND_ADDR / TRINO_BIND_ADDR /
# SPARK_UI_BIND_ADDR in .env say otherwise (see .env.example).
echo -e " - MinIO   : http://localhost:9001 [Example] (ID: AAAAA / PW: BBBBBBBB)"
echo -e " - Polaris : http://localhost:8181"
echo -e " - Trino   : http://localhost:8080"
echo -e " - Superset: http://localhost:8088"
echo -e " - Spark UI: http://localhost:4040 (Activated when the job runs)"

docker compose ps