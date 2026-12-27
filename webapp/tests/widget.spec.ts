import path from "node:path";
import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";

test("AnyWidget renders its canonical loading state and a clearable brush pill", async ({ page }) => {
  await page.goto("/components");
  await page.addStyleTag({ path: path.resolve("../sqlctx/widget/static/widget.css") });
  const widgetModuleUrl = `data:text/javascript;base64,${readFileSync(path.resolve("../sqlctx/widget/static/widget.js")).toString("base64")}`;

  await page.evaluate(async (moduleUrl) => {
    const { default: widget } = await import(moduleUrl);
    const values: Record<string, unknown> = {
      filters: {},
      metrics_config: [{ key: "orders.revenue", label: "Revenue", format: "currency" }],
      dimensions_config: [],
      selected_metric: "orders.revenue",
      date_range: ["2024-01-01", "2024-12-31"],
      brush_selection: ["2024-03-01", "2024-03-31"],
      metric_series_data: "",
      metric_totals: {},
      transport: "base64",
      status: "loading",
      time_grain_options: ["day"],
      time_grain: "day",
    };
    const listeners = new Map<string, Set<() => void>>();
    const model = {
      get: (key: string) => values[key],
      set: (key: string, value: unknown) => {
        values[key] = value;
        for (const listener of listeners.get(`change:${key}`) ?? []) listener();
      },
      save_changes: () => undefined,
      on: (event: string, listener: () => void) => {
        const set = listeners.get(event) ?? new Set();
        set.add(listener);
        listeners.set(event, set);
      },
      off: (event: string, listener?: () => void) => {
        if (listener) listeners.get(event)?.delete(listener);
        else listeners.delete(event);
      },
    };
    const host = document.createElement("div");
    host.id = "widget-test-host";
    document.body.replaceChildren(host);
    widget.render({ model, el: host });
  }, widgetModuleUrl);

  await expect(page.getByText("Loading metrics…", { exact: true })).toBeVisible();
  await expect(page.locator(".metrics-col [data-state=loading]")).toHaveCSS("display", "grid");
  await expect(page.getByText("Date:", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Remove filter/ }).click();
  await expect(page.getByText("Date:", { exact: true })).toHaveCount(0);
  await expect(page.getByText("No filters", { exact: true })).toBeVisible();
});

test("AnyWidget redraws binary results and removes its binary observers on cleanup", async ({ page }) => {
  const { tableFromArrays, tableToIPC } = await import("apache-arrow");
  const dimension = (value: number) => Array.from(tableToIPC(tableFromArrays({ country: ["US"], revenue: [value] })));
  const series = Array.from(tableToIPC(tableFromArrays({ __time: ["2024-01-01"], revenue: [10] })));
  const widgetModuleUrl = `data:text/javascript;base64,${readFileSync(path.resolve("../sqlctx/widget/static/widget.js")).toString("base64")}`;
  await page.goto("/components");
  const observed = await page.evaluate(async ({ moduleUrl, before, after, series }) => {
    const { default: widget } = await import(moduleUrl);
    const values: Record<string, unknown> = {
      transport: "binary", metrics_config: [{ key: "revenue", label: "Revenue" }],
      dimensions_config: [{ key: "country", ref: "orders.country", label: "Country" }],
      dimension_data: {}, dimension_data_binary: { country: new Uint8Array(before) },
      metric_series_data_binary: new Uint8Array(), metric_totals: { revenue: 10 },
      selected_metric: "revenue", status: "ready",
    };
    const listeners = new Map<string, Set<() => void>>();
    const model = {
      get: (key: string) => values[key],
      set: (key: string, value: unknown) => {
        values[key] = value;
        for (const listener of listeners.get(`change:${key}`) ?? []) listener();
      },
      save_changes: () => undefined,
      on: (event: string, listener: () => void) => {
        const set = listeners.get(event) ?? new Set();
        set.add(listener);
        listeners.set(event, set);
      },
      off: (event: string, listener?: () => void) => {
        if (listener) listeners.get(event)?.delete(listener);
        else listeners.delete(event);
      },
    };
    const host = document.createElement("div");
    document.body.replaceChildren(host);
    const cleanup = widget.render({ model, el: host });
    const initial = host.querySelector(".dimensions-grid")?.textContent;
    const loading = host.querySelector(".metrics-col")?.textContent;
    model.set("dimension_data_binary", { country: new Uint8Array(after) });
    const updated = host.querySelector(".dimensions-grid")?.textContent;
    model.set("metric_series_data_binary", new Uint8Array(series));
    const metrics = host.querySelector(".metrics-col")?.textContent;
    model.set("selected_metric", "profit");
    const selected = host.querySelector(".dimensions-grid")?.textContent;
    cleanup();
    return { initial, loading, updated, metrics, selected,
      binaryObservers: [...listeners].filter(([key]) => key.includes("binary")).flatMap(([, set]) => [...set]).length };
  }, { moduleUrl: widgetModuleUrl, before: dimension(10), after: dimension(99), series });
  expect(observed.initial).toContain("US10");
  expect(observed.updated).toContain("US99");
  expect(observed.loading).toContain("Loading metrics");
  expect(observed.metrics).toContain("Revenue");
  expect(observed.metrics).not.toContain("Loading metrics");
  expect(observed.selected).toContain("Ranked by profit");
  expect(observed.binaryObservers).toBe(0);
});

