#!/usr/bin/env bash
# Run a command against a disposable, real Apache Iceberg REST catalog.
# Exports SQLCTX_ICEBERG_REST_URI; requires Docker and curl.
# Attach with AUTHORIZATION_TYPE 'none', STAGE_CREATE_TABLES false. The latter
# lets the catalog establish local metadata storage before DuckDB writes CTAS
# manifests; object stores normally do not require directories to exist.
set -euo pipefail

if [[ $# -eq 0 ]]; then
    echo "Usage: $0 COMMAND [ARG ...]" >&2
    exit 2
fi

# Multi-platform manifest for apache/iceberg-rest-fixture:1.10.0.
image=apache/iceberg-rest-fixture@sha256:df2e9dd421928b7aab01557678ce8e2bb73064d0e253baebd72adad3439ffc2e
scratch=$(mktemp -d "${TMPDIR:-/tmp}/sqlctx-iceberg.XXXXXX")
# Resolve macOS /var -> /private/var so metadata paths match on both sides.
scratch=$(cd "$scratch" && pwd -P)
container=
cleanup() {
    status=$?
    if [[ -n "$container" ]]; then
        if [[ $status -ne 0 ]]; then
            docker logs --tail 100 "$container" >&2 || true
        fi
        docker rm -f "$container" >/dev/null || true
    fi
    rm -rf "$scratch"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir "$scratch/warehouse"
# Hadoop's Unix login requires a passwd entry even when --user is numeric.
# Matching the host UID keeps metadata writable by host DuckDB on Linux too.
printf 'root:x:0:0:root:/tmp:/bin/sh\n' > "$scratch/passwd"
if [[ $(id -u) -ne 0 ]]; then
    printf 'iceberg:x:%s:%s:Iceberg fixture:/tmp:/bin/sh\n' "$(id -u)" "$(id -g)" >> "$scratch/passwd"
fi
container=$(docker run --detach --rm \
    --user "$(id -u):$(id -g)" \
    --publish 127.0.0.1::8181 \
    --mount "type=bind,source=$scratch/passwd,target=/etc/passwd,readonly" \
    --mount "type=bind,source=$scratch/warehouse,target=$scratch/warehouse" \
    --env "CATALOG_WAREHOUSE=$scratch/warehouse" \
    --env CATALOG_IO__IMPL=org.apache.iceberg.hadoop.HadoopFileIO \
    --env 'CATALOG_URI=jdbc:sqlite:/tmp/iceberg_catalog.db?journal_mode=WAL' \
    "$image")
port=$(docker port "$container" 8181/tcp)
export SQLCTX_ICEBERG_REST_URI="http://$port"

ready=false
for ((attempt = 0; attempt < 60; attempt++)); do
    if curl --silent --fail --max-time 2 "$SQLCTX_ICEBERG_REST_URI/v1/config" >/dev/null; then
        ready=true
        break
    fi
    if [[ $(docker inspect --format '{{.State.Running}}' "$container") != true ]]; then
        break
    fi
    sleep 1
done
if [[ "$ready" != true ]]; then
    echo 'Iceberg REST catalog failed to become ready' >&2
    exit 1
fi

"$@"
