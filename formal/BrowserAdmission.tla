-------------------------- MODULE BrowserAdmission ---------------------------
EXTENDS Naturals, Sequences, FiniteSets

\* webapp/src/data/httpAdapter.ts, Semaphore.run and HttpBackend.request.
\* Three arrivals compete for one slot. One credential exchange aborts all
\* prior session signals. Its completion (cookie, header, bearer fallback or
\* failure) starts a fresh epoch. Calls during exchange reject immediately
\* and are omitted. A reserved waiter resumes in a separate microtask.
\* Active cancellation still holds capacity until fetch/decoding settles.
\* An error body can finish decoding after its response headers arrive.
\* Assume finite responses or eventual abort delivery, fair microtasks.
CONSTANTS ReserveSlot, CancelOldQueue, IgnoreLate, CheckBody
Calls == 1..3
VARIABLES phase, epoch, submitted, queue, occupied, cancelled, wrongDispatch, stalePrompt, staleBody
vars == <<phase, epoch, submitted, queue, occupied, cancelled, wrongDispatch, stalePrompt, staleBody>>

Init ==
    /\ phase = [i \in Calls |-> "new"]
    /\ epoch = 0
    /\ submitted = [i \in Calls |-> 0]
    /\ queue = <<>>
    /\ occupied = 0
    /\ cancelled = {}
    /\ wrongDispatch = FALSE
    /\ stalePrompt = FALSE
    /\ staleBody = FALSE

Arrive(i) ==
    /\ phase[i] = "new"
    /\ \A j \in 1..(i-1) : phase[j] # "new"
    /\ submitted' = [submitted EXCEPT ![i] = epoch]
    /\ IF occupied = 0
       THEN /\ phase' = [phase EXCEPT ![i] = "sent"]
            /\ occupied' = 1
            /\ UNCHANGED queue
       ELSE /\ phase' = [phase EXCEPT ![i] = "waiting"]
            /\ queue' = Append(queue, i)
            /\ UNCHANGED occupied
    /\ UNCHANGED <<epoch, cancelled, wrongDispatch, stalePrompt, staleBody>>

Resume(i) ==
    /\ phase[i] = "granted"
    /\ occupied' = IF ReserveSlot THEN occupied ELSE occupied + 1
    /\ phase' = [phase EXCEPT ![i] = IF i \in cancelled THEN "release" ELSE "sent"]
    /\ wrongDispatch' = (wrongDispatch \/ (i \notin cancelled /\ submitted[i] # epoch))
    /\ UNCHANGED <<queue, epoch, submitted, cancelled, stalePrompt, staleBody>>

Respond(i) ==
    /\ phase[i] = "sent"
    /\ phase' = [phase EXCEPT ![i] = IF i \in cancelled THEN "release" ELSE "reading"]
    \* A 401 may race abort delivery. Only a live request should prompt.
    /\ \E denied \in BOOLEAN :
        stalePrompt' = (stalePrompt \/ (denied /\ submitted[i] # epoch /\ (~IgnoreLate \/ i \notin cancelled)))
    /\ UNCHANGED <<epoch, submitted, queue, occupied, cancelled, wrongDispatch, staleBody>>

Decode(i) ==
    /\ phase[i] = "reading"
    /\ phase' = [phase EXCEPT ![i] = "release"]
    /\ staleBody' = (staleBody \/ (submitted[i] # epoch /\ (~CheckBody \/ i \notin cancelled)))
    /\ UNCHANGED <<epoch, submitted, queue, occupied, cancelled, wrongDispatch, stalePrompt>>

Release(i) ==
    /\ phase[i] = "release"
    /\ IF queue = <<>>
       THEN /\ phase' = [phase EXCEPT ![i] = "done"]
            /\ occupied' = occupied - 1
            /\ UNCHANGED queue
       ELSE /\ phase' = [phase EXCEPT ![i] = "done", ![Head(queue)] = "granted"]
            /\ queue' = Tail(queue)
            /\ occupied' = IF ReserveSlot THEN occupied ELSE occupied - 1
    /\ UNCHANGED <<epoch, submitted, cancelled, wrongDispatch, stalePrompt, staleBody>>

Abort(ids) ==
    /\ cancelled' = cancelled \cup ids
    /\ queue' = SelectSeq(queue, LAMBDA j : j \notin ids)
    /\ phase' = [i \in Calls |-> IF i \in ids /\ phase[i] = "waiting" THEN "done" ELSE phase[i]]
    /\ UNCHANGED <<submitted, occupied, wrongDispatch, stalePrompt, staleBody>>

Active == {i \in Calls : phase[i] \in {"sent", "reading"}}
Pending == Active \cup {i \in Calls : phase[i] \in {"waiting", "granted"}}
Renew ==
    /\ epoch = 0
    /\ epoch' = 1
    /\ Abort(IF CancelOldQueue THEN Pending ELSE Active)

Cancel(i) ==
    /\ i \in Pending \ cancelled
    /\ Abort({i})
    /\ UNCHANGED epoch

Progress == Renew \/ (\E i \in Calls : Arrive(i) \/ Resume(i) \/ Respond(i) \/ Decode(i) \/ Release(i) \/ Cancel(i))
Done == \A i \in Calls : phase[i] = "done"
Next == Progress \/ (Done /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Progress)

Bounded == Cardinality(Active) <= 1
Owned == occupied = Cardinality(Active \cup {i \in Calls : phase[i] \in {"granted", "release"}})
SessionBound == ~wrongDispatch
CurrentPrompt == ~stalePrompt
CurrentBody == ~staleBody
Drained == <>(Done /\ occupied = 0 /\ queue = <<>>)
==============================================================================
