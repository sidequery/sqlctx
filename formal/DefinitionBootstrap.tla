----------------------- MODULE DefinitionBootstrap -------------------------
EXTENDS Naturals, FiniteSets

\* Iceberg REST, STAGE_CREATE_TABLES false. A CREATE exposes an empty
\* physical table before its first snapshot. Both the creator and a
\* recovery writer publish the guard and view in a single transaction.
\* The catalog validates the table identity and the expected branch head
\* (including a missing main branch). A winner hands off to DefinitionStore.
\* A single interruption permits a fresh retry by either writer.
CONSTANT CheckBranch
Writers == {"a", "b"}
VARIABLES table, creator, staged, guards, views, interrupted
vars == <<table, creator, staged, guards, views, interrupted>>
None == "none"

Init ==
    /\ table = 0 /\ creator = None
    /\ staged = [w \in Writers |-> 0]
    /\ guards = {} /\ views = {} /\ interrupted = FALSE

\* A new physical table has a fresh identity even after a rollback.
Begin(w) ==
    /\ staged[w] = 0 /\ guards = {}
    /\ table' = IF table = 0 THEN (IF interrupted THEN 2 ELSE 1) ELSE table
    /\ creator' = IF table = 0 THEN w ELSE creator
    /\ staged' = [staged EXCEPT ![w] = table']
    /\ UNCHANGED <<guards, views, interrupted>>

\* The weak control allows a stale empty read followed by an unfenced
\* append. The real REST commit rejects a changed snapshot with HTTP 409.
Commit(w) ==
    /\ staged[w] # 0
    /\ staged' = [staged EXCEPT ![w] = 0]
    /\ IF staged[w] = table /\ (~CheckBranch \/ guards = {})
       THEN /\ guards' = guards \cup {w}
            /\ views' = views \cup {w}
       ELSE UNCHANGED <<guards, views>>
    /\ creator' = IF creator = w THEN None ELSE creator
    /\ UNCHANGED <<table, interrupted>>

Abort(w) ==
    /\ staged[w] # 0 /\ ~interrupted
    /\ interrupted' = TRUE
    /\ staged' = [staged EXCEPT ![w] = 0]
    /\ creator' = IF creator = w THEN None ELSE creator
    \* Creator rollback can remove an empty table. Process loss leaves
    \* it behind. Neither can undo a competing committed snapshot.
    /\ table' \in (IF creator = w /\ guards = {} THEN {0, table} ELSE {table})
    /\ UNCHANGED <<guards, views>>

Done == views # {} /\ (\A w \in Writers : staged[w] = 0)
Progress == \E w \in Writers : Begin(w) \/ Commit(w) \/ Abort(w)
Next == Progress \/ (Done /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Progress)

SingleGuard == Cardinality(guards) <= 1
ReadableCommit == guards = views /\ (views # {} => table # 0)
Recovery == <>Done
============================================================================
