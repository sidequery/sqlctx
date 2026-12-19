# Checking sqlctx protocols with TLA+

Run all models from the repository root with Docker, curl and shasum.
The runner verifies the TLC 1.8.0 jar, uses a pinned Java 21 container and
keeps the state graph in memory. Set `TLA2TOOLS_JAR` to an existing copy for
offline use with the image already cached.

```sh
scripts/check_tla.sh
scripts/check_tla.sh DefinitionStore ResultCache
TLA_TRACE=1 scripts/check_tla.sh PreAggregationRefresh
```

Each module has a passing configuration and one or more negative controls.
A control passes the runner only when TLC reports the invariant named on
its first line. Syntax errors, unexpected violations and missing expected
failures fail the run. CI runs the checks when the protocols or models change.

| Model | Scope of the check | What the negative controls demonstrate |
| --- | --- | --- |
| [PreAggregationRefresh](PreAggregationRefresh.tla) | Two writers, three days, one crash or lost acknowledgement, a late update, and snapshot reads. Atomic publication, unique rows and convergence after retry. | A reader can observe a deleted window before insertion. Two appenders can duplicate a bucket if the guard is absent or accepts a stale snapshot after its previous owner commits. |
| [DefinitionStore](DefinitionStore.tla) | Two writers, two names, three initial stores. Compare every reopen with committed create, replace and drop operations, including bootstrap and rollback. | A backend accepting stale guard writes can acknowledge two creates and lose one, even when both writers read their own guard token. |
| [DefinitionBootstrap](DefinitionBootstrap.tla) | Two writers race to initialize an empty Iceberg table, including interruption, rollback and retry. Guard and view commit together against the expected table identity and branch snapshot. | Appending after a stale empty read without a branch check creates duplicate guards. |
| [PartitionedRollups](PartitionedRollups.tla) | Three buckets, full and partial ranges, one serialized writer, one reader and a retry. Reads see the previous or complete new covering view. | Publishing individual DDL statements can leave a live view pointing to a missing table. |
| [ServerAdmission](ServerAdmission.tla) | Three requests, two workers, one query slot, queue and execution deadlines, one fallback and a driver that may stall forever. | Cancellation can release a worker early. Late grants exceed the queue budget. Watchdog failures can leak slots. Returning a busy slot at timeout can admit excess work. |
| [ResultCache](ResultCache.tla) | Three callers, two generations, invalidation, oversized results and retries. One leader per key, matching outcomes and eventual waiter completion. | A leader that exits on cache insertion failure can strand its waiters. |
| [DirectoryPromotion](DirectoryPromotion.tla) | Two publishers, one reader, overwrite policy, atomic exchange or two renames, interruption and retry. | Cancellation can discard the only remaining copy of the original directory. An early overwrite check can miss a destination installed during export. |
| [DefinitionFileLock](DefinitionFileLock.tla) | Three processes append distinct definitions under an OS lock. Writers can pause, time out or die. | Lease expiry can lose a committed write. Competing reclaimers can unlink a successor's lock. Independent old and new locks can admit two writers. |
| [DefinitionAutoload](DefinitionAutoload.tla) | A delayed read, one concurrent context change and an explicit retry, including empty and invalid sidecars. | Unconditional publication can erase a newer definition or undo a clear. |
| [PreparedCatalog](PreparedCatalog.tla) | Two connections, two models, prepared reads and writes, model selection, snapshots and rollback. | Hypothetical plan reuse returns stale reads. Saving the latest preference instead of the initial one breaks rollback. |
| [RecommendationApply](RecommendationApply.tla) | Two publishers, two YAML files, a reader snapshot, an editor, interruption and retry. | An unchecked snapshot can discard edits or additions. A crash after the first rename exposes half the batch without the journal. |
| [QueryRouting](QueryRouting.tla) | Two requests, user scopes, raw and rollup plans, one generation change and missing tables. | Late cache key selection can mix generations. Broad fallback can hide a bad column. Disabling routing can bypass strict mode. |
| [DashboardQueries](DashboardQueries.tla) | Two panels, three selections including a return to the first window, disabled queries, late responses and errors. | Retaining old rows mixes comparisons. Key equality alone accepts an obsolete response after returning to an earlier selection. |
| [BrowserAdmission](BrowserAdmission.tla) | Three requests, one slot, cancellation, one session exchange and deferred waiter resumption. | A newcomer can steal a reserved slot. Old requests can run under new credentials or prompt a fresh login or expose details of an obsolete response body. |
| [ArrowStream](ArrowStream.tla) | Four chunks, two buffer slots, producer error or panic, backpressure and disconnect. | A closed channel can look like a complete body after a producer panic. |
| [DocumentLifecycle](DocumentLifecycle.tla) | Two open lifetimes for one URI, versioned updates, queued diagnostics and delayed workspace edits. | A stale change can replace current text. Diagnostics and edits can apply to obsolete versions. A stale quick fix can be issued against current text. |
| [ReleaseRecovery](ReleaseRecovery.tla) | A competing dispatch, three packages, Git references, a partial upload or lost acknowledgement and retry. | Separate pushes can leave an untagged bump. A retry from different sources can mix distributions. Counting wheels alone can miss a platform. |

