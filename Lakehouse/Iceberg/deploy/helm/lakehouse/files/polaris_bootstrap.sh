#!/bin/sh
# Bootstrap the Polaris realm, and succeed when it is already there.
#
# The admin tool creates the catalog schema in Postgres and the root principal. It
# runs at every `docker compose up`, and at every `helm install` that finds the
# database of an earlier release. Against a realm that exists, the admin tool of
# Polaris 1.5.0 stops with exit code 3 ("... has already been bootstrapped"), which
# kept the server from starting; from 1.7.0 on the tool skips the realm and exits 0.
# Every other failure, such as a database that is not reachable or a schema version
# the release does not accept, still fails.
#
# Used by docker-compose.yml (polaris-bootstrap) and by the chart's bootstrap Job.
# Needs POLARIS_REALM, POLARIS_ROOT_CLIENT_ID and POLARIS_ROOT_CLIENT_SECRET, and
# the datasource settings of the admin tool, in the environment.

: "${POLARIS_REALM:?POLARIS_REALM is not set}"
: "${POLARIS_ROOT_CLIENT_ID:?POLARIS_ROOT_CLIENT_ID is not set}"
: "${POLARIS_ROOT_CLIENT_SECRET:?POLARIS_ROOT_CLIENT_SECRET is not set}"

output=$(java -jar /deployments/polaris-admin-tool.jar bootstrap -r "$POLARIS_REALM" \
    -c "$POLARIS_REALM,$POLARIS_ROOT_CLIENT_ID,$POLARIS_ROOT_CLIENT_SECRET" 2>&1)
status=$?
printf '%s\n' "$output"
[ "$status" -eq 0 ] && exit 0

case $output in
    *"has already been bootstrapped"*)
        echo "polaris-bootstrap: realm '$POLARIS_REALM' exists, nothing to do." \
             "Its root secret is the one stored at the first bootstrap."
        exit 0
        ;;
esac
echo "polaris-bootstrap: the admin tool failed with exit code $status" >&2
exit "$status"
