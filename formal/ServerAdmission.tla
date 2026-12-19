--------------------------- MODULE ServerAdmission ---------------------------
EXTENDS Naturals, FiniteSets

\* sqlctx/server/common.py: three requests compete for two AnyIO tokens
\* (run_query_in_worker) and one query slot (execute_bounded). Request 1
\* can also miss a rollup and retry raw SQL once inside the same dispatch.
\* Interruptible cursors are independent. An execution deadline releases
\* the client worker, while the database thread retains the query slot
\* until cleanup completes. A stalled driver may keep its slot forever.
\*
\* Wait ticks abstract elapsed queue time, not wall time. They can occur
\* independently in either queue, including while another request runs.
\* No new requests arrive. Each step consumes budget or advances a finite
\* lifecycle, so weak fairness of progress suffices. Cancellation before
\* dispatch exits immediately. After dispatch a cancelled parent waits for
\* its worker to finish or report a deadline before returning the token.
CONSTANTS EarlyRelease, JoinUnstarted, AcceptLateGrant, LeakOnJoinError, ReleaseBusySlot
Requests == 1..3
Budget == 2
VARIABLES pc, workers, slot, timer, remaining, cancelled, fallback
vars == <<pc, workers, slot, timer, remaining, cancelled, fallback>>

Init ==
    /\ pc = [r \in Requests |-> "pool"]
    /\ workers = {}
    /\ slot = 0
    /\ timer = 0
    /\ remaining = [r \in Requests |-> Budget]
    /\ cancelled = {}
    /\ fallback = FALSE

Move(r, stage) == pc' = [pc EXCEPT ![r] = stage]

QueueTick(r) ==
    /\ pc[r] \in {"pool", "queue"}
    /\ remaining[r] > 0
    /\ remaining' = [remaining EXCEPT ![r] = @ - 1]
    /\ UNCHANGED <<pc, workers, slot, timer, cancelled, fallback>>

QueueExpired(r) ==
    /\ pc[r] \in {"pool", "queue"}
    /\ remaining[r] = 0
    /\ Move(r, IF pc[r] = "pool" THEN "done" ELSE "return")
    /\ UNCHANGED <<workers, slot, timer, remaining, cancelled, fallback>>

Dispatch(r) ==
    /\ pc[r] = "pool"
    /\ remaining[r] > 0
    /\ Cardinality(workers) < 2
    /\ workers' = workers \cup {r}
    /\ Move(r, "queue")
    \* The first slot wait inherits the worker deadline.
    /\ UNCHANGED <<slot, timer, remaining, cancelled, fallback>>

Cancel(r) ==
    /\ pc[r] # "done"
    /\ r \notin cancelled
    /\ cancelled' = cancelled \cup {r}
    /\ Move(r, IF pc[r] = "pool" THEN "done" ELSE pc[r])
    /\ workers' = IF EarlyRelease THEN workers \ {r} ELSE workers
    /\ UNCHANGED <<slot, timer, remaining, fallback>>

Acquire(r) ==
    /\ pc[r] = "queue"
    \* A timed semaphore can report a grant after the waiting thread's
    \* budget runs out. Returning it immediately is a stuttering step.
    /\ (remaining[r] > 0 \/ AcceptLateGrant)
    /\ slot = 0
    /\ slot' = r
    /\ Move(r, "setup")
    /\ UNCHANGED <<workers, timer, remaining, cancelled, fallback>>

StartTimer(r) ==
    /\ pc[r] = "setup"
    /\ timer' = r
    /\ Move(r, "idle")
    /\ UNCHANGED <<workers, slot, remaining, cancelled, fallback>>

StartFailed(r) ==
    \* Joining a thread that never started throws before close/release.
    /\ pc[r] = "setup"
    /\ Move(r, IF JoinUnstarted THEN "return" ELSE "close")
    /\ UNCHANGED <<workers, slot, timer, remaining, cancelled, fallback>>

Execute(r) ==
    /\ pc[r] \in {"idle", "missed"}
    /\ Move(r, IF pc[r] = "idle" THEN "running" ELSE "expired")
    /\ UNCHANGED <<workers, slot, timer, remaining, cancelled, fallback>>

Interrupt(r) ==
    \* An idle cursor ignores the first interrupt. The watchdog stays
    \* live and retries once execution starts. Collapse repeated idle
    \* interrupts and the drain of an interrupted query into these steps.
    /\ pc[r] \in {"idle", "running", "expired"}
    /\ Move(r, IF pc[r] = "idle" THEN "missed" ELSE "join")
    /\ UNCHANGED <<workers, slot, timer, remaining, cancelled, fallback>>

