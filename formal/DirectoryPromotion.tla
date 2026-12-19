----------------------- MODULE DirectoryPromotion ---------------------------
EXTENDS Naturals

\* sqlctx/formats.py: two publishers can stage concurrently. The parent
\* directory lock covers recovery, overwrite check, publication and rollback.
\* Each payload stands for a complete tree. A reader resolves one path at
\* a time. No transaction is implied across separate filesystem lookups.
\* Portable readers may see absence during the rename gap. Atomic exchange
\* publishes without a gap. Model a process failure, not power loss. Assume
\* cooperating publishers, OS lock release at exit, and a single retry.
\* Private scratch after commit is irrelevant to later recovery because its
\* next entry is gone. Legacy cancellation cleaned up the only previous tree.
\* Both publishers inspect the initial output before staging. An early
\* overwrite check alone misses a destination installed by the other writer.
CONSTANTS Legacy, CheckAtPublish
Writers == 1..2
Missing == 0
Original == 3
VARIABLES atomic, overwrite, remaining, owner, output, backup, expected,
          interrupted, observed, reference
vars == <<atomic, overwrite, remaining, owner, output, backup, expected,
          interrupted, observed, reference>>

Init ==
    /\ atomic \in BOOLEAN
    /\ overwrite \in [Writers -> BOOLEAN]
    /\ owner = 0
    /\ output \in {Original, Missing}
    /\ remaining = {w \in Writers : overwrite[w] \/ output = Missing}
    /\ expected = output
    /\ backup = Missing
    /\ interrupted = FALSE
    /\ observed = output
    /\ reference = output

\* A writer can be killed before or after acquiring the lock. Only the
\* portable two-move gap leaves unresolved publication state across restart.
Recover ==
    /\ owner = 0 /\ backup # Missing
    /\ output' = backup
    /\ backup' = Missing
    /\ UNCHANGED <<remaining, owner, expected, interrupted>>

Attempt(w) ==
    /\ owner = 0 /\ backup = Missing /\ w \in remaining
    /\ IF CheckAtPublish /\ output # Missing /\ ~overwrite[w]
       THEN /\ remaining' = remaining \ {w}
            /\ UNCHANGED <<owner, output, backup, expected>>
       ELSE IF atomic \/ output = Missing
            THEN /\ output' = w /\ expected' = w
                 /\ remaining' = remaining \ {w}
                 /\ UNCHANGED <<owner, backup>>
            ELSE /\ backup' = output /\ output' = Missing
                 /\ owner' = w
                 /\ UNCHANGED <<expected, remaining>>
    /\ UNCHANGED interrupted

Commit ==
    /\ owner # 0
    /\ output' = owner /\ expected' = owner
    /\ remaining' = remaining \ {owner}
    /\ owner' = 0 /\ backup' = Missing
    /\ UNCHANGED interrupted

Interrupt ==
    /\ owner # 0 /\ ~interrupted
    /\ owner' = 0 /\ interrupted' = TRUE
    /\ UNCHANGED <<expected, remaining>>
    /\ \/ UNCHANGED <<output, backup>>  \* process death
       \/ /\ output' = IF Legacy THEN Missing ELSE backup
          /\ backup' = Missing            \* cancellation and cleanup

Progress ==
    /\ UNCHANGED <<atomic, overwrite, observed, reference>>
    /\ (Recover \/ (\E w \in Writers : Attempt(w)) \/ Commit \/ Interrupt)
Read ==
    /\ observed' = output /\ reference' = expected
    /\ UNCHANGED <<atomic, overwrite, remaining, owner, output, backup, expected, interrupted>>
Spec == Init /\ [][Progress \/ Read]_vars /\ WF_vars(Progress)

Recoverable == (IF output = Missing THEN backup ELSE output) = expected
CoherentRead == observed = reference \/ (~atomic /\ observed = Missing)
NoOverwrite == \A w \in Writers : (output # Missing /\ ~overwrite[w]) => ~ENABLED (Attempt(w) /\ output' # output)
Settled == <>(remaining = {} /\ output = expected /\ backup = Missing)
============================================================================
