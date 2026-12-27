"""Smoke-test a built sqlctx Docker image in its API, MCP, PostgreSQL, and combined modes.

Usage: python3 scripts/docker_smoke_test.py IMAGE [--api-port PORT] [--modes api,mcp,postgres,both,noargs]

Each mode queries the LookML ``orders`` model so a missing parser or broken entrypoint fails the
check. Also verifies non-root execution, wildcard CORS handling without glob expansion,
zero-argument invocation, and absence of persisted plaintext secret files in ``/tmp``. Only the
standard library and the docker CLI are required: psql runs from the official postgres image
inside the server container's network namespace, so no PostgreSQL client or published port is
needed for that mode.
"""

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

STARTUP_TIMEOUT_SECONDS = 180
API_TOKEN = "smoke-test-token"
PG_USER = "smokeuser"
PG_PASSWORD = "smoke-pg-password"
PSQL_IMAGE = "postgres:17-alpine"


class SmokeTestError(Exception):
    pass


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True)


def container_running(name: str) -> bool:
    result = docker("inspect", "--format", "{{.State.Running}}", name, check=False)
    return result.stdout.strip() == "true"


def print_logs(name: str) -> None:
    logs = docker("logs", name, check=False)
    print(f"--- logs for {name} ---\n{logs.stdout}{logs.stderr}--- end logs ---", file=sys.stderr)


def wait_until(name: str, description: str, ready) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if ready():
            return
        if not container_running(name):
            raise SmokeTestError(f"container exited before {description}")
        time.sleep(1)
    raise SmokeTestError(f"timed out waiting for {description}")


def assert_no_tmp_secrets_and_non_root(name: str, secret_values: list[str]) -> None:
    uid_result = docker("exec", name, "id", "-u")
    if uid_result.stdout.strip() == "0":
        raise SmokeTestError(f"container {name} is running as root (UID 0)")
    files_result = docker("exec", name, "sh", "-c", "find /tmp -maxdepth 1 -type f")
    tmp_files = [line.strip() for line in files_result.stdout.splitlines() if line.strip()]
    for path in tmp_files:
        content = docker("exec", name, "cat", path, check=False).stdout
        for secret in secret_values:
            if secret and secret in content:
                raise SmokeTestError(f"secret leaked to temporary file {path} in container {name}")
        if path.startswith("/tmp/tmp."):
            raise SmokeTestError(f"entrypoint left mktemp file {path} in container {name}")


