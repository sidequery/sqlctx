------------------------ MODULE DefinitionFileLock ------------------------
EXTENDS Naturals, FiniteSets

\* sqlctx-rs/src/ffi.rs: sqlctx_define_for_context and
\* sqlctx_add_definition_for_context, across three independent processes.
\* Each writes a distinct addition to the same SQL sidecar. A temp file is
\* private until rename. ledger records all committed additions, including
\* renames just before a crash that prevented acknowledgement. A retry of
\* the same logical addition is outside this single-attempt model.
\*
\* Filesystem supports advisory locking and atomic rename. At most one
\* legacy process can write during an upgrade. Two old processes can
\* still race each other. No external lock-file replacement,
\* inherited handles surviving a crash, or machine power failure. Timeouts
\* stand for returning a busy error. A paused process can resume after any
\* delay. Process exit closes its handle even when ordinary cleanup is lost.
CONSTANTS OsLock, Bridge
Writers == 1..3
VARIABLES legacy, gate
VARIABLES phase, holder, aged, checked, image, disk, ledger, removedSuccessor
vars == <<legacy, gate, phase, holder, aged, checked, image, disk, ledger, removedSuccessor>>

Init ==
    /\ legacy \in (IF OsLock THEN {0,3} ELSE {0})
    /\ gate = "free"
    /\ phase = [w \in Writers |-> "waiting"]
    /\ holder = 0 /\ aged = FALSE
    /\ checked = [w \in Writers |-> 0]
    /\ image = [w \in Writers |-> {}]
    /\ disk = {} /\ ledger = {} /\ removedSuccessor = FALSE

Move(w, next) == phase' = [phase EXCEPT ![w] = next]

Acquire(w) ==
    /\ phase[w] = "waiting"
    \* New writers reserve the old path with a directory. An abandoned
    \* directory is reusable only by the next advisory lock owner.
    /\ IF w = legacy
       THEN /\ gate = "free" /\ gate' = "file" /\ UNCHANGED holder
       ELSE /\ holder = 0 /\ holder' = w
            /\ (~Bridge \/ gate # "file")
            /\ gate' = IF Bridge THEN "directory" ELSE gate
    /\ aged' = FALSE
    /\ Move(w, "locked")
    /\ UNCHANGED <<checked, image, disk, ledger, removedSuccessor>>

ReadAndStage(w) ==
    /\ phase[w] = "locked"
    /\ image' = [image EXCEPT ![w] = disk \cup {w}]
    /\ Move(w, "ready")
    /\ UNCHANGED <<holder, aged, checked, disk, ledger, removedSuccessor, gate>>

Publish(w) ==
    /\ phase[w] = "ready"
    /\ disk' = image[w]
    /\ ledger' = ledger \cup {w}
    /\ Move(w, "published")
    /\ UNCHANGED <<holder, aged, checked, image, removedSuccessor, gate>>

Exit(w) ==
    \* Return after publishing, crash before publishing, or time out.
    /\ phase[w] # "done"
    /\ Move(w, "done")
    /\ IF (w = legacy \/ (holder = w /\ Bridge)) /\ phase[w] = "published"
       THEN gate' = "free"
       ELSE UNCHANGED gate
    /\ IF holder = w /\ (OsLock \/ phase[w] = "published")
       THEN /\ holder' = 0 /\ aged' = FALSE
       ELSE UNCHANGED <<holder, aged>>
    /\ UNCHANGED <<checked, image, disk, ledger, removedSuccessor>>

\* Old stale-file protocol: a five-minute lease is insufficient to prove
\* process death. A second race exists between the final comparison and
\* unlink: two reclaimers may both validate the same old owner token.
Expire ==
    /\ ~OsLock /\ holder # 0 /\ ~aged
    /\ aged' = TRUE
    /\ UNCHANGED <<phase, holder, checked, image, disk, ledger, removedSuccessor, gate>>

Validate(w) ==
    /\ ~OsLock /\ phase[w] = "waiting" /\ aged
    /\ checked' = [checked EXCEPT ![w] = holder]
    /\ Move(w, "unlink")
    /\ UNCHANGED <<holder, aged, image, disk, ledger, removedSuccessor, gate>>

Unlink(w) ==
    /\ phase[w] = "unlink"
    /\ removedSuccessor' = (removedSuccessor \/ (holder # 0 /\ checked[w] # holder))
    /\ holder' = 0 /\ aged' = FALSE
    /\ Move(w, "waiting")
    /\ UNCHANGED <<checked, image, disk, ledger, gate>>

Step ==
    /\ UNCHANGED legacy
    /\ Expire \/ (\E w \in Writers :
        Acquire(w) \/ ReadAndStage(w) \/ Publish(w) \/ Exit(w) \/ Validate(w) \/ Unlink(w))
Done == \A w \in Writers : phase[w] = "done"
Next == Step \/ (Done /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Step)

Exclusive == \A w \in Writers : phase[w] \in {"locked", "ready", "published"} =>
    IF w = legacy THEN gate = "file" /\ holder = 0 ELSE holder = w
NoLostWrites == disk = ledger
SuccessorSafe == ~removedSuccessor
Released == <>(Done /\ holder = 0)
============================================================================
