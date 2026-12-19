------------------------- MODULE DocumentLifecycle -------------------------
EXTENDS Naturals, Sequences

\* sqlctx-rs/src/bin/sqlctx-lsp.rs. One URI, two open lifetimes, two
\* full-text snapshots per lifetime and one delayed rename or quick fix.
\* The server locks through enqueue. PublishDiagnostics is FIFO, while a
\* workspace edit can arrive independently. Model a client advertising both
\* version capabilities and rejecting mismatched versions. The client drops
\* replies from closed lifetimes (wire versions can repeat after reopening).
\* Legacy clients receive unversioned payloads and must serialize application.
\* The transport orders didOpen/didClose. Stale denotes a duplicate or
\* regressing change, or a stray change while closed, within this lifetime.
CONSTANTS TrackDocuments, TagDiagnostics, TagEdits, RevalidateFix
VARIABLES epoch, current, stored, queue, edit, badDiagnostic, badEdit
vars == <<epoch, current, stored, queue, edit, badDiagnostic, badEdit>>
Packet(v, tagged) == [generation |-> epoch, source |-> v, version |-> IF tagged THEN v ELSE 0]

Init ==
    /\ epoch = 0 /\ current = 0 /\ stored = 0
    /\ queue = <<>> /\ edit = [generation |-> 0]
    /\ badDiagnostic = FALSE /\ badEdit = FALSE

Open ==
    /\ current = 0 /\ epoch < 2
    /\ epoch' = epoch + 1 /\ current' = 1 /\ stored' = 1
    /\ queue' = Append(queue, [Packet(1, TagDiagnostics) EXCEPT !.generation = epoch + 1])
    /\ UNCHANGED <<edit, badDiagnostic, badEdit>>

Change ==
    /\ current = 1
    /\ current' = 2 /\ stored' = 2
    /\ queue' = Append(queue, Packet(2, TagDiagnostics))
    /\ UNCHANGED <<epoch, edit, badDiagnostic, badEdit>>

\* Ignoring a rejected notification is a stuttering step. 3 denotes a
\* different body with an inadmissible version in the old implementation.
Stale ==
    /\ ~TrackDocuments /\ epoch > 0 /\ stored # 3
    /\ stored' = 3
    /\ queue' = Append(queue, Packet(3, TagDiagnostics))
    /\ UNCHANGED <<epoch, current, edit, badDiagnostic, badEdit>>

Close ==
    /\ current # 0
    /\ current' = 0
    /\ stored' = IF TrackDocuments THEN 0 ELSE stored
    /\ queue' = IF TrackDocuments THEN Append(queue, Packet(0, FALSE)) ELSE queue
    /\ UNCHANGED <<epoch, edit, badDiagnostic, badEdit>>

PrepareEdit ==
    /\ stored # 0 /\ edit.generation = 0
    /\ edit' = Packet(stored, TagEdits)
    /\ UNCHANGED <<epoch, current, stored, queue, badDiagnostic, badEdit>>

\* Text 1 lacks a name and text 2 already has one. The client can request
\* fixes for the first diagnostic after both publications have arrived.
\* Tagging that stale insertion with version 2 would let the client apply it.
StaleFix ==
    /\ ~RevalidateFix /\ stored = 2 /\ queue = <<>> /\ edit.generation = 0
    /\ edit' = [Packet(stored, TagEdits) EXCEPT !.source = 1]
    /\ UNCHANGED <<epoch, current, stored, queue, badDiagnostic, badEdit>>

WouldApplyStale(p) ==
    /\ p.generation = epoch /\ current # 0 /\ p.source # 0
    /\ p.version \in {0, current} /\ p.source # current

DeliverEdit ==
    /\ edit.generation \in {1, 2}
    /\ badEdit' = WouldApplyStale(edit)
    /\ edit' = [generation |-> 3]
    /\ UNCHANGED <<epoch, current, stored, queue, badDiagnostic>>

DeliverDiagnostic ==
    /\ queue # <<>>
    /\ badDiagnostic' = (badDiagnostic \/ WouldApplyStale(Head(queue)))
    /\ queue' = Tail(queue)
    /\ UNCHANGED <<epoch, current, stored, edit, badEdit>>

Next == Open \/ Change \/ Stale \/ Close \/ PrepareEdit \/ StaleFix \/ DeliverEdit
        \/ DeliverDiagnostic \/ (epoch = 2 /\ current = 0 /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(DeliverDiagnostic) /\ WF_vars(DeliverEdit)
CurrentSnapshot == current = stored
FreshDiagnostics == ~badDiagnostic
FreshEdits == ~badEdit
Drained == <>[](queue = <<>> /\ edit.generation \in {0, 3})
============================================================================
