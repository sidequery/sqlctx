import { afterEach, expect, mock, test } from "bun:test";

import { HttpBackend } from "./httpAdapter";

const originalFetch = globalThis.fetch;
const originalLocation = Object.getOwnPropertyDescriptor(globalThis, "location");

afterEach(() => {
  globalThis.fetch = originalFetch;
  if (originalLocation) Object.defineProperty(globalThis, "location", originalLocation);
  else delete (globalThis as { location?: Location }).location;
});

const query = (id: number) => ({ metrics: [`metric_${id}`] });
const payload = () => Response.json({ sql: "select 1", rows: [{ value: 1 }] });
const drainMicrotasks = () => new Promise((resolve) => setTimeout(resolve, 0));

test("rejects unusable or fractional concurrency limits", () => {
  for (const maxConcurrency of [0, -1, 1.5, NaN, Infinity]) {
    expect(() => new HttpBackend({ maxConcurrency })).toThrow(RangeError);
  }
});

test("older AbortController implementations support queries, cancellation and session renewal", async () => {
  const any = Object.getOwnPropertyDescriptor(AbortSignal, "any");
  const check = Object.getOwnPropertyDescriptor(AbortSignal.prototype, "throwIfAborted");
  try {
    Object.defineProperty(AbortSignal, "any", { configurable: true, value: undefined });
    Object.defineProperty(AbortSignal.prototype, "throwIfAborted", { configurable: true, value: undefined });
    const backend = new HttpBackend({ maxConcurrency: 1 });
    const first = Promise.withResolvers<Response>();
    const started: string[] = [];
    globalThis.fetch = mock((path: RequestInfo | URL) => {
      started.push(String(path));
      return path === "/query" && started.length === 1 ? first.promise : Promise.resolve(payload());
    }) as typeof fetch;
    const active = new AbortController();
    const queued = new AbortController();
    const outcomes = Promise.allSettled([
      backend.runQuery(query(1), active.signal),
      backend.runQuery(query(2), queued.signal),
    ]);
    queued.abort();
    await backend.createBrowserSession("new");
    first.resolve(payload());
    expect((await outcomes).map((r) => r.status)).toEqual(["rejected", "rejected"]);
    expect((await backend.runQuery(query(3), new AbortController().signal)).rowCount).toBe(1);
    expect(started).toEqual(["/query", "/auth/session", "/query"]);
  } finally {
    if (any) Object.defineProperty(AbortSignal, "any", any);
    if (check) Object.defineProperty(AbortSignal.prototype, "throwIfAborted", check);
  }
});

test("renewal discards old error details still decoding from a previous request", async () => {
  const backend = new HttpBackend();
  const body = Promise.withResolvers<{ detail: string }>();
  globalThis.fetch = mock(async (path: RequestInfo | URL) =>
    path === "/query" ? { ok: false, status: 500, json: () => body.promise } : payload(),
  ) as typeof fetch;
  const result = backend.runQuery(query(1)).catch((error: Error) => error.name);
  await drainMicrotasks();
  await backend.createBrowserSession("replacement");
  body.resolve({ detail: "old error" });
  expect(await result).toBe("AbortError");
});

test("only one exchange can install credentials, and a failed exchange allows retry", async () => {
  const exchange = Promise.withResolvers<Response>();
  const backend = new HttpBackend();
  let requests = 0;
  globalThis.fetch = mock(() => ++requests === 1 ? exchange.promise : Promise.resolve(payload())) as typeof fetch;
  const login = backend.createBrowserSession("first");
  await expect(backend.createBrowserSession("racing")).rejects.toThrow("in progress");
  await expect(backend.runQuery(query(1))).rejects.toThrow();
  expect(requests).toBe(1);
  exchange.resolve(new Response(null, { status: 401 }));
  await expect(login).rejects.toThrow("401");
  await backend.createBrowserSession("retry");
  expect((await backend.runQuery(query(2))).rowCount).toBe(1);
});

test("handoff reserves the only slot for the oldest waiter even if a newcomer races its continuation", async () => {
  // Sweep arrival times across fetch, decoding, release and the waiter's continuation.
  for (let delay = 0; delay < 10; delay++) {
    const held = Promise.withResolvers<Response>();
    const started: string[] = [];
    globalThis.fetch = mock((_input: RequestInfo | URL, init: RequestInit) => {
      const metric = JSON.parse(String(init.body)).metrics[0];
      started.push(metric);
      return metric === "metric_2" ? held.promise : Promise.resolve(payload());
    }) as typeof fetch;
    const backend = new HttpBackend({ maxConcurrency: 1 });
    const first = backend.runQuery(query(1));
    const waiter = backend.runQuery(query(2));
    for (let i = 0; i < delay; i++) await Promise.resolve();
    const newcomer = backend.runQuery(query(3));
    await drainMicrotasks();
    const beforeRelease = [...started];
    held.resolve(payload());
    await Promise.all([first, waiter, newcomer]);
    expect(beforeRelease).toEqual(["metric_1", "metric_2"]);
    expect(started).toEqual(["metric_1", "metric_2", "metric_3"]);
  }
});

