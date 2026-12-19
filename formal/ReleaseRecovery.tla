--------------------------- MODULE ReleaseRecovery --------------------------
EXTENDS Naturals, FiniteSets

\* publish.yml. A dispatch builds one commit, A. Another run can win the
\* branch/tag race first (B). No force pushes. A retry after a lost reply
\* resumes the original tag and immutable artifacts. Two files per package
\* represent its sdist and wheel matrix. Digest mismatch is a hard failure
\* outside the liveness claim, as are expired artifacts and permanent outages.
\* A partial matrix retry can fill a missing target. A duplicate build for
\* another platform gives the right file count but incomplete coverage.
CONSTANTS AtomicPush, ResumeTag, CheckTargets
Packages == 1..3  \* runtime, DAX, base
Files == {"sdist", "wheels"}
VARIABLES main, tag, phase, source, uploaded, released, failed, ready
vars == <<main, tag, phase, source, uploaded, released, failed, ready>>

Init ==
    /\ main = "old" /\ tag = "none" /\ phase = "push" /\ source = "A"
    /\ uploaded = [p \in Packages |-> {}] /\ released = FALSE /\ failed = FALSE
    /\ ready \in BOOLEAN

Push ==
    /\ phase = "push"
    /\ main' = "A"
    /\ tag' = IF AtomicPush THEN "A" ELSE tag
    /\ phase' = IF AtomicPush THEN "upload" ELSE "tag"
    /\ UNCHANGED <<source, uploaded, released, failed, ready>>

Tag ==
    /\ phase = "tag"
    /\ tag' = main /\ phase' = "upload"
    /\ UNCHANGED <<main, source, uploaded, released, failed, ready>>

OtherRun ==
    /\ phase = "push"
    /\ main' = "B" /\ tag' = "B" /\ phase' = "conflict"
    /\ UNCHANGED <<source, uploaded, released, failed, ready>>

FinishMatrix ==
    /\ phase = "upload" /\ ~ready
    /\ ready' = TRUE
    /\ UNCHANGED <<main, tag, phase, source, uploaded, released, failed>>

Retry ==
    /\ ~failed /\ phase \in {"tag", "upload", "ack"}
    /\ failed' = TRUE
    /\ phase' = IF tag = "none" THEN "tag" ELSE "upload"
    /\ source' = IF ResumeTag THEN source ELSE "rebuilt"
    /\ UNCHANGED <<main, tag, uploaded, released, ready>>

Complete(p) == {file[1] : file \in uploaded[p]} = Files

Upload ==
    /\ phase = "upload" /\ (ready \/ ~CheckTargets)
    /\ \E p \in Packages :
        /\ \A prev \in 1..(p-1) : Complete(prev)
        /\ \E f \in Files :
            /\ f \notin {file[1] : file \in uploaded[p]}
            /\ uploaded' = [uploaded EXCEPT ![p] = @ \cup {<<f, source>>}]
    /\ UNCHANGED <<main, tag, phase, source, released, failed, ready>>

Release ==
    /\ phase = "upload" /\ \A p \in Packages : Complete(p)
    /\ released' = TRUE /\ phase' = "ack"
    /\ UNCHANGED <<main, tag, source, uploaded, failed, ready>>

Ack ==
    /\ phase = "ack" /\ phase' = "done"
    /\ UNCHANGED <<main, tag, source, uploaded, released, failed, ready>>

Step == Push \/ Tag \/ OtherRun \/ FinishMatrix \/ Retry \/ Upload \/ Release \/ Ack
Finished == phase \in {"done", "conflict"}
Next == Step \/ (Finished /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Step)

AtomicRefs == main = "old" \/ main = tag
FullMatrix == ~ready => (\A p \in Packages : uploaded[p] = {})
PinnedArtifacts == \A p \in Packages : \A file \in uploaded[p] : file[2] = tag
Ordered == /\ uploaded[3] # {} => (Complete(1) /\ Complete(2))
           /\ released => (\A p \in Packages : Complete(p))
Recovery == <>Finished
=============================================================================
