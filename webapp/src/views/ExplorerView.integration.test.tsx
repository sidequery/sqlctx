import { expect, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import { ExplorerProvider, useExplorer } from "../state/ExplorerContext";
import type { SqlctxBackend } from "../data/backend";
import type { Catalog, QueryResult } from "../data/types";
import { ExplorerView } from "./ExplorerView";
import { MetricTimeSeries } from "../components/MetricTimeSeries";
import { MetricCard } from "../components/MetricCard";
import { Leaderboard } from "../components/Leaderboard";

test("leaderboard shares use the same filters as the ranked rows when a row is selected", async () => {
  const status = { ref: "orders.status", name: "status", model: "orders", label: "Status", type: "string" as const };
  const catalog: Catalog = {
    models: [{
      name: "orders", label: "Orders", dimensions: [status],
      metrics: [{ ref: "orders.revenue", name: "revenue", model: "orders", label: "Revenue" }],
    }],
    graphMetrics: [],
  };
  const backend = {
    runQuery: async (query) => {
      const rows = query.dimensions?.length
        ? [{ status: "paid", revenue: 80 }, { status: "open", revenue: 20 }]
        : [{ revenue: query.filters?.length ? 20 : 100 }];
      return { columns: Object.keys(rows[0]), rows, rowCount: rows.length, sql: "test" };
    },
  } as SqlctxBackend;
  let tree!: ReactTestRenderer;
  const settle = () => act(async () => { await Bun.sleep(120); });
  const ranking = () => tree.root.findByType(Leaderboard).props;
  try {
    await act(async () => {
      tree = create(
        <ExplorerProvider catalog={catalog} backend={backend} onSearchChange={() => {}}
          initialSearch="?view=explore&model=orders&metric=orders.revenue&ctx=pctTotal">
          <ExplorerView />
        </ExplorerProvider>,
        { createNodeMock: (node) => node.props["data-testid"] === "dimension-leaderboard" ? {} : null },
      );
    });
    await settle();
    expect(ranking().rows[0].context.label).toBe("80%");
    await act(async () => ranking().onToggle("open"));
    await settle();
    expect(tree.root.findByType(MetricTimeSeries).props.total).toBe(20);
    expect(ranking().rows[0].context.label).toBe("80%");
    expect(ranking().rows[1].context.label).toBe("20%");
  } finally {
    await act(async () => tree?.unmount());
  }
});

test("a changed date range never pairs new totals or points with the previous window's comparison", async () => {
  let dispatch!: ReturnType<typeof useExplorer>["dispatch"];
  function Capture() {
    dispatch = useExplorer().dispatch;
    return <ExplorerView />;
  }
  const time = { ref: "orders.created_at", name: "created_at", model: "orders", label: "Created", type: "time" as const };
  const status = { ref: "orders.status", name: "status", model: "orders", label: "Status", type: "string" as const };
  const catalog: Catalog = { models: [{ name: "orders", label: "Orders", dimensions: [time, status], timeDimension: time,
    metrics: [{ ref: "orders.revenue", name: "revenue", model: "orders", label: "Revenue" }] }], graphMetrics: [] };
  let finishComparison!: () => void;
  let finishOverlay!: () => void;
  let finishRanking!: () => void;
  const rankings: Array<[string, string | undefined]> = [];
  const backend = {
    runQuery: async (query) => {
      const date = query.filters?.join(" ").match(/2024-0[12]-\d\d/)?.[0] ?? "";
      const ranking = query.dimensions?.[0] === status.ref;
      if (ranking) rankings.push([date, query.timezone]);
      const series = query.dimensions?.[0] === "orders.created_at__day";
      const revenue = date.endsWith("08") ? 90 : 30;
      const row = ranking ? { revenue, status: "paid" } : series ? { revenue, created_at__day: date } : { revenue };
      const result = { columns: Object.keys(row), rows: [row], rowCount: 1, sql: date };
      if (date !== "2024-02-01") return result;
      return new Promise<QueryResult>((resolve) => {
        if (ranking) finishRanking = () => resolve(result);
        else if (series) finishOverlay = () => resolve(result);
        else finishComparison = () => resolve(result);
      });
    },
  } as SqlctxBackend;
  let tree!: ReactTestRenderer;
  const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 120)); });
  const chart = () => tree.root.findByType(MetricTimeSeries).props;
  const rankedRows = () => tree.root.findByType(Leaderboard).props.rows;
  try {
    await act(async () => {
      tree = create(<ExplorerProvider catalog={catalog} backend={backend}
        initialSearch="?view=explore&model=orders&metric=orders.revenue&from=2024-01-08&to=2024-01-14&grain=day&ctx=delta"
        onSearchChange={() => {}}><Capture /></ExplorerProvider>, {
        createNodeMock: (node) => node.props["data-testid"] === "dimension-leaderboard" ? {} : null,
      });
    });
    await settle();
    await settle(); // Ranking the comparison window depends on the current top values.
    expect(chart().prevTotal).toBe(30);
    expect(rankedRows()[0].context.tone).toBe("positive");
    await act(async () => {
      dispatch({ type: "setDateRange", range: { from: "2024-02-08", to: "2024-02-14" } });
      dispatch({ type: "setTimezone", timezone: "America/Chicago" });
    });
    expect(rankedRows()).toEqual([]);
    await settle();
    await settle();
    expect(chart().points).toEqual([{ x: "2024-02-08", y: 90 }]);
    expect(chart().total).toBe(90);
    expect(chart().prevTotal).toBeUndefined();
    expect(chart().comparisonPoints).toEqual([]);
    expect(tree.root.findByType(MetricCard).props.delta).toBeNull();
    expect(rankedRows()[0].context.label).toBe("—");
    expect(rankings).toEqual([
      ["2024-01-08", "UTC"], ["2024-01-01", "UTC"],
      ["2024-02-08", "America/Chicago"], ["2024-02-01", "America/Chicago"],
    ]);
    await act(async () => finishRanking());
    expect(rankedRows()[0].context.tone).toBe("positive");
    await act(async () => finishComparison());
    expect(chart().prevTotal).toBe(30);
    expect(chart().comparisonPoints).toEqual([]);
    await act(async () => finishOverlay());
    expect(chart().comparisonPoints).toEqual([{ x: "2024-02-08", y: 30 }]);
  } finally {
    await act(async () => tree?.unmount());
  }
});

