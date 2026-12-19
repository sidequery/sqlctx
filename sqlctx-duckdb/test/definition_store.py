"""Exercise the same definition-store contract through independent DuckDB processes."""

import os
import select
import subprocess
from contextlib import contextmanager
from pathlib import Path

from test_catalog_host import execute, literal


@contextmanager
def open_transaction(setup, sql):
    """Pause a CLI writer after its private statements, before commit."""
    extension = Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()
    args = [
        str(Path(os.environ["SQLCTX_DUCKDB_BINARY"]).resolve()),
        "-unsigned",
        "-batch",
        "-no-init",
        "-noheader",
        "-csv",
        "-bail",
        ":memory:",
    ]
    with subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as proc:
        try:
            proc.stdin.write(
                f".output /dev/null\nset threads = 2;\nload {literal(str(extension))};\n"
                f"{setup}\nbegin;\n{sql}\n.output stdout\nselect 'ready';\n"
            )
            proc.stdin.flush()
            assert select.select([proc.stdout], [], [], 30)[0], "Timed out waiting for writer"
            marker = proc.stdout.readline().strip()
            assert marker == "ready", proc.stderr.read() if not marker else marker
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()


def check_rollback(setup, definitions, orders):
    guard = f"select definition_sql as token from {definitions} where view_name = '';"
    query = "select aggregate(aov) as aov from sales_v;"
    original, average = execute(guard + query, setup=setup)
    assert average == [{"aov": 40}]
    assert len(original) == 1
    changed, total, dropped = execute(
        f"begin; create or replace view sales_v as select sum(amount) as measure aov from {orders};"
        f"{guard} {query} drop view sales_v; select view_name from {definitions}; rollback;",
        setup=setup,
    )
    assert len(changed) == 1 and changed != original
    assert int(total[0]["aov"]) == 120
    assert dropped == [{"view_name": ""}]
    assert execute(guard + query, setup=setup) == [original, average]


def check_conflicting_creates(setup, definitions, orders, schedule):
    contender = f"create view totals as select max(amount) as measure revenue from {orders};"
    first = f"select * from {definitions};" if schedule == "stale" else contender
    with open_transaction(setup, first) as proc:
        if schedule != "bootstrap":
            assert execute(f"select view_name from {definitions} order by view_name;", setup=setup) == [
                [{"view_name": ""}, {"view_name": "sales_v"}]
            ]
        execute(f"create view totals as select sum(amount) as measure revenue from {orders};", setup=setup)
        _, error = proc.communicate((contender if schedule == "stale" else "") + "commit;\n", timeout=30)
        # A file path can include the pytest name "conflicting_creates".
        # Verify a backend rejection, not an unrelated error mentioning it.
        assert proc.returncode > 0 and "INTERNAL Error" not in error, error
        assert "Transaction conflict" in error or "Conflict_409" in error, error
    rows, result = execute(
        f"select view_name from {definitions} order by view_name;select aggregate(revenue) as total from totals;",
        setup=setup,
    )
    names = ["", "totals"] if schedule == "bootstrap" else ["", "sales_v", "totals"]
    assert [row["view_name"] for row in rows] == names
    assert int(result[0]["total"]) == 120
    # The abandoned transaction must leave a usable guard for a fresh writer.
    execute(contender.replace("view totals", "view peak"), setup=setup)
    assert execute("select aggregate(revenue) as value from peak;", setup=setup) == [[{"value": 80}]]
