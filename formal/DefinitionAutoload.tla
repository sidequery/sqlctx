----------------------- MODULE DefinitionAutoload -----------------------
EXTENDS Naturals

\* sqlctx_autoload_for_context takes a context identity before reading the
\* sidecar and parsing it without the mutex. A concurrent define or clear
\* changes identity even when the graph becomes empty again. A conflict
\* returns an error. Only an explicit caller retry can start another read.
\* Two attempts, one mutation, one context. Each scalar denotes a whole
\* graph plus active model. Invalid input clears an uncontested context.
CONSTANT CheckIdentity
VARIABLES phase, epoch, observed, live, saved, parsed, retried, stale
vars == <<phase, epoch, observed, live, saved, parsed, retried, stale>>

Init ==
    /\ phase = "idle" /\ epoch = 0 /\ observed = 0
    /\ live \in {"empty", "old"} /\ saved \in {"empty", "old", "invalid"}
    /\ parsed = "empty" /\ retried = FALSE /\ stale = FALSE

Begin ==
    /\ phase = "idle"
    /\ observed' = epoch /\ phase' = "reading"
    /\ UNCHANGED <<epoch, live, saved, parsed, retried, stale>>

Read ==
    /\ phase = "reading"
    /\ parsed' = IF saved = "invalid" THEN "empty" ELSE saved
    /\ phase' = "publishing"
    /\ UNCHANGED <<epoch, observed, live, saved, retried, stale>>

Mutate ==
    /\ epoch = 0 /\ epoch' = 1
    /\ live' \in {"new", "empty"}
    /\ saved' = IF live' = "new" THEN "new" ELSE saved
    /\ UNCHANGED <<phase, observed, parsed, retried, stale>>

Publish ==
    /\ phase = "publishing"
    /\ IF CheckIdentity /\ observed # epoch
       THEN /\ phase' = "conflict" /\ UNCHANGED <<live, stale>>
       ELSE /\ phase' = "done" /\ live' = parsed
            /\ stale' = (epoch # observed /\ parsed # live)
    /\ UNCHANGED <<epoch, observed, saved, parsed, retried>>

Retry ==
    /\ phase = "conflict" /\ ~retried
    /\ phase' = "idle" /\ retried' = TRUE
    /\ UNCHANGED <<epoch, observed, live, saved, parsed, stale>>

Progress == Begin \/ Read \/ Mutate \/ Publish \/ Retry
Next == Progress \/ (phase = "done" /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Progress)
NoStalePublication == ~stale
Completes == <>(phase = "done")
==========================================================================