## Applying the results

The models exhaust finite abstractions. Keep their action boundaries aligned
with the implementation when changing a protocol. Pair each new counterexample
with an executable regression where the backend permits it.

* [Python refresh](../tests/test_refresh_atomicity.py),
  [Rust CLI](../sqlctx-rs/tests/cli_smoke.rs),
  [native Python refresh](../sqlctx-rs/tests/test_duckdb_refresh.py) and
  [partition publication](../tests/test_partition_publication.py) rely on
  transactional DDL, snapshot reads and conflicting writes to a per-target
  catalog entry. On conflict, retry in a fresh transaction. Roll back a
  caller-owned transaction on any failure. The checks assume a derived
  watermark, immutable history for append, and replacement of the complete
  lookback window. External watermarks, standalone SQL generation,
  engine-managed views and arbitrary SQL predicates are outside this contract.
* [Shared definitions](../sqlctx-duckdb/test/test_measure_view_lifecycle_host.py)
  require atomic durable commits, guarded bootstrap, read-your-writes and
  stale-write rejection. The weak store configuration is a hypothetical backend.
  The [live DuckLake and Iceberg tests](../sqlctx-duckdb/test/README.md#lake-definition-store-transactions)
  exercise these assumptions with SQLite WAL and PostgreSQL metadata for
  DuckLake and a REST catalog for Iceberg. After non-staged creation leaves
  an empty Iceberg table, retry the view write in a fresh transaction.
  A conforming REST catalog checks table identity and the original branch
  snapshot at commit. A competing writer may win. Never insert a guard
  manually into a live table. A populated guardless store still fails closed.
* [Server progress](../tests/server/test_resource_limits.py) assumes finite
  arrivals and fair scheduling. Queue ticks abstract time. The execution
  deadline frees the client worker even for a stalled driver. Its query
  slot remains occupied until database cleanup finishes. See the
  [driver behavior](../docs/security.md#http-and-mcp-resource-limits).
* [Cache progress](../tests/core/test_result_cache.py) assumes terminating,
  non-recursive callbacks and fair scheduling. Invalidation clears stored
  entries. An existing flight may still populate its original key. Layer
  mutations change the generation in the key. TTL and LRU accounting are
  covered separately by tests. Recursive waits on the same thread fail immediately.
  Oversized responses reach current waiters without evicting stored results.
* [Directory promotion](../tests/test_directory_promotion.py) and
  [recommendation application](../tests/test_preagg_management.py) assume
  cooperating local writers, OS lock release on exit and successful recovery
  I/O. Native exchange on supported macOS and Linux filesystems avoids a
  directory gap. The portable fallback can briefly expose a missing path.
  After process death, publish again to recover the previous directory.
  Python and Rust capture YAML under shared locks. Writers publish a
  private `.sqlctx-apply.pending` journal before replacing files. Removing
  it commits the batch. After process death, SQLCtx readers see the prior
  snapshot or reject conflicting edits. Retry the original recommendations
  from the same project root to finish. Keep the journal local because it
  contains model source. External readers opening raw files can still see
  individual replacements. Power loss is outside both checks.
* [C ABI definitions](../sqlctx-rs/src/ffi.rs) require atomic rename and
  advisory file locks. Leave the hidden `.lck` file in place even when idle.
  New writers reserve the legacy `.lock` path while writing. At most one
  legacy writer can participate safely on the same sidecar during upgrade.
  A legacy lock file left by a crash requires exclusive recovery. Check
  that its owner has stopped before removing it. Retry a conflicting
  autoload from a fresh read. Context
  identity protects local changes and does not track other processes.
* [Prepared catalog tests](../sqlctx-duckdb/test/test_prepared_catalog_host.py)
  exercise native rebinding and transaction snapshots. Both negative controls
  describe hypothetical regressions.
* [Routing](../tests/optimizations/test_pre_aggregations.py) and
  [HTTP caching](../tests/server/test_api_server.py) assume a fixed user
  scope per call. A generation separates layer changes. External data
  changes within a generation still require appropriate invalidation.
  Missing-rollup detection relies on the adapter naming the missing table.
* [Dashboard queries](../webapp/src/state/useQueryResult.test.tsx) assume
  finite navigation and fair replies, including requests that outlast the
  debounce. [Browser admission](../webapp/src/data/browserAdmission.test.ts)
  assumes fair microtasks and eventual fetch or abort completion. The model
  treats exchange as a session boundary and excludes calls rejected during it.
* [Arrow streaming](../sqlctx-rs/src/bin/sqlctx-server.rs) assumes the
  consumer drains or disconnects and driver calls eventually return or
  unwind. [LSP clients](../sqlctx-rs/tests/lsp_protocol_smoke.py) must
  discard replies from closed documents and honor version checks. Clients
  without version support must serialize edits.
* [Release tests](../tests/test_release_recovery.py) use a local bare Git
  remote and simulated registries. After a partial upload, rerun the failed
  jobs with the original artifacts. The workflow checks tag identity before
  publishing, checks every wheel target, uploads both extras before the base and tolerates a completed
  release. Expired artifacts, digest conflicts and permanent outages require
  manual reconciliation.
