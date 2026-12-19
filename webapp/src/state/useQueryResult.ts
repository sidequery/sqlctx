import { useEffect, useMemo, useState } from "react";
import type { SqlctxBackend } from "../data/backend";
import type { QueryResult, StructuredQuery } from "../data/types";
import { beginQuery, endQuery } from "./queryActivity";

export type QueryResultState = {
  result?: QueryResult;
  /** Serialized query that produced `result`. */
  resultKey?: string;
  /** Serialized query currently requested by the caller. */
  queryKey?: string;
  loading: boolean;
  error?: string;
};

// Coalesce bursts (rapid filter toggles) — a new state lands well within this window, so only the
// final query in a burst is actually issued. Small enough to feel instant on a single action.
const DEBOUNCE_MS = 80;

/**
 * Expose results and errors only for the current request. Independently loading dashboard
 * panels can then combine totals, comparisons and series without mixing filter windows.
 *
 * Pass `null` to skip (e.g. no metric selected) — yields an idle, non-loading state.
 */
export function useQueryResult(backend: SqlctxBackend, query: StructuredQuery | null): QueryResultState {
  const key = query ? JSON.stringify(query) : undefined;
  // Object identity distinguishes A → B → A and backend changes, while equivalent queries
  // rebuilt on every render still share one request. Check it during render, before effects run.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const request = useMemo(() => query && { backend, query }, [backend, key]);
  const [completed, setCompleted] = useState<{ request: typeof request; state: QueryResultState }>();

  useEffect(() => {
    setCompleted(undefined);
    if (!request) return;
    const controller = new AbortController();
    const { signal } = controller;
    const timer = setTimeout(async () => {
      beginQuery();
      try {
        const result = await request.backend.runQuery(request.query, signal);
        if (!signal.aborted) setCompleted({ request, state: { result, resultKey: key, loading: false } });
      } catch (err) {
        const error = err instanceof Error ? err.message : String(err);
        if (!signal.aborted) setCompleted({ request, state: { error, loading: false } });
      } finally {
        endQuery();
      }
    }, DEBOUNCE_MS);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [request, key]);

  if (completed?.request !== request) return { loading: !!request, queryKey: key };
  return { ...completed.state, queryKey: key };
}