test("AnyWidget preserves hourly brushes and finalizes only the owning view's pending filter", async ({ page }) => {
  const { Table, TimestampMillisecond, vectorFromArray, tableFromArrays, tableToIPC } = await import("apache-arrow");
  const series = Array.from(tableToIPC(new Table({
    __time: vectorFromArray([Date.UTC(2024, 0, 1, 9), Date.UTC(2024, 0, 1, 10)], new TimestampMillisecond()),
    revenue: vectorFromArray([10, 20]),
  })));
  const dimension = Array.from(tableToIPC(tableFromArrays({ country: ["US", "CA"], revenue: [10, 20] })));
  const moduleUrl = `data:text/javascript;base64,${readFileSync(path.resolve("../sqlctx/widget/static/widget.js")).toString("base64")}`;
  await page.goto("/components");
  await page.addStyleTag({ path: path.resolve("../sqlctx/widget/static/widget.css") });
  const views = await page.evaluateHandle(async ({ moduleUrl, series, dimension }) => {
    const { default: widget } = await import(moduleUrl);
    const values: Record<string, unknown> = {
      transport: "binary", status: "ready", time_grain: "hour", time_grain_options: ["hour"],
      metrics_config: [{ key: "revenue", label: "Revenue" }], selected_metric: "revenue",
      dimensions_config: [{ key: "country", ref: "orders.country", label: "Country" }],
      metric_series_data_binary: new Uint8Array(series), metric_totals: { revenue: 30 },
      dimension_data_binary: { country: new Uint8Array(dimension) }, filters: {},
    };
    const listeners = new Map<string, Set<() => void>>();
    const saved: Record<string, unknown>[] = [];
    const model = {
      get: (key: string) => values[key],
      set(key: string, value: unknown) {
        values[key] = value;
        for (const listener of listeners.get(`change:${key}`) ?? []) listener();
      },
      save_changes: () => saved.push({ ...values }),
      on(event: string, callback: () => void) {
        const handlers = listeners.get(event) ?? new Set();
        handlers.add(callback);
        listeners.set(event, handlers);
      },
      off: (event: string, callback: () => void) => listeners.get(event)?.delete(callback),
    };
    const first = document.createElement("div");
    const second = document.createElement("div");
    document.body.replaceChildren(first, second);
    const closeFirst = widget.render({ model, el: first });
    const closeSecond = widget.render({ model, el: second });
    return { first, second, saved, closeFirst, closeSecond };
  }, { moduleUrl, series, dimension });
  const box = (await page.locator(".metrics-col svg[role=img]").first().boundingBox())!;
  await page.mouse.move(box.x + 4, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width - 4, box.y + box.height / 2);
  await page.mouse.up();
  expect(await views.evaluate(({ saved }) => saved.at(-1)?.brush_selection))
    .toEqual(["2024-01-01T09:00:00", "2024-01-01T10:00:00"]);
  // Keep these operations in one turn, before either view's 400ms timer can fire.
  const selections = await views.evaluate(({ first, second, saved, closeFirst, closeSecond }) => {
    first.querySelector<HTMLButtonElement>('[data-value="US"]')!.click();
    second.querySelector<HTMLButtonElement>('[data-value="CA"]')!.click();
    closeFirst();
    const pending = saved.at(-1)?.active_dimension;
    closeSecond();
    return { pending, finished: saved.at(-1)?.active_dimension, filters: saved.at(-1)?.filters };
  });
  expect(selections).toEqual({ pending: "country", finished: "", filters: { country: ["US", "CA"] } });
});
