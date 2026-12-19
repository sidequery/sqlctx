-------------------------- MODULE DefinitionStore --------------------------
EXTENDS TLC

(*
Two transactions issue one stored-view DDL each. A name stands for a
canonical (catalog, schema, view) triple. A writer's ID stands for both its
fresh UUID and its distinct SQL body. No direct edits, UUID collisions,
invalid input tables, native-view shadowing or name-resolution changes.

sqlctx-duckdb/src/sqlctx_catalog.cpp:
  Bind reads ReadSqlctxDefinitionStore and takes PlanSqlctxStoredDDL's
  successful branches (also sqlctx_measure_catalog.cpp for measure views).
  Bootstrap through Mutate follow ExecuteDefinitionWrite. Abort includes
  a client rollback, statement failure or process loss before commit.

Assume private transactional writes, read-your-writes, atomic durable
publication and exclusive CREATE TABLE. Model competing snapshot commits
as full-image replacement. FenceStaleWrites requires the backend to reject
any writer whose guard row changed since its snapshot, at commit or earlier.
Turning this off models a hypothetical last-writer-wins store. Actual
DuckDB, DuckLake and Iceberg versions require separate integration tests.
*)
CONSTANT FenceStaleWrites
ASSUME FenceStaleWrites \in BOOLEAN

Writers == {"A", "B"}
Names == {"sales", "costs"}
Empty == [name \in Names |-> "missing"]
Rows(defs) == {[name |-> n, body |-> defs[n]] : n \in {k \in Names : defs[k] # "missing"}}

VARIABLES db, tx, expected
vars == <<db, tx, expected>>

Init ==
    /\ db \in {[token |-> "absent", rows |-> {}],
               [token |-> "seed", rows |-> {}],
               [token |-> "seed", rows |-> {[name |-> "sales", body |-> "original"]}]}
    /\ expected = IF db.rows = {} THEN Empty ELSE [Empty EXCEPT !["sales"] = "original"]
    /\ tx = [w \in Writers |-> [phase |-> "idle"]]

Bind(w) ==
    /\ tx[w].phase = "idle"
    /\ \E n \in Names :
         LET exists == \E row \in db.rows : row.name = n
         IN \E op \in (IF exists THEN {"replace", "drop"} ELSE {"create"}) :
              tx' = [tx EXCEPT ![w] =
                  [phase |-> IF db.token = "absent" THEN "bootstrap" ELSE "claim",
                   base |-> db.token, image |-> db, name |-> n, operation |-> op]]
    /\ UNCHANGED <<db, expected>>

Bootstrap(w) ==
    /\ tx[w].phase = "bootstrap"
    /\ tx' = [tx EXCEPT ![w].image.token = "new", ![w].phase = "claim"]
    /\ UNCHANGED <<db, expected>>

Claim(w) ==
    /\ tx[w].phase = "claim"
    /\ LET bound == tx[w].image.token
           \* An UPDATE may see the snapshot or recheck the latest row.
           tokens == IF tx[w].base = "absent" THEN {bound} ELSE {bound, db.token}
       IN \E seen \in tokens :
            tx' = [tx EXCEPT ![w].image.token = IF seen = bound THEN w ELSE seen,
                             ![w].phase = "verify"]
    /\ UNCHANGED <<db, expected>>

Verify(w) ==
    /\ tx[w].phase = "verify"
    /\ tx' = [tx EXCEPT ![w].phase = IF tx[w].image.token = w THEN "mutate" ELSE "done"]
    /\ UNCHANGED <<db, expected>>

Mutate(w) ==
    /\ tx[w].phase = "mutate"
    /\ LET t == tx[w]
           rest == {row \in t.image.rows : row.name # t.name}
           added == IF t.operation = "drop" THEN {} ELSE {[name |-> t.name, body |-> w]}
       IN tx' = [tx EXCEPT ![w].image.rows = rest \cup added, ![w].phase = "commit"]
    /\ UNCHANGED <<db, expected>>

\* Independent reference: apply acknowledged operations in commit order
\* to a name-to-body map. Two successful CREATEs or DROPs on the same
\* name without an intervening change cannot be replayed.
Replay(w) ==
    LET t == tx[w]
        present == expected[t.name] # "missing"
        invalid == (t.operation = "create" /\ present) \/ (t.operation = "drop" /\ ~present)
        body == IF invalid THEN "invalid"
                ELSE IF t.operation = "drop" THEN "missing" ELSE w
    IN [expected EXCEPT ![t.name] = body]

Commit(w) ==
    /\ tx[w].phase = "commit"
    /\ IF tx[w].base = db.token \/ (~FenceStaleWrites /\ tx[w].base # "absent")
       THEN /\ db' = tx[w].image
            /\ expected' = Replay(w)
       ELSE UNCHANGED <<db, expected>>
    /\ tx' = [tx EXCEPT ![w].phase = "done"]

Abort(w) ==
    /\ tx[w].phase \notin {"idle", "done"}
    /\ tx' = [tx EXCEPT ![w].phase = "done"]
    /\ UNCHANGED <<db, expected>>

Finished == \A w \in Writers : tx[w].phase = "done"
Next ==
    \/ \E w \in Writers :
         Bind(w) \/ Bootstrap(w) \/ Claim(w) \/ Verify(w) \/ Mutate(w) \/ Commit(w) \/ Abort(w)
    \/ Finished /\ UNCHANGED vars

\* A fresh reader can reopen the shared table after ANY action. Checking
\* this projection in every state covers all choices of read time.
ReopenMatchesCommits ==
    /\ db.rows = Rows(expected)
    /\ db.token \in {"absent", "seed"} \cup Writers
    /\ db.token = "absent" => db.rows = {}

\* A guard UPDATE that matched zero rows must stop before changing a view.
GuardOwnedBeforeMutation ==
    \A w \in Writers : tx[w].phase \in {"mutate", "commit"} => tx[w].image.token = w

=============================================================================