test("cancelled waiters never fetch and failed active queries release their slots", async () => {
  const active = Promise.withResolvers<Response>();
  const started: string[] = [];
  globalThis.fetch = mock((_input: RequestInfo | URL, init: RequestInit) => {
    started.push(JSON.parse(String(init.body)).metrics[0]);
    return started.length === 1 ? active.promise : Promise.resolve(payload());
  }) as typeof fetch;
  const backend = new HttpBackend({ maxConcurrency: 1 });
  const controller = new AbortController();
  const outcomes = Promise.allSettled([
    backend.runQuery(query(1)),
    backend.runQuery(query(2), controller.signal),
    backend.runQuery(query(3)),
  ]);
  controller.abort();
  active.reject(new Error("offline"));
  expect((await outcomes).map((r) => r.status)).toEqual(["rejected", "rejected", "fulfilled"]);
  expect(started).toEqual(["metric_1", "metric_3"]);
});

test("renewal invalidates queued work, late 401s, and responses decoded under the prior session", async () => {
  const onUnauthorized = mock(() => {});
  const backend = new HttpBackend({ maxConcurrency: 1, onUnauthorized });
  const prior = Promise.withResolvers<Response>();
  const decoding = Promise.withResolvers<{ sql: string }>();
  const requests: string[] = [];
  globalThis.fetch = mock((path: RequestInfo | URL) => {
    requests.push(String(path));
    if (path === "/auth/session") return Promise.resolve(Response.json({ expires_in: 30 }));
    if (path === "/compile") return Promise.resolve({ ok: true, json: () => decoding.promise });
    return requests.length === 1 ? prior.promise : Promise.resolve(payload());
  }) as typeof fetch;
  const outcomes = Promise.allSettled([
    backend.runQuery(query(1)),
    backend.runQuery(query(2)),
    backend.compile(query(3)),
  ]);
  await drainMicrotasks();
  await backend.createBrowserSession("new");
  prior.resolve(new Response(null, { status: 401 }));
  decoding.resolve({ sql: "old" });
  expect((await outcomes).map((r) => r.status)).toEqual(["rejected", "rejected", "rejected"]);
  expect(onUnauthorized).not.toHaveBeenCalled();
  expect(requests).toEqual(["/query", "/compile", "/auth/session"]);
  expect((await backend.runQuery(query(4))).rows).toEqual([{ value: 1 }]);
  globalThis.fetch = mock(async () => new Response(null, { status: 401 })) as typeof fetch;
  await expect(backend.runQuery(query(5))).rejects.toThrow("401");
  expect(onUnauthorized).toHaveBeenCalledTimes(1);
});

test("an obsolete describe failure cannot fall back to graph in the replacement session", async () => {
  const describe = Promise.withResolvers<Response>();
  const backend = new HttpBackend();
  const requests: string[] = [];
  globalThis.fetch = mock((path: RequestInfo | URL) => {
    requests.push(String(path));
    return path === "/describe" ? describe.promise : Promise.resolve(Response.json({}));
  }) as typeof fetch;
  const result = Promise.allSettled([backend.getCatalog()]);
  await backend.createBrowserSession("next");
  describe.resolve(new Response(null, { status: 401 }));
  expect((await result)[0].status).toBe("rejected");
  expect(requests).toEqual(["/describe", "/auth/session"]);
});

test("falling back to bearer authentication drops an earlier cross-origin session header", async () => {
  Object.defineProperty(globalThis, "location", {
    configurable: true,
    value: new URL("https://ui.example.test"),
  });
  const backend = new HttpBackend({ baseUrl: "https://api.example.test" });
  let count = 0;
  let sent;
  globalThis.fetch = mock(async (_path: RequestInfo | URL, init: RequestInit) => {
    if (++count === 1) return Response.json({ session_token: "old" });
    if (count === 2) return new Response(null, { status: 404 });
    sent = init.headers;
    return payload();
  }) as typeof fetch;
  await backend.createBrowserSession("first");
  await backend.createBrowserSession("second");
  await backend.runQuery(query(1));
  expect(sent).toMatchObject({ Authorization: "Bearer second" });
});
