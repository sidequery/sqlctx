--------------------------- MODULE ArrowStream ----------------------------
EXTENDS Naturals, Sequences

\* sqlctx-rs/src/bin/sqlctx-server.rs, arrow_chunked_response.
\* One HTTP body, one blocking producer. Integers label distinct chunks.
\* The final chunk includes the flushed IPC end marker. Bytes still buffered
\* when an error occurs need not be delivered. Producer state records the
\* JoinHandle outcome independently of channel closure. In the legacy path
\* explicit errors were queued, but panic simply dropped the last sender.
\* A fair consumer drains or disconnects. Driver calls eventually return,
\* fail or unwind. No bound on time spent in a driver or stalled network.
CONSTANTS Capacity, Chunks, CheckJoin
ASSUME Capacity > 0 /\ Chunks > Capacity
VARIABLES queue, sent, received, producer, body
vars == <<queue, sent, received, producer, body>>

Init ==
    /\ queue = <<>> /\ sent = 0 /\ received = <<>>
    /\ producer = "running" /\ body = "open"

Write ==
    /\ producer = "running" /\ body = "open"
    /\ sent < Chunks /\ Len(queue) < Capacity
    /\ sent' = sent + 1
    /\ queue' = Append(queue, sent + 1)
    /\ UNCHANGED <<received, producer, body>>

Exit ==
    /\ producer = "running"
    /\ producer' \in IF body = "disconnected" THEN {"brokenPipe"}
                      ELSE IF sent = Chunks THEN {"success", "error", "panic"}
                      ELSE {"error", "panic"}
    /\ UNCHANGED <<queue, sent, received, body>>

Receive ==
    /\ body = "open" /\ queue # <<>>
    /\ received' = Append(received, Head(queue))
    /\ queue' = Tail(queue)
    /\ UNCHANGED <<producer, sent, body>>

Close ==
    /\ body = "open" /\ queue = <<>> /\ producer # "running"
    /\ body' = IF producer = "error" \/ (CheckJoin /\ producer = "panic")
               THEN "failed" ELSE "eof"
    /\ UNCHANGED <<queue, sent, received, producer>>

Disconnect ==
    /\ body = "open"
    /\ body' = "disconnected"
    /\ queue' = <<>>
    /\ UNCHANGED <<sent, received, producer>>

Done == body # "open" /\ producer # "running"
Progress == Write \/ Exit \/ Receive \/ Close \/ Disconnect
Next == Progress \/ (Done /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Progress)

Prefix(n) == [i \in 1..n |-> i]
BoundedFIFO ==
    /\ Len(queue) <= Capacity
    /\ received = Prefix(Len(received))
    /\ body # "disconnected" => (received \o queue) = Prefix(sent)
CleanEOF == body = "eof" => (producer = "success" /\ received = Prefix(Chunks))
ReportedFailure == body = "failed" => producer \in {"error", "panic"}
Released == <>Done
============================================================================
