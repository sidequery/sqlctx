#!/usr/bin/env node
// Browser smoke tests for sqlctx static dashboards.
//
// Run with Playwright available, for example:
// bunx --bun -p playwright node ${SQLCTX_PLUGIN_ROOT}/skills/webapp-builder/scripts/verify_static_interactions.mjs --url http://127.0.0.1:4519/

import process from "node:process";

function requireFlagValue(argv, index, flag) {
  const value = argv[index + 1];
  if (value === undefined || value === "" || value.startsWith("-")) {
    throw new Error(`Missing value for ${flag}`);
  }
  return value;
}

function isLoopbackHost(hostname) {
  const normalized = hostname.toLowerCase().replace(/^\[|\]$/g, "");
  if (normalized === "localhost" || normalized === "::1") return true;
  if (/^127(?:\.\d{1,3}){3}$/.test(normalized)) {
    return normalized.split(".").every((octet) => Number(octet) <= 255);
  }
  return false;
}

function validateTargetUrl(rawUrl, allowRemote) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error(`Invalid --url: ${rawUrl}`);
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Unsupported --url scheme '${parsed.protocol}' (only http: and https: are allowed)`);
  }
  if (!allowRemote && !isLoopbackHost(parsed.hostname)) {
    throw new Error(
      `Refusing non-loopback --url host '${parsed.hostname}' without --allow-remote`,
    );
  }
  return parsed.toString();
}

function parseArgs(argv) {
  const args = {
    headless: true,
    timeout: 10000,
    allowRemote: false,
  };
  for (let index = 2; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--url") {
      args.url = requireFlagValue(argv, index, "--url");
      index += 1;
    } else if (arg === "--headed") {
      args.headless = false;
    } else if (arg === "--allow-remote") {
      args.allowRemote = true;
    } else if (arg === "--timeout") {
      const rawTimeout = requireFlagValue(argv, index, "--timeout");
      index += 1;
      args.timeout = Number(rawTimeout);
    } else if (arg === "--help" || arg === "-h") {
      args.help = true;
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }
  if (!args.help) {
    if (!Number.isFinite(args.timeout) || args.timeout <= 0) {
      throw new Error(`--timeout must be a positive finite number, got: ${args.timeout}`);
    }
    if (args.url) {
      args.url = validateTargetUrl(args.url, args.allowRemote);
    }
  }
  return args;
}

function usage() {
  return `Usage:
  bunx --bun -p playwright node \${SQLCTX_PLUGIN_ROOT}/skills/webapp-builder/scripts/verify_static_interactions.mjs --url http://127.0.0.1:4519/

Options:
  --url <url>       App URL to test (http/https; loopback host required unless --allow-remote is set).
  --allow-remote    Allow navigating to a non-loopback http/https host.
  --headed          Run a headed browser.
  --timeout <ms>    Per-action timeout (positive finite ms). Default: 10000.
