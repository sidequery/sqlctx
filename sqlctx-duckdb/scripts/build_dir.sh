#!/bin/sh
# Print the folder that holds this checkout's DuckDB build.
#
# A build writes gigabytes. When mbx manages build output on this machine, put
# DuckDB's beside it, on whichever drive mbx uses. `mbx settings set cache_dir`
# then moves both. Without mbx, and in CI, build inside the checkout.
#
# `--check DIR` fails when DIR is on a different drive from that folder.
set -eu

project=$(cd "$(dirname "$0")/.." && pwd -P)
root=$project
if [ -n "${SQLCTX_DUCKDB_BUILD_DIR:-}" ]; then
    case "$SQLCTX_DUCKDB_BUILD_DIR" in
    /*) root=$SQLCTX_DUCKDB_BUILD_DIR ;;
    # The build changes directory, so a relative path needs a fixed start.
    *) root=$project/$SQLCTX_DUCKDB_BUILD_DIR ;;
    esac
elif [ -z "${CI:-}" ] && command -v mbx >/dev/null 2>&1; then
    cache=$(mbx settings get cache_dir)
    case "$cache" in
    /*)
        checkout=$(dirname "$project")
        id=$(printf %s "$checkout" | cksum | cut -d ' ' -f 1)
        # Short, because mbx puts a socket below it and socket paths are limited.
        name=$(basename "$checkout" | cut -c 1-10)
        root=$(dirname "$cache")/sqlctx-duckdb/$name-$id
        ;;
    esac
fi

# Creating the folder of an unplugged drive would fill the startup disk.
case "$root" in
/Volumes/*)
    volume=/Volumes/$(printf %s "$root" | cut -d / -f 3)
    if ! mount | grep -qF " on $volume ("; then
        echo "The DuckDB build belongs on $volume, which is not mounted. Nothing was built." >&2
        exit 1
    fi
    ;;
esac

if [ "${1:-}" = --check ]; then
    [ "$root" != "$project" ] || exit 0
    drive() { df -P "$1" | awk 'NR == 2 { print $1 }'; }
    mkdir -p "$root"
    if [ "$(drive "$2")" != "$(drive "$root")" ]; then
        echo "$2 is on the wrong drive. Build with make, or use a folder under $root." >&2
        exit 1
    fi
    exit 0
fi
echo "$root"
