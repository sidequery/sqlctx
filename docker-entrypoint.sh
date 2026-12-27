#!/bin/sh
set -eu
umask 077

# SQLCTX_MODE: "serve" (default), "mcp", "api", or "both"
MODE="${SQLCTX_MODE:-serve}"
# The CLI resolves --port and project config after processing entrypoint flags.
export _SQLCTX_DOCKER_PORT_FILE=/tmp/sqlctx-server-port

# Expose a secret on file descriptor 3 via an unlinked private file so no
# plaintext credential remains in /tmp (even across exec) or in argv.
open_secret_fd() {
    secret_tmp=$(mktemp)
    chmod 600 "$secret_tmp"
    printf '%s\n' "$1" > "$secret_tmp"
    exec 3<"$secret_tmp"
    rm -f "$secret_tmp"
    if [ -e /dev/fd/3 ]; then
        SECRET_FD_PATH=/dev/fd/3
    else
        SECRET_FD_PATH=/proc/self/fd/3
    fi
}

clear_secret_env() {
    unset SQLCTX_PASSWORD SQLCTX_API_TOKEN
}

run_serve() {
    orig_count=$#
    set -- "$@" sqlctx server postgres --host 0.0.0.0
    if [ -n "${SQLCTX_CONNECTION:-}" ]; then
        set -- "$@" --connection "$SQLCTX_CONNECTION"
    fi
    if [ -n "${SQLCTX_DB:-}" ]; then
        set -- "$@" --db "$SQLCTX_DB"
    fi
    if [ -n "${SQLCTX_USERNAME:-}" ]; then
        set -- "$@" --username "$SQLCTX_USERNAME"
    fi
    if [ -n "${SQLCTX_PASSWORD:-}" ]; then
        open_secret_fd "$SQLCTX_PASSWORD"
        set -- "$@" --password-file "$SECRET_FD_PATH"
    fi
    if [ -n "${SQLCTX_PORT:-}" ]; then
        set -- "$@" --port "$SQLCTX_PORT"
    fi
    if [ -n "${SQLCTX_DEMO:-}" ]; then
        set -- "$@" --demo
    fi
    while [ "$orig_count" -gt 0 ]; do
        set -- "$@" "$1"
        shift
        orig_count=$((orig_count - 1))
    done
    clear_secret_env
    exec "$@"
}

run_mcp() {
    orig_count=$#
    set -- "$@" sqlctx server mcp
    if [ -n "${SQLCTX_CONNECTION:-}" ]; then
        set -- "$@" --connection "$SQLCTX_CONNECTION"
    fi
    if [ -n "${SQLCTX_DB:-}" ]; then
        set -- "$@" --db "$SQLCTX_DB"
    fi
    if [ -n "${SQLCTX_DEMO:-}" ]; then
        set -- "$@" --demo
    fi
    while [ "$orig_count" -gt 0 ]; do
        set -- "$@" "$1"
        shift
        orig_count=$((orig_count - 1))
    done
    clear_secret_env
    exec "$@"
}

