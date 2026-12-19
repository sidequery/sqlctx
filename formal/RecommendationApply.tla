------------------------- MODULE RecommendationApply -------------------------
EXTENDS Naturals

\* sqlctx/core/preagg_management.py. Two publishers add distinct named
\* recommendations to two files each. A set represents a file's prior
\* definitions plus any additions. One independent edit adds a field.
\* Planning may encounter a physical prefix, but ordered directory locks
\* and a journal of the prior snapshot protect public model loads.
\*
\* Each publish replaces one file, not the entire tree. Atomic comparison
\* abstracts native exchange and verification of the displaced bytes during
\* publish and rollback. On fallback filesystems writers must cooperate during
\* the final rename. An edit is an independent addition, not removal of an
\* acknowledged recommendation. Retry assumes any displaced editor save
\* needing manual reconciliation has been resolved.
\* One exception is compensated, or one crash leaves a physical prefix.
\* Retries are fresh CLI invocations with identical recommendations.
\* Progress assumes retries, successful rollback I/O, and finite contention.
CONSTANTS Protected, AllowEdit, AllowFault, Journaled
Writers == {1, 2}
User == 3
Files == {1, 2}
Empty == [f \in Files |-> {}]

VARIABLES disk, plan, phase, owner, fault, edit, pending
vars == <<disk, plan, phase, owner, fault, edit, pending>>

Init ==
    /\ disk = Empty
    /\ plan = [w \in Writers |-> Empty]
    /\ phase = [w \in Writers |-> "read1"]
    /\ owner = 0
    /\ fault = "none"
    /\ edit = 0
    /\ pending = 0

Read(w, f) ==
    /\ phase[w] = IF f = 1 THEN "read1" ELSE "read2"
    /\ plan' = [plan EXCEPT ![w][f] = disk[f]]
    /\ phase' = [phase EXCEPT ![w] = IF f = 1 THEN "read2" ELSE "lock"]
    /\ UNCHANGED <<disk, owner, fault, edit, pending>>

Validate(w) ==
    /\ phase[w] = "lock" /\ owner = 0
    /\ pending \in {0, w}
    /\ LET stale == Protected /\ plan[w] # disk
       IN /\ phase' = [phase EXCEPT ![w] = IF stale THEN "read1" ELSE "first"]
          /\ owner' = IF Protected /\ ~stale THEN w ELSE 0
          /\ pending' = IF Journaled /\ ~stale THEN w ELSE pending
    /\ UNCHANGED <<disk, plan, fault, edit>>

Publish(w, f) ==
    /\ phase[w] = IF f = 1 THEN "first" ELSE "second"
    /\ IF Protected /\ disk[f] # plan[w][f]
       THEN /\ phase' = [phase EXCEPT ![w] = "undo"]
            /\ UNCHANGED disk
       ELSE /\ disk' = [disk EXCEPT ![f] = plan[w][f] \cup {w}]
            /\ phase' = [phase EXCEPT ![w] = IF f = 1 THEN "second" ELSE "commit"]
    /\ UNCHANGED <<plan, owner, fault, edit, pending>>

Release(w) ==
    /\ phase[w] \in {"commit", "undo"}
    /\ IF phase[w] = "commit" /\ (~Protected \/ (\A f \in Files : disk[f] = plan[w][f] \cup {w}))
       THEN /\ phase' = [phase EXCEPT ![w] = "done"]
            /\ pending' = 0
            /\ UNCHANGED disk
       ELSE /\ phase' = [phase EXCEPT ![w] = "read1"]
            \* Restore only files that still contain this writer's output.
            /\ disk' = [f \in Files |->
                  IF disk[f] = plan[w][f] \cup {w} THEN plan[w][f] ELSE disk[f]]
            /\ pending' = IF \A f \in Files : w \notin disk'[f] THEN 0 ELSE pending
    /\ owner' = 0
    /\ UNCHANGED <<plan, fault, edit>>

Interrupt(w) ==
    /\ AllowFault /\ fault = "none"
    /\ phase[w] \in {"second", "commit"}
    /\ fault' \in {"exception", "crash"}
    /\ IF fault' = "exception" /\ Protected
       THEN /\ phase' = [phase EXCEPT ![w] = "undo"]
            /\ UNCHANGED owner
       ELSE /\ phase' = [phase EXCEPT ![w] = "read1"]
            /\ owner' = 0
    /\ UNCHANGED <<disk, plan, edit, pending>>

Edit ==
    /\ AllowEdit /\ edit = 0
    /\ edit' \in Files
    /\ disk' = [disk EXCEPT ![edit'] = @ \cup {User}]
    /\ UNCHANGED <<phase, plan, owner, fault, pending>>

AllDone == \A w \in Writers : phase[w] = "done"
Work ==
    \E w \in Writers :
        \/ \E f \in Files : Read(w, f) \/ Publish(w, f)
        \/ Validate(w) \/ Release(w) \/ Interrupt(w)
Next == Work \/ Edit \/ (AllDone /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Work)

AcknowledgedWrites ==
    \A w \in Writers : phase[w] = "done" => (\A f \in Files : w \in disk[f])
EditSurvives == edit # 0 => User \in disk[edit]
\* Each writer adds a distinct recommendation to both files. Removing
\* the pending addition projects the journal's pre-batch content. Readers
\* hold shared locks for the whole capture and reject conflicting edits.
Visible(f) == disk[f] \ {pending}
AtomicRead == owner = 0 => (\A w \in Writers : (w \in Visible(1)) = (w \in Visible(2)))
Exclusive == \A w \in Writers : phase[w] \in {"first", "second", "commit", "undo"} => owner = w
Restored ==
    \A w \in Writers : (phase[w] \in {"commit", "undo"} /\ phase'[w] = "read1" /\ fault' = fault) =>
        (\A f \in Files : disk'[f] = plan[w][f] \/ (User \in disk'[f] /\ disk'[f] = disk[f]))
Rollback == [][Restored]_vars
EventuallyApplied == <>AllDone
=============================================================================
