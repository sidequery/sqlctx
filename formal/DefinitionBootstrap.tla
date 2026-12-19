----------------------- MODULE DefinitionBootstrap -------------------------
EXTENDS Naturals, FiniteSets

\* Iceberg REST with STAGE_CREATE_TABLES false. A fresh CREATE exposes an
\* empty physical table before its guard and first definition commit. An
\* explicit rollback drops the table, but process loss leaves it behind.
\* This model ends at the first durable definition, where DefinitionStore
\* takes over. One initial attempt can fail. The retry eventually succeeds.
\*
\* An empty table looks identical to a live, uncommitted bootstrap and an
\* abandoned one. The operator must exclude all writers before repairing it.
\* This is an external guarantee, not something the row count establishes.
CONSTANT ExclusiveRepair
Operators == {"a", "b"}
VARIABLES catalog, writer, guards, repairs, published, failed
vars == <<catalog, writer, guards, repairs, published, failed>>

Init ==
    /\ catalog = FALSE
    /\ writer = "idle"
    /\ guards = {}
    /\ repairs = {}
    /\ published = FALSE
    /\ failed = FALSE

Start ==
    /\ writer = "idle" /\ ~published
    /\ ~catalog \/ Cardinality(guards) = 1
    /\ writer' = IF catalog THEN "retry" ELSE "create"
    /\ catalog' = TRUE
    /\ UNCHANGED <<guards, repairs, published, failed>>

Finish ==
    /\ writer \in {"create", "retry"}
    /\ guards' = IF writer = "create" THEN guards \cup {"writer"} ELSE {"writer"}
    /\ published' = TRUE
    /\ writer' = "idle"
    /\ UNCHANGED <<catalog, repairs, failed>>

Abort ==
    /\ writer = "create" /\ ~failed
    /\ writer' = "idle"
    /\ failed' = TRUE
    /\ catalog' \in BOOLEAN  \* rollback removes the table, crash retains it
    /\ UNCHANGED <<guards, repairs, published>>

Inspect(op) ==
    /\ catalog /\ guards = {} /\ op \notin repairs
    /\ ExclusiveRepair => (writer = "idle" /\ repairs = {})
    /\ repairs' = repairs \cup {op}
    /\ UNCHANGED <<catalog, writer, guards, published, failed>>

\* Concurrent appenders can both insert an empty-key guard. The weak
\* configuration assumes no uniqueness check or write conflict for inserts.
Install(op) ==
    /\ op \in repairs /\ catalog
    /\ guards' = guards \cup {op}
    /\ repairs' = repairs \ {op}
    /\ UNCHANGED <<catalog, writer, published, failed>>

Progress == Start \/ Finish \/ Abort \/ (\E op \in Operators : Inspect(op) \/ Install(op))
Next == Progress \/ (published /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Progress)

SingleGuard == Cardinality(guards) <= 1
ReadableCommit == published => (catalog /\ guards = {"writer"})
Recovery == <>published
============================================================================