def http_json(
    url: str,
    payload: dict | None = None,
    token: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict | None, dict[str, str]]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.load(response), {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as error:
        return error.code, None, {k.lower(): v for k, v in error.headers.items()}


def check_api(image: str, port: int) -> str:
    name = f"sqlctx-smoke-api-{port}"
    docker("rm", "-f", name, check=False)
    docker(
        "run",
        "--detach",
        "--name",
        name,
        "--env",
        "SQLCTX_MODE=api",
        "--env",
        f"SQLCTX_API_TOKEN={API_TOKEN}",
        "--env",
        "SQLCTX_CORS_ORIGINS= * , https://example.com ",
        "--publish",
        f"127.0.0.1:{port}:4400",
        image,
        "--demo",
    )
    base_url = f"http://127.0.0.1:{port}"

    def ready() -> bool:
        try:
            with urllib.request.urlopen(f"{base_url}/readyz", timeout=5) as response:
                return response.status == 200
        except OSError:
            return False

    try:
        wait_until(name, "the API server to answer /readyz", ready)
        assert_no_tmp_secrets_and_non_root(name, [API_TOKEN])
        status, _, _ = http_json(f"{base_url}/models")
        if status != 401:
            raise SmokeTestError(f"unauthenticated /models returned {status}, expected 401")
        query = {"metrics": ["orders.order_count"], "dimensions": ["customers.region"]}
        origin = "https://cors-check.example"
        status, body, headers = http_json(
            f"{base_url}/query",
            query,
            token=API_TOKEN,
            extra_headers={"Origin": origin},
        )
        if status != 200 or not body or not body.get("rows"):
            raise SmokeTestError(f"/query returned {status}: {body}")
        # Credentialed middleware may echo the request's origin. It is deliberately
        # outside the explicit allowlist so only the wildcard can authorize it.
        if headers.get("access-control-allow-origin") not in {"*", origin}:
            raise SmokeTestError(
                f"SQLCTX_CORS_ORIGINS='*' failed (possible glob expansion): got {headers.get('access-control-allow-origin')!r}"
            )
        total = sum(row["order_count"] for row in body["rows"])
        if total <= 0:
            raise SmokeTestError(f"/query returned no orders: {body['rows']}")
        return f"/query orders.order_count by customers.region -> {len(body['rows'])} rows, {total} orders (wildcard CORS verified)"
    except Exception:
        print_logs(name)
        raise
    finally:
        docker("rm", "-f", name, check=False)


def check_noargs_api(image: str, port: int) -> str:
    """Verify invoking the container with zero CLI args ($# == 0) discovers /app/models."""
    name = f"sqlctx-smoke-noargs-{port}"
    docker("rm", "-f", name, check=False)
    docker(
        "run",
        "--detach",
        "--name",
        name,
        "--env",
        "SQLCTX_MODE=api",
        "--env",
        "SQLCTX_DB=/app/models/demo.duckdb",
        "--env",
        f"SQLCTX_API_TOKEN={API_TOKEN}",
        "--publish",
        f"127.0.0.1:{port}:4400",
        image,
    )
    base_url = f"http://127.0.0.1:{port}"

    def ready() -> bool:
        try:
            with urllib.request.urlopen(f"{base_url}/readyz", timeout=5) as response:
                return response.status == 200
        except OSError:
            return False

    try:
        wait_until(name, "the zero-arg API server to answer /readyz", ready)
        assert_no_tmp_secrets_and_non_root(name, [API_TOKEN])
        query = {"metrics": ["orders.order_count"], "dimensions": ["orders.status"]}
        status, body, _ = http_json(f"{base_url}/query", query, token=API_TOKEN)
        if status != 200 or not body or not body.get("rows"):
            raise SmokeTestError(f"zero-arg /query returned {status}: {body}")
        return f"zero-arg API /query -> {len(body['rows'])} rows"
    except Exception:
        print_logs(name)
        raise
    finally:
        docker("rm", "-f", name, check=False)


def check_mcp(image: str) -> str:
    process = subprocess.Popen(
        ["docker", "run", "--interactive", "--rm", "--env", "SQLCTX_MODE=mcp", image, "--demo"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )

    def send(message: dict) -> None:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def receive(request_id: int) -> dict:
        received = {}

        def read() -> None:
            for line in process.stdout:
                if line.strip():
                    message = json.loads(line)
                    if message.get("id") == request_id:
                        received["message"] = message
                        return

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(STARTUP_TIMEOUT_SECONDS)
        if "message" not in received:
            raise SmokeTestError(f"no MCP response to request {request_id} (exit code {process.poll()})")
        if "error" in received["message"]:
            raise SmokeTestError(f"MCP request {request_id} failed: {received['message']['error']}")
        return received["message"]["result"]

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "docker-smoke-test", "version": "0"},
                },
            }
        )
        server_name = receive(1)["serverInfo"]["name"]
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "run_query",
                    "arguments": {"metrics": ["orders.order_count"], "dimensions": ["orders.status"]},
                },
            }
        )
        result = receive(2)
        if result.get("isError"):
            raise SmokeTestError(f"run_query failed: {result['content']}")
        rows = json.loads(result["content"][0]["text"])["rows"]
        if not rows:
            raise SmokeTestError("run_query returned no rows")
        return f"{server_name} run_query orders.order_count by orders.status -> {len(rows)} rows"
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()


def _psql_in_container(
    name: str, sql: str, username: str = "any", password: str = "any"
) -> subprocess.CompletedProcess:
    return docker(
        "run",
        "--rm",
        "--network",
        f"container:{name}",
        "--env",
        f"PGPASSWORD={password}",
        PSQL_IMAGE,
        "psql",
        "--host=127.0.0.1",
        "--port=5433",
        f"--username={username}",
        "--dbname=sqlctx",
        "--no-psqlrc",
        "--tuples-only",
        "--no-align",
        "--command",
        sql,
        check=False,
    )


