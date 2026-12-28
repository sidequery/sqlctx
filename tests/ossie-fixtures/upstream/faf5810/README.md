# Released Ossie 0.1.1 real-file fixture

`examples/tpcds_semantic_model.yaml` is an unchanged copy from Apache Ossie
commit [`faf581054dcf7964d5fe0ceae7d6f415c8ce32a5`](https://github.com/apache/ossie/blob/faf581054dcf7964d5fe0ceae7d6f415c8ce32a5/examples/tpcds_semantic_model.yaml).
The file declares `version: "0.1.1"`. SHA-256:
`1c8c8e1a41d6b1b4d957ae5934b883b46ca07ad3901927ec6ce0ecff55d2cb6b`.

`LICENSE`, `LICENSE-Docs`, and `NOTICE` are unchanged files from the same commit.
Retrieved November 24, 2026. The older `tests/fixtures/osi/tpcds_osi_official.yaml`
has different bytes and a different declared version; it is not this fixture.

`sqlctx-duckdb/test/test_catalog_host.py` creates matching `tpcds.public` physical
sources and verifies that `sqlctx_load_file` rejects this exact file. Its primary
and unique keys reference `ss_ticket_number`, which the `store_sales` dataset
omits from `fields`. The test adds just that field to a temporary copy and checks
total sales, total profit, joined brand sales, filtered sales, customer lifetime
value, and store productivity. It repeats the queries after reopening the persisted
database read-only. CI needs no network access for this fixture.
