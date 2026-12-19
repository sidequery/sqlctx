--------------------------- MODULE PreparedCatalog --------------------------
EXTENDS TLC

(*
One DuckDB catalog, two connections, two models with the same metric.
Each connection prepares SELECTs for both models plus an unqualified
CREATE OR REPLACE METRIC before its transaction. An unset preference
represents a fresh connection. Only the writer mutates the catalog, once.
Both sessions can change MODEL repeatedly and commit or roll back.

Begin is first catalog access in the transaction. The host supplies atomic
snapshot isolation. ExecuteSqlctxMutation replaces the catalog macro and
SqlctxCatalogSession::SetActive lazily saves the first prior preference.
RegisterSqlctxCatalogRead / Write require rebinding. Rebind = FALSE is a
hypothetical plan-reuse bug. SaveFirst = FALSE simulates saving only the
most recent preference. Neither switch describes an observed host defect.

The reference stores a session preference at transaction entry, applies
only the requested write, and records publication separately. Checking a
prepared read at every state covers execution before, during and after a
transaction without introducing state for a read-only operation.
*)
CONSTANTS Rebind, SaveFirst
Sessions == {"writer", "reader"}
Models == {"orders", "returns"}
Initial == [m \in Models |-> "sum"]
VARIABLES catalog, session, written, published, preference
vars == <<catalog, session, written, published, preference>>
Plan == [s \in Sessions |-> [catalog |-> Initial, target |-> preference[s]]]

Init ==
    /\ catalog = Initial
    /\ preference \in {[writer |-> "orders", reader |-> r] : r \in {"returns", "unset"}}
    /\ session = [s \in Sessions |->
          [phase |-> "before", active |-> preference[s], saved |-> "none",
           snapshot |-> Initial, reference |-> preference[s], seen |-> "none"]]
    /\ written = "none"
    /\ published = "none"

Begin(s) ==
    /\ session[s].phase = "before"
    /\ session' = [session EXCEPT ![s].phase = "open", ![s].snapshot = catalog,
                                   ![s].seen = published]
    /\ UNCHANGED <<catalog, written, published>>

SelectModel(s, m) ==
    /\ session[s].phase = "open"
    /\ session' = [session EXCEPT
          ![s].saved = IF SaveFirst /\ @ # "none" THEN @ ELSE session[s].active,
          ![s].active = m, ![s].reference = m]
    /\ UNCHANGED <<catalog, written, published>>

Target(s) == IF Rebind THEN session[s].active ELSE Plan[s].target
ExecuteWrite ==
    /\ session["writer"].phase = "open" /\ written = "none"
    /\ written' = session["writer"].reference
    /\ session' = [session EXCEPT
            !["writer"].snapshot[Target("writer")] = "count",
            !["writer"].saved = IF SaveFirst /\ @ # "none" THEN @ ELSE session["writer"].active]
    /\ UNCHANGED <<catalog, published>>

End(s, commit) ==
    /\ session[s].phase = "open"
    /\ LET tx == session[s]
       IN /\ session' = [session EXCEPT
                    ![s].phase = "done", ![s].saved = "none",
                    ![s].active = IF commit \/ tx.saved = "none" THEN tx.active ELSE tx.saved,
                    ![s].reference = IF commit THEN tx.reference ELSE preference[s]]
          /\ IF s = "writer" /\ commit
             THEN /\ catalog' = tx.snapshot
                  /\ published' = written
             ELSE UNCHANGED <<catalog, published>>
    /\ UNCHANGED written

Step ==
    \/ ExecuteWrite
    \/ \E s \in Sessions :
          \/ Begin(s)
          \/ \E m \in Models : SelectModel(s,m)
          \/ \E commit \in BOOLEAN : End(s,commit)
    \/ (\A s \in Sessions : session[s].phase = "done") /\ UNCHANGED vars

Next == Step /\ UNCHANGED preference

Read(s) == IF ~Rebind THEN Plan[s].catalog
           ELSE IF session[s].phase = "open" THEN session[s].snapshot ELSE catalog
VisibleWrite(s) ==
    IF session[s].phase # "open" THEN published
    ELSE IF s = "writer" THEN written ELSE session[s].seen

PreparedReadMatchesSnapshot ==
    \A s \in Sessions : \A m \in Models :
        Read(s)[m] = IF m = VisibleWrite(s) THEN "count" ELSE "sum"

SessionPreferenceRestored ==
    \A s \in Sessions : session[s].active = session[s].reference
=============================================================================
