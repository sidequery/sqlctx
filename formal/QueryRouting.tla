-------------------------- MODULE QueryRouting --------------------------
EXTENDS Naturals

\* Two HTTP requests for identical SQL, each with a fixed security scope.
\* Generation changes once, independently of physical rollup availability.
\* The table abstracts one cached entry (other entries can be evicted).
\* Successes only are cached. In-flight coordination is in ResultCache.
\* No freshness claim about external data changes within a generation.
CONSTANT PinGeneration, NarrowFallback, EnforceStrict
Requests == 1..2
VARIABLES epoch, available, calls, cache
vars == <<epoch, available, calls, cache>>

Init ==
    /\ epoch = 0
    /\ available \in BOOLEAN
    /\ calls = [i \in Requests |-> [phase |-> "idle"]]
    /\ cache = [valid |-> FALSE]

Plan(i) ==
    /\ calls[i].phase = "idle"
    /\ \E route \in {"off","raw","rollup"}, strict \in BOOLEAN, user \in 1..2 :
        LET deny == strict /\ (route = "raw" \/ (route = "off" /\ EnforceStrict))
        IN calls' = [calls EXCEPT ![i] =
            [phase |-> IF deny THEN "done" ELSE "lookup", strict |-> strict,
             sql |-> IF route = "rollup" THEN "rollup" ELSE "raw",
             user |-> user, version |-> epoch, retry |-> "none"]]
    /\ UNCHANGED <<epoch, available, cache>>

Key(c) == <<c.sql, c.user, c.version>>
LookupKey(c) == IF PinGeneration THEN Key(c) ELSE <<c.sql,c.user,epoch>>
Lookup(i) ==
    /\ calls[i].phase = "lookup"
    /\ LET c == calls[i]
           key == LookupKey(c)
           hit == IF cache.valid THEN cache.key = key ELSE FALSE
       IN calls' = [calls EXCEPT ![i] =
           [phase |-> IF hit THEN "done" ELSE "execute", strict |-> c.strict,
            sql |-> c.sql, user |-> c.user, version |-> c.version, retry |-> c.retry, key |-> key]]
    /\ UNCHANGED <<epoch, available, cache>>

Execute(i) ==
    /\ calls[i].phase = "execute"
    /\ LET c == calls[i]
       IN \E status \in (IF c.sql = "rollup" /\ ~available THEN {"missing"} ELSE {"ok","badColumn"}) :
           IF c.sql = "rollup" /\ ~c.strict /\ (status = "missing" \/ (~NarrowFallback /\ status = "badColumn"))
           THEN /\ calls' = [calls EXCEPT ![i].sql = "raw", ![i].retry = status, ![i].phase = "lookup"]
                /\ UNCHANGED cache
           ELSE /\ calls' = [calls EXCEPT ![i].phase = "done"]
                /\ cache' = IF status = "ok" THEN [valid |-> TRUE, key |-> c.key, origin |-> Key(c)] ELSE cache
    /\ UNCHANGED <<epoch, available>>

Change ==
    /\ epoch = 0 /\ epoch' = 1
    /\ available' \in BOOLEAN
    /\ UNCHANGED <<calls, cache>>

Done == \A i \in Requests : calls[i].phase = "done"
Work == \E i \in Requests : Plan(i) \/ Lookup(i) \/ Execute(i)
Spec == Init /\ [][Work \/ Change \/ (Done /\ UNCHANGED vars)]_vars /\ WF_vars(Work)
CacheIsolation ==
    cache.valid =>
        /\ cache.key = cache.origin
        /\ \A i \in Requests : LET c == calls[i] IN
               c.phase = "lookup" => (cache.key = LookupKey(c) => cache.origin = Key(c))
Strict == \A i \in Requests : LET c == calls[i] IN c.phase \in {"lookup","execute"} => (~c.strict \/ c.sql = "rollup")
OnlyMissing == \A i \in Requests : LET c == calls[i] IN c.phase # "idle" => c.retry # "badColumn"
Completion == <>Done
=========================================================================
