---------------------------- MODULE ResultCache ----------------------------
EXTENDS Naturals

\* sqlctx/core/result_cache.py, ResultCache.get_or_compute. One SQL query
\* with fixed connection, dialect and user attributes. Changing the layer
\* generation changes its key. Calls are numbered in lock acquisition order.
\* A new call may retry after failure, even before an old waiter wakes.
\* An owner ID represents an _InFlight object, not just its cache key.
\*
\* Invalidate clears stored entries only. In-flight computations may still
\* populate their original key. Oversized successes are shared only with
\* waiters. TTL/LRU evictions, sizes and stats are out of scope.
\* Assumes terminating non-recursive compute/clock calls (possibly
\* raising), reliable lock and Event operations, and fair thread scheduling.
CONSTANTS CallCount, HandleInsertFailure
Calls == 1..CallCount
Keys == 0..1
Empty == [k \in Keys |-> 0]

VARIABLES generation, store, flight, call
vars == <<generation, store, flight, call>>

Init ==
    /\ generation = 0
    /\ store = Empty
    /\ flight = Empty
    /\ call = [i \in Calls |-> [phase |-> "idle", key |-> 0, owner |-> 0, reply |-> "none"]]

\* Lookup, election and joining are one critical section. A hit returns
\* immediately, including while the previous leader is about to signal.
Admit(i) ==
    /\ call[i].phase = "idle"
    /\ \A j \in 1..(i-1) : call[j].phase # "idle"
    /\ LET cached == store[generation]
           leader == flight[generation]
           phase == IF cached # 0 THEN "done" ELSE IF leader # 0 THEN "wait" ELSE "compute"
           owner == IF cached # 0 THEN cached ELSE IF leader # 0 THEN leader ELSE i
       IN /\ call' = [call EXCEPT ![i] =
                 [phase |-> phase, key |-> generation, owner |-> owner,
                  reply |-> IF cached # 0 THEN call[cached].reply ELSE "none"]]
          /\ flight' = IF phase = "compute" THEN [flight EXCEPT ![generation] = i] ELSE flight
    /\ UNCHANGED <<generation, store>>

\* The computation runs outside the lock. Publication removes the flight
\* under lock before the separate Event.set(). On failure a concurrent
\* join before error cleanup is equivalent to one just before Publish.
Publish(i, outcome) ==
    /\ call[i].phase = "compute"
    /\ LET k == call[i].key
           abandoned == outcome = "insertError" /\ ~HandleInsertFailure
       IN /\ store' = IF outcome = "result" THEN [store EXCEPT ![k] = i] ELSE store
          /\ flight' = IF abandoned THEN flight ELSE [flight EXCEPT ![k] = 0]
          /\ call' = [call EXCEPT ![i].phase = IF abandoned THEN "exited" ELSE "signal",
                                  ![i].reply = <<i, outcome>>]
    /\ UNCHANGED generation

Signal(i) ==
    /\ call[i].phase = "signal"
    /\ call' = [call EXCEPT ![i].phase = "done"]
    /\ UNCHANGED <<generation, store, flight>>

Wake(i) ==
    /\ call[i].phase = "wait"
    /\ LET original == call[call[i].owner]
       IN /\ original.phase = "done"
          /\ call' = [call EXCEPT ![i].phase = "done", ![i].reply = original.reply]
    /\ UNCHANGED <<generation, store, flight>>

Invalidate ==
    /\ store # Empty
    /\ store' = Empty
    /\ UNCHANGED <<generation, flight, call>>

MutateLayer ==
    /\ generation = 0
    /\ generation' = 1
    /\ UNCHANGED <<store, flight, call>>

Progress(i) ==
    \/ \E outcome \in {"result", "oversized", "computeError", "insertError"} : Publish(i, outcome)
    \/ Signal(i)
    \/ Wake(i)

Finished == \A i \in Calls : call[i].phase \in {"done", "exited"}
Next ==
    \/ \E i \in Calls : Admit(i) \/ Progress(i)
    \/ Invalidate
    \/ MutateLayer
    \/ Finished /\ UNCHANGED vars

Spec == Init /\ [][Next]_vars /\ (\A i \in Calls : WF_vars(Progress(i)))

\* Two leaders computing for the same key cannot both occupy its one slot.
SingleFlight ==
    \A i \in Calls : call[i].phase = "compute" => flight[call[i].key] = i

StoredSuccess ==
    \A k \in Keys : LET i == store[k] IN
        i # 0 => (call[i].key = k /\ call[i].reply = <<i, "result">> /\ flight[k] = 0)

SameOutcome ==
    \A i \in Calls : LET c == call[i] IN
        c.phase = "done" =>
            /\ c.key = call[c.owner].key
            /\ c.reply = call[c.owner].reply
            /\ c.reply[1] = c.owner

NoStrandedWaiter ==
    \A i \in Calls : call[i].phase = "wait" => call[call[i].owner].phase # "exited"

Completion ==
    \A i \in Calls : (call[i].phase # "idle") ~> (call[i].phase = "done")
=============================================================================
