#!/bin/sh
# Start-up check for the Compose stack: run by the `preflight` service before anything
# that publishes a port, and runnable by hand (sh deploy/compose-preflight.sh).
#
# The stack ships development credentials so that an empty .env works. That is only
# acceptable while its ports answer on this machine alone, which is the default
# (LAKEHOUSE_BIND_ADDR=127.0.0.1). Publishing MinIO, Polaris and Superset to other
# machines with those credentials hands them the whole lakehouse, so that is refused.
set -eu

loopback() {
    case "$1" in
        127.*|localhost|::1|"[::1]") return 0 ;;
    esac
    return 1
}

bind="${LAKEHOUSE_BIND_ADDR:-127.0.0.1}"
unchanged=""

check() {    # NAME  current-value  development-default
    if [ -z "$2" ] || [ "$2" = "$3" ]; then
        unchanged="$unchanged $1"
    fi
}

if ! loopback "$bind"; then
    check MINIO_ROOT_PASSWORD "${MINIO_ROOT_PASSWORD:-}" minioadmin
    check AWS_SECRET_ACCESS_KEY "${AWS_SECRET_ACCESS_KEY:-}" minioadmin
    check POLARIS_ROOT_CLIENT_SECRET "${POLARIS_ROOT_CLIENT_SECRET:-}" s3cr3t
    check SUPERSET_SECRET_KEY "${SUPERSET_SECRET_KEY:-}" this_is_a_very_secret_key
    check SUPERSET_ADMIN_PASSWORD "${SUPERSET_ADMIN_PASSWORD:-}" admin
fi

if [ -n "$unchanged" ]; then
    {
        echo "preflight: refusing to start the stack."
        echo "  LAKEHOUSE_BIND_ADDR=$bind makes MinIO, Polaris and Superset reachable from other"
        echo "  machines, but these still have their built-in development value (or none):"
        echo "     $unchanged"
        echo "  Set them in .env (see .env.example), or leave LAKEHOUSE_BIND_ADDR at 127.0.0.1"
        echo "  and reach the stack through an SSH tunnel:"
        echo "      ssh -L 8088:localhost:8088 -L 9001:localhost:9001 <this host>"
        case "$unchanged" in
            *POLARIS_ROOT_CLIENT_SECRET*)
                echo "  A Polaris catalog that exists already keeps the root secret it was created with."
                echo "  Change it there first: .env.example says how, at POLARIS_ROOT_CLIENT_SECRET." ;;
        esac
    } >&2
    exit 1
fi

open_port() {    # NAME  address  what it publishes
    if ! loopback "$2"; then
        echo "preflight: WARNING: $1=$2 publishes $3 to other machines, and it has no login." >&2
    fi
}
open_port TRINO_BIND_ADDR "${TRINO_BIND_ADDR:-127.0.0.1}" \
    "Trino (8080), which acts on the catalog with its root credential,"
open_port SPARK_UI_BIND_ADDR "${SPARK_UI_BIND_ADDR:-127.0.0.1}" \
    "the Spark UI (4040-4045), which shows job settings and can stop jobs,"

echo "preflight: ok (published ports listen on $bind)"