Finish(r) ==
    /\ pc[r] = "running"
    /\ \/ Move(r, "join")
       \/ /\ r = 1 /\ ~fallback
          /\ Move(r, "joinMissing")
    /\ UNCHANGED <<workers, slot, timer, remaining, cancelled, fallback>>

Join(r) ==
    /\ pc[r] \in {"join", "joinMissing"}
    /\ timer' = 0
    /\ Move(r, IF pc[r] = "join" THEN "close" ELSE "closeMissing")
    /\ UNCHANGED <<workers, slot, remaining, cancelled, fallback>>

JoinFailed(r) ==
    \* The timer has stopped, but join raises before the cursor is closed.
    /\ pc[r] \in {"join", "joinMissing"}
    /\ timer' = 0
    /\ Move(r, IF LeakOnJoinError THEN "return" ELSE "close")
    /\ UNCHANGED <<workers, slot, remaining, cancelled, fallback>>

Detached == {"timedOut", "timedOutWatchdog", "stalled"}

Deadline(r) ==
    /\ slot = r /\ r \in workers
    /\ workers' = workers \ {r}
    /\ slot' = IF ReleaseBusySlot THEN 0 ELSE slot
    \* A noninterruptible driver can stall indefinitely. A watchdog still
    \* active at the deadline must retire before closing its cursor.
    /\ IF timer = r THEN Move(r, "timedOutWatchdog")
       ELSE Move(r, "timedOut") \/ Move(r, "stalled")
    /\ UNCHANGED <<timer, remaining, cancelled, fallback>>

DetachedCleanup(r) ==
    /\ pc[r] \in {"timedOut", "timedOutWatchdog"}
    /\ timer' = 0
    /\ IF pc[r] = "timedOutWatchdog"
       THEN /\ Move(r, "timedOut") /\ UNCHANGED slot
       ELSE /\ Move(r, "done") /\ slot' = 0
    /\ UNCHANGED <<workers, remaining, cancelled, fallback>>

CloseAndRelease(r) ==
    /\ pc[r] \in {"close", "closeMissing"}
    /\ slot' = 0
    /\ IF pc[r] = "closeMissing"
       THEN /\ Move(r, "queue")
            /\ fallback' = TRUE
            /\ remaining' = [remaining EXCEPT ![r] = Budget]
       ELSE /\ Move(r, "return")
            /\ UNCHANGED <<remaining, fallback>>
    /\ UNCHANGED <<workers, timer, cancelled>>

ReturnToken(r) ==
    /\ pc[r] = "return"
    /\ workers' = workers \ {r}
    /\ Move(r, "done")
    /\ UNCHANGED <<slot, timer, remaining, cancelled, fallback>>

Progress ==
    \E r \in Requests :
        \/ QueueTick(r) \/ QueueExpired(r) \/ Dispatch(r) \/ Cancel(r)
        \/ Acquire(r) \/ StartTimer(r) \/ StartFailed(r)
        \/ Execute(r) \/ Interrupt(r) \/ Finish(r) \/ Join(r) \/ JoinFailed(r)
        \/ Deadline(r) \/ DetachedCleanup(r) \/ CloseAndRelease(r) \/ ReturnToken(r)

Done == \A r \in Requests : pc[r] \in {"done", "stalled"}
Next == Progress \/ (Done /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Progress)

WorkerOwnership ==
    /\ Cardinality(workers) <= 2
    /\ workers = {r \in Requests : pc[r] \notin ({"pool", "done"} \cup Detached)}

SlotOwnership ==
    /\ slot \in Requests \cup {0}
    /\ \A r \in Requests :
        (slot = r) <=> (pc[r] \notin {"pool", "queue", "return", "done"})

WatchdogOwnership ==
    /\ timer \in {0, slot}
    /\ \A r \in Requests :
        (timer = r) <=> (pc[r] \in {"idle", "missed", "running", "expired", "join", "joinMissing", "timedOutWatchdog"})

NoLateAdmission == \A r \in Requests : slot = r => remaining[r] > 0
Drained == <>(Done /\ workers = {} /\ timer = 0 /\ (slot = 0 \/ (\E r \in Requests : slot = r /\ pc[r] = "stalled")))
=============================================================================
