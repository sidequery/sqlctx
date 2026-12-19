------------------------ MODULE PartitionedRollups -------------------------
EXTENDS Integers, Sequences

\* PreAggregation.build_partitions: a serialized writer rebuilds a bounded
\* range of buckets, drops stale partitions, and replaces the UNION ALL view.
\* One arbitrary reader represents any number of independent snapshot reads.
\* Transactional = FALSE exposes each DDL statement as in the old protocol.
\* TRUE assumes transactional DDL and one snapshot per read, as in DuckDB.
\*
\* Model three disjoint, uniquely named buckets. A table value of 0 means
\* absent, 1 means previously materialized, and 2 means newly materialized.
\* Links are a set because the application deduplicates physical table names.
\* Timestamp bucketing, SQL content, and mapping names to buckets are tested
\* separately. The source is stable for one build and at most one retry.

CONSTANT Transactional
VARIABLES source, scope, phase, pending, retried, working, published, observed
vars == <<source, scope, phase, pending, retried, working, published, observed>>

Buckets == 1..3
Present(tables) == {b \in Buckets : tables[b] # 0}
Catalog(tables) == [tables |-> tables, links |-> Present(tables)]
Initial == Catalog(<<1, 1, 0>>)
Expected == Catalog([b \in Buckets |->
    IF b \notin scope THEN Initial.tables[b] ELSE IF b \in source THEN 2 ELSE 0])

\* Read only through the covering view. A missing table referenced by a
\* surviving view appears as a 0 in the result; no view means an empty domain.
Read(catalog) == [b \in catalog.links |-> catalog.tables[b]]

Init ==
    /\ source \in SUBSET Buckets
    /\ scope \in {Buckets, {2, 3}, {2}}  \* full, lookback, bounded range
    /\ phase = "drop"
    /\ pending = source \cap scope
    /\ retried = FALSE
    /\ working = Initial
    /\ published = Initial
    /\ observed = Read(Initial)

Statement(result) ==
    /\ working' = result
    /\ published' = IF Transactional THEN published ELSE result

First(s) == CHOOSE b \in s : \A other \in s : b <= other

DropForRebuild ==
    /\ phase = "drop"
    /\ IF pending = {}
       THEN /\ phase' = "prune"
            /\ pending' = (Present(working.tables) \cap scope) \ source
            /\ UNCHANGED <<working, published>>
       ELSE /\ phase' = "create"
            /\ UNCHANGED pending
            /\ Statement([working EXCEPT !.tables[First(pending)] = 0])

CreatePartition ==
    /\ phase = "create"
    /\ Statement([working EXCEPT !.tables[First(pending)] = 2])
    /\ pending' = pending \ {First(pending)}
    /\ phase' = "drop"

Prune ==
    /\ phase = "prune"
    /\ IF pending = {}
       THEN /\ Statement([working EXCEPT !.links = {}])
            /\ phase' = "view"
            /\ UNCHANGED pending
       ELSE /\ Statement([working EXCEPT !.tables[First(pending)] = 0])
            /\ pending' = pending \ {First(pending)}
            /\ UNCHANGED phase

CreateView ==
    /\ phase = "view"
    /\ Statement(Catalog(working.tables))
    /\ phase' = "commit"
    /\ UNCHANGED pending

Commit ==
    /\ phase = "commit"
    /\ published' = working
    /\ phase' = "done"
    /\ UNCHANGED <<pending, working>>

CrashAndRetry ==
    /\ ~retried /\ phase # "done"
    /\ retried' = TRUE
    /\ working' = published
    /\ phase' = "drop"
    /\ pending' = source \cap scope
    /\ UNCHANGED published

Writer ==
    /\ UNCHANGED <<source, scope, observed>>
    /\ \/ CrashAndRetry
       \/ /\ DropForRebuild \/ CreatePartition \/ Prune \/ CreateView \/ Commit
          /\ UNCHANGED retried

Reader ==
    /\ observed' = Read(published)
    /\ UNCHANGED <<source, scope, phase, pending, retried, working, published>>

Spec == Init /\ [][Writer \/ Reader]_vars /\ WF_vars(Writer)

ReaderSnapshot == observed \in {Read(Initial), Read(Expected)}
CompletePublication == phase = "done" => published = Expected
EventuallyPublished == <> (phase = "done")
============================================================================
