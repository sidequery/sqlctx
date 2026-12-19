---------------------- MODULE PreAggregationRefresh ----------------------
EXTENDS Naturals

\* sqlctx/core/pre_aggregation.py: refresh, _refresh_merge and
\* _refresh_incremental. Bucket values are aggregate versions; 0 = absent,
\* 3 = multiple rows for the same key. Source has one new day. A late row
\* can change day 2 within a one-day lookback. Plain append assumes immutable
\* historical buckets. The source SQL respects the CLI's >= vs > boundary.
\*
\* Atomic models transactional visibility, including rollback on crash.
\* Writers can start from the same transaction snapshot. The catalog guard
\* excludes simultaneous owners. Repeated conflicts while an owner is active
\* are folded into waiting for its commit or rollback. RejectStale checks
\* whether a writer starting earlier can claim the guard after that commit.
\* No guard + atomic is checked for append only: DuckDB allows concurrent
\* INSERTs. The legacy window model gives even the old code private staging
\* to isolate the gap between DELETE and INSERT from staging-name races.
CONSTANTS Atomic, Guarded, RejectStale, Modes
Writers == 1..2
Days == 1..3
Initial == <<1, 1, 0>>
Fresh == <<1, 1, 1>>
Late == <<1, 2, 1>>
Watermark(t) == IF t[3] # 0 THEN 3 ELSE IF t[2] # 0 THEN 2 ELSE IF t[1] # 0 THEN 1 ELSE 0

VARIABLES mode, source, target, read, phase, due, snapshot, boundary, crashed, revision
vars == <<mode, source, target, read, phase, due, snapshot, boundary, crashed, revision>>

Init ==
    /\ mode \in Modes
    /\ source = Fresh
    /\ target = Initial
    /\ read = Initial
    /\ phase = [w \in Writers |-> "idle"]
    /\ due = [w \in Writers |-> TRUE]
    /\ revision = 0
    /\ snapshot = [w \in Writers |-> [image |-> Initial, base |-> 0]]
    /\ boundary = [w \in Writers |-> 0]
    /\ crashed = FALSE

Start(w) ==
    /\ phase[w] = "idle" /\ due[w]
    /\ snapshot' = [snapshot EXCEPT ![w] = [image |-> source, base |-> revision]]
    \* The watermark read after acquisition sees this transaction's snapshot.
    /\ boundary' = [boundary EXCEPT ![w] =
           IF mode = "window" THEN Watermark(target) - 1 ELSE Watermark(target) + 1]
    /\ phase' = [phase EXCEPT ![w] = "claim"]
    /\ due' = [due EXCEPT ![w] = FALSE]
    /\ UNCHANGED <<mode, source, target, read, crashed, revision>>

Claim(w) ==
    /\ phase[w] = "claim"
    /\ Guarded => (\A i \in Writers : phase[i] \in {"idle", "claim"})
    /\ IF RejectStale /\ snapshot[w].base # revision
       THEN /\ phase' = [phase EXCEPT ![w] = "idle"]
            /\ due' = [due EXCEPT ![w] = TRUE]
       ELSE /\ phase' = [phase EXCEPT ![w] = IF mode = "window" THEN "delete" ELSE "insert"]
            /\ UNCHANGED due
    /\ UNCHANGED <<mode, source, target, read, crashed, revision, snapshot, boundary>>

RemoveWindow(t, w) == [d \in Days |-> IF d >= boundary[w] THEN 0 ELSE t[d]]
InsertRows(t, w) ==
    [d \in Days |-> IF d < boundary[w] THEN t[d]
                    ELSE IF t[d] = 0 THEN snapshot[w].image[d] ELSE 3]

Delete(w) ==
    /\ phase[w] = "delete"
    /\ target' = IF Atomic THEN target ELSE RemoveWindow(target, w)
    /\ phase' = [phase EXCEPT ![w] = "insert"]
    /\ UNCHANGED <<mode, source, read, due, snapshot, boundary, crashed, revision>>

Insert(w) ==
    /\ phase[w] = "insert"
    /\ target' = IF Atomic THEN target ELSE InsertRows(target, w)
    /\ phase' = [phase EXCEPT ![w] = "commit"]
    /\ UNCHANGED <<mode, source, read, due, snapshot, boundary, crashed, revision>>

\* Private changes are a deterministic function of the boundary and
\* snapshot, so defer their evaluation until publication.
Commit(w) ==
    /\ phase[w] = "commit"
    /\ revision' = revision + 1
    /\ target' = IF ~Atomic THEN target
                 ELSE InsertRows(IF mode = "window" THEN RemoveWindow(target, w) ELSE target, w)
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ UNCHANGED <<mode, source, read, due, snapshot, boundary, crashed>>

\* One crash or lost acknowledgement, followed by an orchestrator retry.
\* Before commit, only autocommitted changes survive. An acknowledgement
\* lost after commit is represented by retrying the finished job.
Crash(w) ==
    /\ ~crashed /\ (phase[w] # "idle" \/ ~due[w])
    /\ crashed' = TRUE
    /\ due' = [due EXCEPT ![w] = TRUE]
    /\ phase' = [phase EXCEPT ![w] = "idle"]
    /\ UNCHANGED <<mode, source, target, read, snapshot, boundary, revision>>

LateArrival ==
    /\ mode = "window" /\ source = Fresh
    /\ source' = Late
    /\ due' = [w \in Writers |-> TRUE]
    /\ UNCHANGED <<mode, target, read, phase, snapshot, boundary, crashed, revision>>

Read ==
    /\ read' = target
    /\ UNCHANGED <<mode, source, target, phase, due, snapshot, boundary, crashed, revision>>

Work == \E w \in Writers : Start(w) \/ Claim(w) \/ Delete(w) \/ Insert(w) \/ Commit(w)
Next == Work \/ Read \/ LateArrival \/ (\E w \in Writers : Crash(w))
Spec == Init /\ [][Next]_vars /\ WF_vars(Work)

CoherentRead == read \in {Initial, Fresh, Late}
NoDuplicates == \A d \in Days : target[d] # 3
CompletePublication == target \in {Initial, Fresh, Late}
\* A retry of an unchanged snapshot must preserve the exact table. A crash
\* or intermediate statement must leave the last committed version visible.
PublicationStep ==
    /\ (target' # target => (\E w \in Writers : Commit(w)))
    /\ \A w \in Writers : Commit(w) => target' = snapshot[w].image
AtomicPublication == [][PublicationStep]_vars
Converges == <>[](target = source /\ (\A w \in Writers : phase[w] = "idle" /\ ~due[w]))
=========================================================================
