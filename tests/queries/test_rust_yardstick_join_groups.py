"""Exercise imported view group correlations through the strict Rust engine."""

import pytest

from sqlctx import SemanticLayer
from sqlctx.loaders import load_from_directory


@pytest.fixture
def joined_layer(tmp_path):
    pytest.importorskip("sqlctx_rs", reason="Requires the built Rust extension")
    (tmp_path / "measures.sql").write_text(
        """
        CREATE VIEW w AS SELECT *, SUM(x) AS MEASURE m FROM t;
        CREATE VIEW p AS SELECT y + 0 AS y, x, SUM(x) AS MEASURE m FROM t;
        CREATE VIEW v AS SELECT y, x, SUM(x) AS MEASURE m FROM t;
        CREATE VIEW mixed AS SELECT y, SUM(x) AS MEASURE m, m AT (VISIBLE) + SUM(x) AS MEASURE combined FROM t;
        """
    )
    with SemanticLayer(connection="duckdb:///:memory:", engine="rust", fallback=False) as layer:
        layer.adapter.execute("CREATE TABLE t(y INTEGER, x INTEGER)")
        layer.adapter.execute("INSERT INTO t VALUES (1,10),(2,20),(3,30)")
        layer.adapter.execute("CREATE TABLE d(y INTEGER, r VARCHAR)")
        layer.adapter.execute("INSERT INTO d VALUES (1,'a'),(2,'b'),(4,'c')")
        load_from_directory(layer, tmp_path)
        yield layer


@pytest.mark.parametrize("view", ["w", "p", "v"])
def test_using_key_tracks_preserved_side(joined_layer, view):
    assert joined_layer.sql(
        f"SELECT y, AGGREGATE(m) FROM {view} LEFT JOIN d USING(y) GROUP BY y ORDER BY 1"
    ).fetchall() == [(1, 10), (2, 20), (3, 30)]
    assert joined_layer.sql(
        f"SELECT y+1, AGGREGATE(m) FROM {view} RIGHT JOIN (VALUES (1),(4)) d(y) USING(y) GROUP BY y+1 ORDER BY 1"
    ).fetchall() == [(2, 10), (5, None)]
    assert joined_layer.sql(
        f"SELECT y, AGGREGATE(m) FROM {view} FULL JOIN d USING(y) GROUP BY y ORDER BY 1"
    ).fetchall() == [(1, 10), (2, 20), (3, 30), (4, None)]


@pytest.mark.parametrize("view", ["w", "p", "v"])
def test_unqualified_group_tracks_its_owner(joined_layer, view):
    assert joined_layer.sql(
        f"SELECT x, AGGREGATE(m) FROM {view} a JOIN d ON d.y=a.y GROUP BY x ORDER BY 1"
    ).fetchall() == [(10, 10), (20, 20)]
    assert joined_layer.sql(
        f"SELECT r, AGGREGATE(m) FROM {view} a JOIN d ON d.y=a.y GROUP BY r ORDER BY 1"
    ).fetchall() == [("a", 30), ("b", 30)]


@pytest.mark.parametrize("view", ["w", "p", "v"])
def test_modifier_keeps_independent_equijoin_group(joined_layer, view):
    assert joined_layer.sql(
        f"SELECT d.id+1, AGGREGATE(m) AT (ALL x), AGGREGATE(m) AT (SET x=10) FROM {view} a "
        "JOIN (VALUES (1), (2), (2)) d(id) ON d.id=a.y GROUP BY d.id+1 ORDER BY 1"
    ).fetchall() == [(2, 10, 10), (3, 20, None)]


def test_current_follows_unqualified_equijoin(joined_layer):
    assert joined_layer.sql(
        "SELECT id, AGGREGATE(m) AT (SET y=CURRENT y-1) FROM v "
        "JOIN (VALUES (1),(2),(2)) d(id) ON id=y GROUP BY id ORDER BY 1"
    ).fetchall() == [(1, None), (2, 10)]


@pytest.mark.parametrize("view", ["p", "v"])
def test_current_expression_is_absent_at_subtotal(joined_layer, view):
    assert joined_layer.sql(
        f"SELECT y+1 AS g, AGGREGATE(m) AT (WHERE y=CURRENT(y+1)-1) FROM {view} "
        "GROUP BY ROLLUP(g) ORDER BY 1 NULLS LAST"
    ).fetchall() == [(2, 10), (3, 20), (4, 30), (None, None)]


def test_mixed_formula_keeps_nested_correlation(joined_layer):
    assert joined_layer.sql(
        "SELECT y, AGGREGATE(combined) FROM mixed JOIN (VALUES (1),(1),(2)) d(id) ON d.id=mixed.y GROUP BY y ORDER BY 1"
    ).fetchall() == [(1, 20), (2, 40)]
