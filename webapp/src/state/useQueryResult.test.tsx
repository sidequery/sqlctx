import { describe, expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import type { SqlctxBackend } from "../data/backend";
import type { QueryResult, StructuredQuery } from "../data/types";
import { useQueryResult, type QueryResultState } from "./useQueryResult";

const query: StructuredQuery = { metrics: ["orders.revenue"] };
const result: QueryResult = { columns: ["revenue"], rows: [{ revenue: 123 }], rowCount: 1, sql: "SELECT revenue" };

function deferred() {
  let resolve!: (result: QueryResult) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<QueryResult>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

async function start(backend: SqlctxBackend) {
  let state!: QueryResultState;
  const renders: QueryResultState[] = [];
  function Probe({ query, source = backend }: { query: StructuredQuery | null; source?: SqlctxBackend }) {
    state = useQueryResult(source, query);
    renders.push(state);
    return null;
  }
  let tree!: ReactTestRenderer;
  await act(async () => { tree = create(<Probe query={query} />); });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
  return {
    tree, renders, state: () => state,
    update: (query: StructuredQuery | null, source = backend) => tree.update(<Probe query={query} source={source} />),
  };
}

describe("useQueryResult cancellation", () => {
  test("never renders data or errors from a previous request, even before passive effects run", async () => {
    const replacement = deferred();
    const next = { runQuery: () => replacement.promise } as SqlctxBackend;
    let calls = 0;
    const probe = await start({ runQuery: async () => { calls++; return result; } } as SqlctxBackend);
    try {
      await act(async () => probe.update({ ...query }));
      expect(probe.state().result).toEqual(result);
      expect(calls).toBe(1);
      const firstNewRender = probe.renders.length;
      await act(async () => probe.update(query, next));
      expect(probe.renders[firstNewRender]).toEqual({ loading: true, queryKey: JSON.stringify(query) });
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
      await act(async () => replacement.reject(new Error("unavailable")));
      expect(probe.state().error).toBe("unavailable");
      const firstRetryRender = probe.renders.length;
      await act(async () => probe.update(query));
      expect(probe.renders[firstRetryRender]).toEqual({ loading: true, queryKey: JSON.stringify(query) });
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
      expect(probe.state().result).toEqual(result);
      expect(calls).toBe(2);
    } finally {
      await act(async () => probe.tree.unmount());
    }
  });

  test.each(["resolve", "reject"] as const)("ignores a late %s after disabling an in-flight query", async (completion) => {
    const pending = deferred();
    let signal: AbortSignal | undefined;
    const probe = await start({ runQuery: (_, requestSignal) => {
      signal = requestSignal;
      return pending.promise;
    } } as SqlctxBackend);
    try {
      expect(signal?.aborted).toBe(false);
      await act(async () => probe.update(null));
      expect(signal?.aborted).toBe(true);
      expect(probe.state()).toEqual({ loading: false, queryKey: undefined });
      await act(async () => {
        if (completion === "resolve") pending.resolve(result);
        else pending.reject(new Error("stale failure"));
      });
      expect(probe.state()).toEqual({ loading: false, queryKey: undefined });
    } finally {
      await act(async () => probe.tree.unmount());
    }
  });

  test("a disabled then re-enabled query ignores its old response", async () => {
    const old = deferred();
    const current = deferred();
    let calls = 0;
    const probe = await start({ runQuery: () => ++calls === 1 ? old.promise : current.promise } as SqlctxBackend);
    try {
      await act(async () => probe.update(null));
      await act(async () => probe.update(query));
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
      expect(calls).toBe(2);
      await act(async () => current.resolve(result));
      await act(async () => old.resolve({ ...result, rows: [{ revenue: 999 }] }));
      expect(probe.state().result).toEqual(result);
    } finally {
      await act(async () => probe.tree.unmount());
    }
  });

  test("a late failure from A cannot replace its retry after a debounced A → B → A change", async () => {
    const first = deferred();
    const retry = deferred();
    let calls = 0;
    const probe = await start({ runQuery: () => ++calls === 1 ? first.promise : retry.promise } as SqlctxBackend);
    try {
      await act(async () => probe.update({ ...query, filters: ["orders.status = 'paid'"] }));
      await act(async () => probe.update(query));
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
      expect(calls).toBe(2);
      await act(async () => first.reject(new Error("stale failure")));
      expect(probe.state()).toEqual({ loading: true, queryKey: JSON.stringify(query) });
      await act(async () => retry.resolve(result));
      expect(probe.state().result).toEqual(result);
    } finally {
      await act(async () => probe.tree.unmount());
    }
  });
});