`;
}

async function safeText(locator) {
  if ((await locator.count()) === 0) return "";
  return locator.first().innerText();
}

async function snapshot(page) {
  return {
    metricText: await safeText(page.locator('[data-testid="metric-totals"]')),
    leaderboardText: await safeText(page.locator('[data-testid="dimension-leaderboard"]')),
    previewText: await safeText(page.locator('[data-testid="data-preview"]')),
    filterCount: await page.locator('[data-testid="filter-pills"] [data-dimension]').count(),
    selectedMetricCount: await page.locator('[data-testid="metric-totals"] [data-selected="true"]').count(),
    selectedMetricIdentity: await page
      .locator('[data-testid="metric-totals"] [data-selected="true"]')
      .evaluateAll((nodes) => nodes.map((node) => node.getAttribute("data-metric") || "").join("|")),
    selectedRowCount: await page.locator('[data-testid="leaderboard-rows"] [data-selected="true"]').count(),
    columnChartCount: await page.locator("svg.sdm-column-chart").count(),
    sparklineCount: await page.locator("svg.sdm-sparkline").count(),
  };
}

function changed(before, after, fields) {
  return fields.some((field) => before[field] !== after[field]);
}

async function expectChange(name, before, after, fields) {
  if (!changed(before, after, fields)) {
    throw new Error(`${name} did not change any of: ${fields.join(", ")}`);
  }
}

async function waitForSnapshotChange(name, page, before, fields, timeout) {
  let after = await snapshot(page);
  if (changed(before, after, fields)) return after;

  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    await page.waitForTimeout(Math.min(100, Math.max(1, deadline - Date.now())));
    after = await snapshot(page);
    if (changed(before, after, fields)) return after;
  }

  await expectChange(name, before, after, fields);
  return after;
}

async function firstUnselectedIndex(locator) {
  return locator.evaluateAll((nodes) => nodes.findIndex((node) => node.getAttribute("data-selected") !== "true"));
}

function assertRequiredInteraction(name, result) {
  if (result.skipped) {
    throw new Error(`${name} interaction was skipped: ${result.reason}`);
  }
}

async function assertNoPersistentStateGallery(page) {
  const stateTexts = [
    "Loading: metrics are refreshing with stable layout.",
    "Empty: no rows for the current filter set.",
    "Error: query failed or returned an invalid result shape.",
  ];
  const counts = await Promise.all(stateTexts.map((text) => page.getByText(text, { exact: true }).count()));
  if (counts.every((count) => count > 0)) {
    throw new Error("Loading, empty, and error states are all rendered as persistent dashboard content.");
  }
}

async function assertChartsBounded(page) {
  const chartState = await page.locator("svg.sdm-sparkline, svg.sdm-column-chart").evaluateAll((charts) =>
    charts.map((chart) => {
      const style = globalThis.getComputedStyle(chart);
      const rect = chart.getBoundingClientRect();
      return {
        className: chart.getAttribute("class") || "",
        overflow: style.overflow,
        width: rect.width,
        height: rect.height,
        hasViewBox: chart.hasAttribute("viewBox"),
      };
    }),
  );
  for (const chart of chartState) {
    if (!chart.hasViewBox || chart.overflow !== "hidden" || chart.width <= 0 || chart.height <= 0) {
      throw new Error(`Chart is not bounded: ${JSON.stringify(chart)}`);
    }
  }
}

async function waitForRenderedDashboard(page, timeout) {
  await page.waitForFunction(
    () => {
      const status = document.querySelector('[data-testid="app-status"]');
      if (status?.dataset.error === "true") return true;
      return document.querySelectorAll('[data-testid="metric-totals"] [data-metric]').length > 0;
    },
    undefined,
    { timeout },
  );
  const errorText = await safeText(page.locator('[data-testid="app-status"][data-error="true"]'));
  if (errorText) {
    throw new Error(`Dashboard failed to render: ${errorText}`);
  }
}

async function clickFirstFilterRemove(page, timeout) {
  const removeButtons = page.locator('[data-testid="filter-pills"] button');
  if ((await removeButtons.count()) === 0) return { skipped: true, reason: "no removable filter pills" };
  const before = await snapshot(page);
  await removeButtons.first().click({ timeout });
  const after = await waitForSnapshotChange(
    "Removing a filter pill",
    page,
    before,
    ["metricText", "leaderboardText", "previewText", "filterCount"],
    timeout,
  );
  return { skipped: false, before, after };
}

async function clickLeaderboardRow(page, timeout) {
  const rows = page.locator('[data-testid="leaderboard-rows"] button[data-dimension]');
  if ((await rows.count()) === 0) return { skipped: true, reason: "no interactive leaderboard rows" };
  const rowIndex = await firstUnselectedIndex(rows);
  if (rowIndex < 0) return { skipped: true, reason: "no unselected leaderboard rows" };
  const before = await snapshot(page);
  await rows.nth(rowIndex).click({ timeout });
  const after = await waitForSnapshotChange(
    "Clicking a leaderboard row",
    page,
    before,
    ["metricText", "previewText", "filterCount"],
    timeout,
  );
  if (after.selectedRowCount < 1) {
    throw new Error("Clicking a leaderboard row did not mark any row selected.");
  }
  return { skipped: false, before, after };
}

async function clickMetricCard(page, timeout) {
  const metrics = page.locator('[data-testid="metric-totals"] button[data-metric]');
  const metricCards = page.locator('[data-testid="metric-totals"] [data-metric]');
  if ((await metricCards.count()) === 1) {
    return { skipped: true, optional: true, reason: "single metric card" };
  }
  if ((await metrics.count()) < 2) return { skipped: true, reason: "fewer than two interactive metric cards" };
  const metricIndex = await firstUnselectedIndex(metrics);
  if (metricIndex < 0) return { skipped: true, reason: "no unselected interactive metric cards" };
  const before = await snapshot(page);
  await metrics.nth(metricIndex).click({ timeout });
  const after = await waitForSnapshotChange(
    "Clicking a metric card",
    page,
    before,
    ["leaderboardText", "selectedMetricIdentity"],
    timeout,
  );
  if (after.selectedMetricCount < 1) {
    throw new Error("Clicking a metric card did not mark any metric selected.");
  }
  return { skipped: false, before, after };
}

async function clickReset(page, timeout) {
  const reset = page.locator('[data-action="reset"], button:has-text("Reset filters")');
  if ((await reset.count()) === 0) return { skipped: true, reason: "no reset control" };
  const before = await snapshot(page);
  await reset.first().click({ timeout });
  const after = await waitForSnapshotChange(
    "Clicking reset",
    page,
    before,
    ["metricText", "previewText", "filterCount", "selectedMetricIdentity"],
    timeout,
  );
  return { skipped: false, before, after };
}

async function main() {
  const args = parseArgs(process.argv);
  if (args.help) {
    console.log(usage());
    return 0;
  }
  if (!args.url) {
    throw new Error("--url is required.\n" + usage());
  }

  const { chromium } = await import("playwright");
  const browser = await chromium.launch({ headless: args.headless });
  const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
  const consoleErrors = [];
  page.on("console", (message) => {
    if (message.type() === "error") consoleErrors.push(message.text());
  });
  page.on("pageerror", (error) => {
    consoleErrors.push(error.message);
  });

  try {
    await page.goto(args.url, { waitUntil: "load", timeout: args.timeout });
    await waitForRenderedDashboard(page, args.timeout);

    const initial = await snapshot(page);
    await assertNoPersistentStateGallery(page);
    await assertChartsBounded(page);
    const leaderboard = await clickLeaderboardRow(page, args.timeout);
    assertRequiredInteraction("Leaderboard row", leaderboard);
    const reset = await clickReset(page, args.timeout);
    assertRequiredInteraction("Reset", reset);
    const filteredLeaderboard = await clickLeaderboardRow(page, args.timeout);
    assertRequiredInteraction("Leaderboard row for filter removal", filteredLeaderboard);
    const filter = await clickFirstFilterRemove(page, args.timeout);
    assertRequiredInteraction("Filter removal", filter);
    const metric = await clickMetricCard(page, args.timeout);
    if (!metric.optional) {
      assertRequiredInteraction("Metric card", metric);
    }
    const metricReset = metric.skipped ? { skipped: true, reason: metric.reason } : await clickReset(page, args.timeout);
    if (!metric.skipped) {
      assertRequiredInteraction("Metric reset", metricReset);
    }
    const final = await snapshot(page);

    if (consoleErrors.length > 0) {
      throw new Error(`Console errors: ${consoleErrors.join(" | ")}`);
    }

    console.log(
      JSON.stringify(
        {
          ok: true,
          url: args.url,
          initial,
          checks: {
            boundedCharts: true,
            noPersistentStateGallery: true,
            filter,
            leaderboard,
            filteredLeaderboard,
            metric,
            reset,
            metricReset,
          },
          final,
        },
        null,
        2,
      ),
    );
    return 0;
  } finally {
    await browser.close();
  }
}

main()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
