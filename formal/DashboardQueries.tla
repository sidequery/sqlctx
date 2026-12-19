------------------------- MODULE DashboardQueries -------------------------
EXTENDS Naturals

\* Each slot represents a useQueryResult instance. A pair can be the total
\* and comparison, current and prior series, or leaderboard and denominator.
\* The safety check is pairwise, so the other independent requests need not
\* be scheduled. Changes A -> B -> A keep the same columns and revisit the
\* first date window. Either slot may stay unchanged or be disabled (0).
\* Assume the debounce fires for each request (dropping an earlier one only
\* removes a possible stale completion), finite navigation and fair replies.
CONSTANTS RetainPrevious, KeyOnly
Slots == {"current", "comparison"}
Epochs == 1..3
VARIABLES epoch, active, pending, shown, failed
vars == <<epoch, active, pending, shown, failed>>
Empty == [slot \in Slots |-> 0]
SameKey(i, j) == i = j \/ {i, j} = {1, 3}

Init ==
    /\ epoch = 1
    /\ active = [slot \in Slots |-> 1]
    /\ pending = Slots \X {1}
    /\ shown = Empty
    /\ failed = Empty

Navigate ==
    /\ epoch < 3
    /\ epoch' = epoch + 1
    /\ \E changed \in SUBSET Slots, disabled \in SUBSET Slots :
       /\ changed # {}
       /\ disabled \subseteq changed
       /\ \A s \in changed \ disabled : ~SameKey(active[s], epoch')
       /\ active' = [s \in Slots |-> IF s \in disabled THEN 0
                                     ELSE IF s \in changed THEN epoch' ELSE active[s]]
       /\ pending' = pending \cup ((changed \ disabled) \X {epoch'})
       /\ shown' = [s \in Slots |-> IF s \in disabled \/ (s \in changed /\ ~RetainPrevious)
                                    THEN 0 ELSE shown[s]]
       /\ failed' = [s \in Slots |-> IF s \in changed THEN 0 ELSE failed[s]]

Reply ==
    \E slot \in Slots, issued \in Epochs, success \in BOOLEAN :
        /\ <<slot, issued>> \in pending
        /\ pending' = pending \ {<<slot, issued>>}
        /\ UNCHANGED <<epoch, active>>
        \* Cleanup invalidates the old effect, including a late rejection.
        /\ IF issued = active[slot] \/ (KeyOnly /\ SameKey(issued, active[slot]))
           THEN /\ shown' = [shown EXCEPT ![slot] = IF success THEN issued ELSE 0]
                /\ failed' = [failed EXCEPT ![slot] = IF success THEN 0 ELSE issued]
           ELSE UNCHANGED <<shown, failed>>

Next == Navigate \/ Reply \/ (pending = {} /\ epoch = 3 /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Reply)

CoherentComparison ==
    /\ shown["current"] # 0
    /\ shown["comparison"] # 0
    /\ shown["current"] = active["current"]
    => shown["comparison"] = active["comparison"]

CurrentWindow ==
    \A s \in Slots :
        /\ shown[s] \in {0, active[s]}
        /\ failed[s] \in {0, active[s]}

Settled ==
    \A s \in Slots : active[s] # 0 =>
        (<<s, active[s]>> \notin pending <=>
            (shown[s] = active[s] \/ failed[s] = active[s]))

EventuallySettled == <>[](pending = {})
=============================================================================
