#!/bin/bash

mkdir -p ./minio_data
mkdir -p ./archive/python-scripts
mkdir -p ./trino_data
mkdir -p ./user_data

chmod -R 777 ./minio_data
chmod -R 777 ./archive/python-scripts
chmod -R 777 ./trino_data
chmod -R 777 ./user_data

if ! docker compose up -d; then
    echo "The stack did not start. Output of the start-up check (deploy/compose-preflight.sh):" >&2
    docker compose logs preflight >&2 || true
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