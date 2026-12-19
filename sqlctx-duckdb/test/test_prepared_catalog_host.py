"""PreparedCatalog.tla traces against native catalog and session state."""

import os
from pathlib import Path

import pytest
from test_catalog_host import execute, literal

SETUP = """
create table orders(id int,amount int);
insert into orders values (1,10),(2,20);
model first_model from orders (
 primary key (id)
 sum(amount) as measure_value
);
model second_model from orders (
 primary key (id)
 sum(amount) as measure_value
);
model first_model;
prepare replace_active as create or replace metric measure_value as count(*);
prepare first_total as select measure_value from first_model;
prepare second_total as select measure_value from second_model;
"""


def test_prepared_read_and_write_follow_active_model_across_rollback():
    results = execute(
        """
        begin;
        model second_model;
        model second_model;
        execute replace_active;
        execute first_total;
        execute second_total;
        rollback;
        execute replace_active;
        execute first_total;
        execute second_total;
        """,
        setup=SETUP,
    )
    # Both the write target and the prepared reads must be rebound. Rollback
    # restores the model at transaction entry despite repeated MODEL changes.
    totals = [int(rows[0]["measure_value"]) for rows in results if rows and "measure_value" in rows[0]]
    assert totals == [30, 2, 2, 30]


def test_prepared_reader_preserves_snapshot_and_session_preference():
    duckdb = pytest.importorskip("duckdb")
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as writer:
        writer.execute(f"load {literal(str(Path(os.environ['SQLCTX_DUCKDB_EXTENSION']).resolve()))}")
        writer.execute(SETUP)
        with writer.cursor() as reader:
            reader.execute("model second_model")
            reader.execute("prepare first_total as select measure_value from first_model")
            reader.execute("prepare replace_active as create or replace metric measure_value as count(*)")
            reader.begin()
            assert reader.execute("execute first_total").fetchall() == [(30,)]
            writer.begin()
            writer.execute("execute replace_active")
            assert writer.execute("execute first_total").fetchall() == [(2,)]
            assert reader.execute("execute first_total").fetchall() == [(30,)]
            writer.commit()
            assert reader.execute("execute first_total").fetchall() == [(30,)]
            reader.commit()
            assert reader.execute("execute first_total").fetchall() == [(2,)]
            reader.execute("execute replace_active")
            assert writer.execute("execute second_total").fetchall() == [(2,)]
