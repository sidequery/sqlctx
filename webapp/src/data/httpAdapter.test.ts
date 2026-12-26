import { afterEach, describe, expect, mock, test } from "bun:test";

import { HttpBackend } from "./httpAdapter";

const originalFetch = globalThis.fetch;
const originalLocation = Object.getOwnPropertyDescriptor(globalThis, "location");

afterEach(() => {
  globalThis.fetch = originalFetch;
  if (originalLocation) Object.defineProperty(globalThis, "location", originalLocation);
  else delete (globalThis as { location?: Location }).location;
});

describe("HttpBackend browser sessions", () => {
  test("uses an in-memory short-lived session for a cross-origin backend", async () => {
    Object.defineProperty(globalThis, "location", {
      configurable: true,
      value: new URL("https://ui.example.test/dashboard"),
    });
    const requests: Array<[RequestInfo | URL, RequestInit | undefined]> = [];
    globalThis.fetch = mock(async (input: RequestInfo | URL, init?: RequestInit) => {
      requests.push([input, init]);
      if (String(input).endsWith("/auth/session")) {
        return Response.json({ expires_in: 600, session_token: "short-lived" });
      }
      return Response.json({ status: "ok" });
    }) as typeof fetch;

    const backend = new HttpBackend({ baseUrl: "https://api.example.test" });
    await backend.createBrowserSession("long-lived");
    await backend.health();

    expect(requests[0][1]?.credentials).toBe("include");
    expect(requests[0][1]?.headers).toEqual({
      Authorization: "Bearer long-lived",
      "X-sqlctx-Session-Mode": "header",
    });
    expect(requests[1][1]?.credentials).toBe("include");
    expect(requests[1][1]?.headers).toEqual({ Authorization: "sqlctx-Session short-lived" });
  });
});

describe("HttpBackend.getDashboard", () => {
  test("returns null when the dashboard endpoint is absent", async () => {
    globalThis.fetch = mock(async () => new Response("Not found", { status: 404 })) as typeof fetch;

    await expect(new HttpBackend().getDashboard()).resolves.toBeNull();
  });

  test("ignores an embedded host's HTML SPA fallback", async () => {
    globalThis.fetch = mock(
      async () => new Response("<!doctype html><title>sqlctx</title>", { headers: { "Content-Type": "text/html" } }),
    ) as typeof fetch;

    await expect(new HttpBackend().getDashboard()).resolves.toBeNull();
  });

  test("returns a JSON dashboard document", async () => {
    const dashboard = { schema: "sqlctx.dashboard.v1", title: "Revenue", tabs: [] } as const;
    globalThis.fetch = mock(async () => Response.json(dashboard)) as typeof fetch;

    await expect(new HttpBackend().getDashboard()).resolves.toEqual(dashboard);
  });

  test("normalizes validator-accepted scalar query fields", async () => {
    const dashboard = {
      title: "Revenue",
      tabs: [{
        id: "overview",
        charts: [{
          id: "revenue",
          query: {
            metrics: "orders.revenue",
            dimensions: "orders.status",
            filters: "orders.status = 'completed'",
            segments: "orders.completed",
            order_by: "orders.revenue DESC",
          },
          interactions: { select: { fields: "orders.status" }, brush: { fields: "orders.created_at", channel: "x" } },
        }],
      }],
    };
    globalThis.fetch = mock(async () => Response.json(dashboard)) as typeof fetch;

    const normalized = await new HttpBackend().getDashboard();
    expect(normalized?.tabs[0].charts[0].query).toMatchObject({
      metrics: ["orders.revenue"],
      dimensions: ["orders.status"],
      filters: ["orders.status = 'completed'"],
      segments: ["orders.completed"],
      order_by: ["orders.revenue DESC"],
    });
    expect(normalized?.tabs[0].charts[0].interactions).toMatchObject({
      select: { fields: ["orders.status"] },
      brush: { fields: ["orders.created_at"], channel: "x" },
    });
  });

  test("handles explicit null brush and select interactions without discarding dashboard", async () => {
    const dashboard = {
      title: "Revenue",
      tabs: [{
        id: "overview",
        charts: [{
          id: "revenue",
          query: { metrics: ["orders.revenue"] },
          interactions: { brush: null, select: null },
        }],
      }],
    };
    globalThis.fetch = mock(async () => Response.json(dashboard)) as typeof fetch;

    const normalized = await new HttpBackend().getDashboard();
    expect(normalized).not.toBeNull();
    expect(normalized?.tabs[0].charts[0].interactions).toEqual({ brush: null, select: null });
  });

  test("does not fall through to /graph when /describe returns 401", async () => {
    const paths: string[] = [];
    globalThis.fetch = mock(async (input: RequestInfo | URL) => {
      paths.push(String(input));
      return new Response("Unauthorized", { status: 401 });
    }) as typeof fetch;

    await expect(new HttpBackend().getCatalog()).rejects.toThrow("/describe failed (401)");
    expect(paths).toEqual(["/describe"]);
  });

  test("verifies fallback bearer token when /auth/session returns 404", async () => {
    globalThis.fetch = mock(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/auth/session")) return new Response("Not found", { status: 404 });
      const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
      if (auth === "Bearer valid-token") return Response.json({ models: [] });
      return new Response("Unauthorized", { status: 401 });
    }) as typeof fetch;

    const backend = new HttpBackend();
    await expect(backend.createBrowserSession("bad-token")).rejects.toThrow("401");
    await expect(backend.createBrowserSession("valid-token")).resolves.toBeUndefined();
  });
});