test("sparse comparison keeps its window alignment and stays off after a pending total resolves", async () => {
  let dispatch!: ReturnType<typeof useExplorer>["dispatch"];
  function Capture() {
    dispatch = useExplorer().dispatch;
    return <ExplorerView />;
  }
  const time = { ref: "orders.created_at", name: "created_at", model: "orders", label: "Created", type: "time" as const };
  const catalog: Catalog = { models: [{ name: "orders", label: "Orders", dimensions: [time], timeDimension: time,
    metrics: [{ ref: "orders.revenue", name: "revenue", model: "orders", label: "Revenue" }] }], graphMetrics: [] };
  let resolvePrevious!: (result: QueryResult) => void;
  const backend = {
    runQuery: async (query) => {
      const previous = query.filters?.some((filter) => filter.includes("2024-01-01"));
      if (query.dimensions?.length) {
        const rows = previous
          ? [{ created_at__day: "2024-01-02", revenue: 200 }, { created_at__day: "2024-01-03", revenue: 300 }]
          : [{ created_at__day: "2024-01-08", revenue: 10 }, { created_at__day: "2024-01-09", revenue: 20 }];
        return { columns: ["created_at__day", "revenue"], rows, rowCount: rows.length, sql: "series" };
      }
      if (previous) return new Promise<QueryResult>((resolve) => { resolvePrevious = resolve; });
      return { columns: ["revenue"], rows: [{ revenue: 30 }], rowCount: 1, sql: "total" };
    },
  } as SqlctxBackend;
  let tree!: ReactTestRenderer;
  try {
    await act(async () => {
      tree = create(<ExplorerProvider catalog={catalog} backend={backend}
        initialSearch="?view=explore&model=orders&metric=orders.revenue&from=2024-01-08&to=2024-01-14&grain=day"
        onSearchChange={() => {}}><Capture /></ExplorerProvider>);
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 120)); });
    expect(tree.root.findByType(MetricTimeSeries).props.comparisonPoints)
      .toEqual([{ x: "2024-01-08", y: NaN }, { x: "2024-01-09", y: 200 }]);
    expect(resolvePrevious).toBeFunction();
    await act(async () => dispatch({ type: "setComparison", comparison: "off" }));
    expect(tree.root.findByType(MetricCard).props.delta).toBeNull();
    await act(async () => resolvePrevious({ columns: ["revenue"], rows: [{ revenue: 500 }], rowCount: 1, sql: "previous" }));
    expect(tree.root.findByType(MetricCard).props.delta).toBeNull();
    expect(tree.root.findByType(MetricTimeSeries).props.comparisonPoints).toBeUndefined();
  } finally {
    await act(async () => tree?.unmount());
  }
});
