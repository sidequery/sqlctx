"""Cross-process definition-store transactions against a real DuckLake catalog."""

import os
import subprocess
import time
from uuid import uuid4

import pytest
from definition_store import check_conflicting_creates, check_rollback
from test_catalog_host import execute, literal

# Multi-platform PostgreSQL 17 Alpine manifest. The published port is
# loopback-only, and the database lives entirely in tmpfs.
POSTGRES_IMAGE = "postgres@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73"


@pytest.fixture(scope="module")
def postgres_catalog():
    password = uuid4().hex
    container = subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "-d",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "-e",
            "POSTGRES_PASSWORD",
            "-p",
            "127.0.0.1::5432",
            POSTGRES_IMAGE,
        ],
        env={**os.environ, "POSTGRES_PASSWORD": password},
        text=True,
    ).strip()
    try:
        port = subprocess.check_output(["docker", "port", container, "5432/tcp"], text=True).strip().split(":")[-1]
        for _ in range(30):
            # The temporary init server accepts Unix socket connections only.
            ready = subprocess.run(
                ["docker", "exec", container, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres"],
                timeout=5,
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            pytest.fail("DuckLake test metadata database did not become ready")
        yield container, f"host=127.0.0.1 port={port} user=postgres password={password}"
    finally:
        subprocess.run(["docker", "stop", "-t", "2", container], check=True, timeout=15)


@pytest.fixture(params=["sqlite", "postgres"] if os.environ.get("SQLCTX_DUCKLAKE_POSTGRES_TEST") == "1" else ["sqlite"])
def metadata(tmp_path, request):
    if request.param == "postgres":
        container, connection = request.getfixturevalue("postgres_catalog")
        database = "sqlctx_" + uuid4().hex
        subprocess.run(["docker", "exec", container, "createdb", "-U", "postgres", database], check=True, timeout=10)
        return "postgres", f"ducklake:postgres:dbname={database} {connection}", ""
    # WAL allows one process to commit while the other holds an older snapshot.
    # A rollback-journal SQLite lock would obscure DuckLake write conflicts.
    return "sqlite", f"ducklake:sqlite:{tmp_path}/metadata.sqlite", ", meta_journal_mode 'WAL'"


@pytest.fixture(params=[0, 1000], ids=["parquet", "inline"])
def ducklake_store(tmp_path, metadata, request):
    extension = os.environ.get("YARDSTICK_DUCKLAKE_EXTENSION")
    driver, catalog, options = metadata
    setup = f"""
        load {driver};
        load {literal(extension) if extension else "ducklake"};
        attach {literal(catalog)} as lake (
            data_path {literal(str(tmp_path / "data") + "/")},
            data_inlining_row_limit {request.param}{options}
        );
        set yardstick_definition_table = 'lake.main.definitions';
    """
    (storage,) = execute(
        """
        create table lake.main.orders (amount integer);
        insert into lake.main.orders values (10), (30), (80);
        create view sales_v as select avg(amount) as measure aov from lake.main.orders;
        select count(*) as files from ducklake_list_files('lake', 'definitions');
        """,
        setup=setup,
    )
    assert (storage[0]["files"] == 0) == (request.param > 0), storage
    return setup


def test_ducklake_guard_and_definition_rollback(ducklake_store):
    check_rollback(ducklake_store, "lake.main.definitions", "lake.main.orders")


@pytest.mark.parametrize("schedule", ["bootstrap", "staged", "stale"])
def test_ducklake_conflicting_creates(ducklake_store, schedule):
    definitions = "lake.main.definitions"
    if schedule == "bootstrap":
        # On first write the catalog must detect conflicting table creation.
        definitions = "lake.main.fresh"
        ducklake_store += f"set yardstick_definition_table = '{definitions}';"
    check_conflicting_creates(ducklake_store, definitions, "lake.main.orders", schedule)