def check_postgres(image: str) -> str:
    name = "sqlctx-smoke-postgres"
    docker("rm", "-f", name, check=False)
    docker(
        "run",
        "--detach",
        "--name",
        name,
        "--env",
        f"SQLCTX_USERNAME={PG_USER}",
        "--env",
        f"SQLCTX_PASSWORD={PG_PASSWORD}",
        image,
        "--demo",
    )

    try:
        docker("pull", "--quiet", PSQL_IMAGE)
        wait_until(
            name,
            "the PostgreSQL server to accept queries",
            lambda: _psql_in_container(name, "SELECT 1", username=PG_USER, password=PG_PASSWORD).returncode == 0,
        )
        assert_no_tmp_secrets_and_non_root(name, [PG_PASSWORD])
        summary = []
        for sql in [
            "SELECT category, product_count FROM semantic_layer.products GROUP BY category ORDER BY category",
            "SELECT region, customer_count FROM semantic_layer.customers GROUP BY region ORDER BY region",
            "SELECT status, order_count FROM semantic_layer.orders GROUP BY status ORDER BY status",
        ]:
            result = _psql_in_container(name, sql, username=PG_USER, password=PG_PASSWORD)
            rows = [line for line in result.stdout.splitlines() if line.strip()]
            # The server reports some query errors as empty results, so require rows.
            if result.returncode != 0 or not rows:
                raise SmokeTestError(f"{sql!r} returned {result.returncode}: {result.stdout}{result.stderr}")
            summary.append(f"{sql.split(' FROM ')[1].split()[0]}: {len(rows)} rows")
        return ", ".join(summary)
    except Exception:
        print_logs(name)
        raise
    finally:
        docker("rm", "-f", name, check=False)


def _require_clean_eof(process: subprocess.Popen, timeout: float = 30) -> None:
    process.stdin.close()
    try:
        status = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise SmokeTestError("both mode did not shut down after MCP EOF") from error
    if status != 0:
        raise SmokeTestError(f"both mode exited with status {status} after MCP EOF")


def check_both(image: str) -> str:
    """Verify SQLCTX_MODE=both runs MCP and PostgreSQL together and shuts down cleanly."""
    name = "sqlctx-smoke-both"
    docker("rm", "-f", name, check=False)
    docker("pull", "--quiet", PSQL_IMAGE)
    process = subprocess.Popen(
        [
            "docker",
            "run",
            "--interactive",
            "--name",
            name,
            "--env",
            "SQLCTX_MODE=both",
            "--env",
            "SQLCTX_DEMO=1",
            "--env",
            f"SQLCTX_USERNAME={PG_USER}",
            "--env",
            f"SQLCTX_PASSWORD={PG_PASSWORD}",
            image,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )

    def send(message: dict) -> None:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    def receive(request_id: int) -> dict:
        received = {}

        def read() -> None:
            for line in process.stdout:
                if line.strip():
                    message = json.loads(line)
                    if message.get("id") == request_id:
                        received["message"] = message
                        return

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(STARTUP_TIMEOUT_SECONDS)
        if "message" not in received:
            raise SmokeTestError(f"no MCP response in both mode (exit code {process.poll()})")
        if "error" in received["message"]:
            raise SmokeTestError(f"MCP request {request_id} failed in both mode: {received['message']['error']}")
        return received["message"]["result"]

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "docker-smoke-test", "version": "0"},
                },
            }
        )
        server_name = receive(1)["serverInfo"]["name"]
        wait_until(
            name,
            "the PostgreSQL server in both mode to accept queries",
            lambda: _psql_in_container(name, "SELECT 1", username=PG_USER, password=PG_PASSWORD).returncode == 0,
        )
        assert_no_tmp_secrets_and_non_root(name, [PG_PASSWORD])
        pg_result = _psql_in_container(
            name,
            "SELECT status, order_count FROM semantic_layer.orders GROUP BY status ORDER BY status",
            username=PG_USER,
            password=PG_PASSWORD,
        )
        pg_rows = [line for line in pg_result.stdout.splitlines() if line.strip()]
        if pg_result.returncode != 0 or not pg_rows:
            raise SmokeTestError(f"both-mode psql query failed: {pg_result.stdout}{pg_result.stderr}")
        _require_clean_eof(process)
        return f"both mode ({server_name} + postgres -> {len(pg_rows)} rows)"
    except Exception:
        print_logs(name)
        raise
    finally:
        docker("rm", "-f", name, check=False)
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdin.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("image")
    parser.add_argument("--api-port", type=int, default=4400, help="host port published for the API check")
    parser.add_argument("--modes", default="api,noargs,mcp,postgres,both", help="comma-separated modes to check")
    args = parser.parse_args()

    checks = {
        "api": lambda: check_api(args.image, args.api_port),
        "noargs": lambda: check_noargs_api(args.image, args.api_port),
        "mcp": lambda: check_mcp(args.image),
        "postgres": lambda: check_postgres(args.image),
        "both": lambda: check_both(args.image),
    }
    failed = False
    for mode in args.modes.split(","):
        try:
            print(f"PASS {mode}: {checks[mode]()}", flush=True)
        except Exception as error:
            failed = True
            print(f"FAIL {mode}: {error}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