run_api() {
    orig_count=$#
    set -- "$@" sqlctx server api --host 0.0.0.0
    if [ -n "${SQLCTX_CONNECTION:-}" ]; then
        set -- "$@" --connection "$SQLCTX_CONNECTION"
    fi
    if [ -n "${SQLCTX_DB:-}" ]; then
        set -- "$@" --db "$SQLCTX_DB"
    fi
    if [ -n "${SQLCTX_API_TOKEN:-}" ]; then
        open_secret_fd "$SQLCTX_API_TOKEN"
        set -- "$@" --auth-token-file "$SECRET_FD_PATH"
    fi
    if [ -n "${SQLCTX_API_PORT:-}" ]; then
        set -- "$@" --port "$SQLCTX_API_PORT"
    fi
    if [ -n "${SQLCTX_MAX_REQUEST_BODY_BYTES:-}" ]; then
        set -- "$@" --max-request-body-bytes "$SQLCTX_MAX_REQUEST_BODY_BYTES"
    fi
    if [ -n "${SQLCTX_CORS_ORIGINS:-}" ]; then
        OLD_IFS=$IFS
        IFS=','
        set -f
        for ORIGIN in $SQLCTX_CORS_ORIGINS; do
            ORIGIN=${ORIGIN#"${ORIGIN%%[![:space:]]*}"}
            ORIGIN=${ORIGIN%"${ORIGIN##*[![:space:]]}"}
            if [ -n "$ORIGIN" ]; then
                set -- "$@" --cors-origin "$ORIGIN"
            fi
        done
        set +f
        IFS=$OLD_IFS
    fi
    if [ -n "${SQLCTX_DEMO:-}" ]; then
        set -- "$@" --demo
    fi
    while [ "$orig_count" -gt 0 ]; do
        set -- "$@" "$1"
        shift
        orig_count=$((orig_count - 1))
    done
    clear_secret_env
    exec "$@"
}

run_both() {
    # Isolate the PostgreSQL server password FD to the background subshell.
    (
        set -- sqlctx server postgres --host 0.0.0.0
        if [ -n "${SQLCTX_CONNECTION:-}" ]; then
            set -- "$@" --connection "$SQLCTX_CONNECTION"
        fi
        if [ -n "${SQLCTX_DB:-}" ]; then
            set -- "$@" --db "$SQLCTX_DB"
        fi
        if [ -n "${SQLCTX_USERNAME:-}" ]; then
            set -- "$@" --username "$SQLCTX_USERNAME"
        fi
        if [ -n "${SQLCTX_PASSWORD:-}" ]; then
            open_secret_fd "$SQLCTX_PASSWORD"
            set -- "$@" --password-file "$SECRET_FD_PATH"
        fi
        if [ -n "${SQLCTX_PORT:-}" ]; then
            set -- "$@" --port "$SQLCTX_PORT"
        fi
        if [ -n "${SQLCTX_DEMO:-}" ]; then
            set -- "$@" --demo
        fi
        clear_secret_env
        exec "$@"
    ) &
    SERVE_PID=$!
    clear_secret_env

    MCP_PID=""
    cleanup_both() {
        if [ -n "$MCP_PID" ]; then
            kill "$MCP_PID" 2>/dev/null || true
            wait "$MCP_PID" 2>/dev/null || true
        fi
        kill "$SERVE_PID" 2>/dev/null || true
        wait "$SERVE_PID" 2>/dev/null || true
    }
    trap 'cleanup_both; exit 143' TERM
    trap 'cleanup_both; exit 130' INT
    trap 'cleanup_both' EXIT

    orig_count=$#
    set -- "$@" sqlctx server mcp
    if [ -n "${SQLCTX_CONNECTION:-}" ]; then
        set -- "$@" --connection "$SQLCTX_CONNECTION"
    fi
    if [ -n "${SQLCTX_DB:-}" ]; then
        set -- "$@" --db "$SQLCTX_DB"
    fi
    if [ -n "${SQLCTX_DEMO:-}" ]; then
        set -- "$@" --demo
    fi
    while [ "$orig_count" -gt 0 ]; do
        set -- "$@" "$1"
        shift
        orig_count=$((orig_count - 1))
    done

    # Preserve stdio for the MCP server while allowing signal traps to fire.
    exec 4<&0
    "$@" <&4 4<&- &
    MCP_PID=$!
    exec 4<&-

    status=0
    wait "$MCP_PID" || status=$?
    MCP_PID=""
    exit "$status"
}

case "$MODE" in
    serve)
        run_serve "$@"
        ;;
    mcp)
        run_mcp "$@"
        ;;
    api)
        run_api "$@"
        ;;
    both)
        run_both "$@"
        ;;
    *)
        echo "Unknown SQLCTX_MODE: $MODE (use serve, mcp, api, or both)" >&2
        exit 1
        ;;
esac
