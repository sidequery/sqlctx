/**
 * sqlctx MetricsExplorer anywidget
 *
 * Ported from the sqlctx-demo Pyodide implementation.
 * Renders metric cards with sparklines and dimension leaderboards.
 */

import { DataType, DateUnit, TimeUnit, tableFromIPC } from "apache-arrow";
import {
  formatValue as formatUiValue,
  removeFilterValue,
  renderDimensionLeaderboardCards as mountDimensionLeaderboards,
  renderFilterPills as mountFilterPills,
  renderMetricSummaryCards as mountMetricCards,
  renderSelectOptions,
  renderState as mountState,
  toggleFilterValue,
  unmountContainer,
} from "../plugins/sqlctx/skills/webapp-builder/assets/ui-dist/sqlctx-ui-static.js";

// ============================================================================
// Utility Functions
// ============================================================================

const MAX_SAFE_BIGINT = BigInt(Number.MAX_SAFE_INTEGER);
const MIN_SAFE_BIGINT = BigInt(Number.MIN_SAFE_INTEGER);

function formatDecimalValue(unscaledStr, scale) {
  const negative = unscaledStr.startsWith("-");
  const rawDigits = (negative ? unscaledStr.slice(1) : unscaledStr).replace(/^0+(?=\d)/, "") || "0";
  if (rawDigits === "0") return 0;

  try {
    const unscaled = BigInt(unscaledStr);
    if (unscaled >= MIN_SAFE_BIGINT && unscaled <= MAX_SAFE_BIGINT && Math.abs(scale) <= 20) {
      const num = Number(`${unscaledStr}e${-scale}`);
      if (Number.isFinite(num)) return num;
    }
  } catch {
    // Fall through to exact decimal string representation.
  }

  const sign = negative ? "-" : "";
  if (scale === 0) return `${sign}${rawDigits}`;
  if (scale < 0) return `${sign}${rawDigits}${"0".repeat(-scale)}`;
  if (rawDigits.length <= scale) {
    return `${sign}0.${"0".repeat(scale - rawDigits.length)}${rawDigits}`;
  }
  const split = rawDigits.length - scale;
  return `${sign}${rawDigits.slice(0, split)}.${rawDigits.slice(split)}`;
}

function epochToDate(value) {
  if (typeof value === "bigint") {
    const abs = value < 0n ? -value : value;
    let msBig = value;
    if (abs >= 100_000_000_000_000_000n) msBig = value / 1_000_000n; // nanoseconds
    else if (abs >= 100_000_000_000_000n) msBig = value / 1_000n; // microseconds
    const ms = Number(msBig);
    return Number.isFinite(ms) ? new Date(ms) : null;
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    const abs = Math.abs(value);
    let ms = value;
    if (abs >= 1e17) ms = Math.trunc(value / 1e6); // nanoseconds
    else if (abs >= 1e14) ms = Math.trunc(value / 1e3); // microseconds
    return new Date(ms);
  }
  return null;
}

function formatDate(date) {
  if (date === null || date === undefined || date === "") return "";
  if (typeof date === "string") {
    const tIndex = date.indexOf("T");
    if (tIndex > 0) return date.slice(0, tIndex);
    const spaceIndex = date.indexOf(" ");
    if (spaceIndex > 0 && /^[+-]?\d{4,}-\d{2}-\d{2}/.test(date)) return date.slice(0, spaceIndex);
    return date;
  }
  if (date instanceof Date) {
    return Number.isFinite(date.getTime()) ? date.toISOString().split("T")[0] : "";
  }
  if (typeof date === "number" || typeof date === "bigint") {
    const parsed = epochToDate(date);
    return parsed && Number.isFinite(parsed.getTime()) ? parsed.toISOString().split("T")[0] : String(date);
  }
  return String(date);
}

function parseDateValue(value) {
  if (value === null || value === undefined || value === "") return null;
  if (value instanceof Date) return Number.isFinite(value.getTime()) ? value : null;
  if (typeof value === "number" || typeof value === "bigint") {
    const parsed = epochToDate(value);
    return parsed && Number.isFinite(parsed.getTime()) ? parsed : null;
  }
  if (typeof value === "string") {
    const match = value.match(/^([+-]?\d{4,}-\d{2}-\d{2})/);
    if (match) {
      const parsed = new Date(`${match[1]}T00:00:00Z`);
      return Number.isFinite(parsed.getTime()) ? parsed : null;
    }
    const parsed = new Date(value);
    if (Number.isFinite(parsed.getTime())) return parsed;
  }
  return null;
}

function formatDateLabel(date, options) {
  return date.toLocaleDateString("en-US", { timeZone: "UTC", ...options });
}

function formatRangeShort(start, end) {
  const startDate = parseDateValue(start);
  const endDate = parseDateValue(end);
  if (!startDate || !endDate) {
    const startLabel = formatDate(start);
    const endLabel = formatDate(end);
    if (!startLabel && !endLabel) return "";
    if (startLabel && endLabel) return `${startLabel} – ${endLabel}`;
    return startLabel || endLabel;
  }
  const sameYear = startDate.getUTCFullYear() === endDate.getUTCFullYear();
  const startLabel = formatDateLabel(startDate, {
    month: "short",
    day: "numeric",
    year: sameYear ? undefined : "numeric",
  });
  const endLabel = formatDateLabel(endDate, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
  return `${startLabel} – ${endLabel}`;
}

// ============================================================================
// Arrow IPC Parsing Helper
// ============================================================================

function base64ToUint8(base64) {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function unwrapArrowType(type) {
  let current = type;
  while (DataType.isDictionary(current)) {
    current = current.valueType;
  }
  return current;
}

function arrowDateToMs(value, type) {
  if (typeof value === "bigint") {
    const msBig = type.unit === DateUnit.DAY ? value * 86_400_000n : value;
    return Number(msBig);
  }
  return Number(value);
}

function arrowTimestampToMs(value, type) {
  if (typeof value === "bigint") {
    switch (type.unit) {
      case TimeUnit.SECOND:
        return Number(value * 1_000n);
      case TimeUnit.MILLISECOND:
        return Number(value);
      case TimeUnit.MICROSECOND:
        return Number(value / 1_000n);
      case TimeUnit.NANOSECOND:
        return Number(value / 1_000_000n);
      default:
        return Number(value);
    }
  }
  return Number(value);
}

function decodeArrowValue(value, rawType) {
  if (value === null || value === undefined) return null;
  const type = unwrapArrowType(rawType);
  if (DataType.isDate(type)) {
    const ms = arrowDateToMs(value, type);
    const date = new Date(ms);
    if (!Number.isFinite(date.getTime())) return String(value);
    return date.toISOString().split("T")[0];
  }
  if (DataType.isTimestamp(type)) {
    const ms = arrowTimestampToMs(value, type);
    const date = new Date(ms);
    if (!Number.isFinite(date.getTime())) return String(value);
    const iso = date.toISOString().replace(".000Z", "Z");
    return type.timezone ? iso : iso.slice(0, -1);
  }
  if (DataType.isDecimal(type)) {
    return formatDecimalValue(String(value), type.scale);
  }
  if (typeof value === "bigint") {
    const asNumber = Number(value);
    return Number.isSafeInteger(asNumber) ? asNumber : value.toString();
  }
  if (value instanceof Date) {
    if (!Number.isFinite(value.getTime())) return String(value);
    const iso = value.toISOString();
    return iso.endsWith("T00:00:00.000Z") ? iso.split("T")[0] : iso;
  }
  if (typeof value === "object") return String(value);
  return value;
}

function parseArrowIPC(dataRaw) {
  if (!dataRaw) return null;
  if (typeof dataRaw === "string" && dataRaw.length === 0) return null;
  if (dataRaw.byteLength !== undefined && dataRaw.byteLength === 0) return null;

  let data;
  if (typeof dataRaw === "string") {
    data = base64ToUint8(dataRaw);
  } else if (dataRaw instanceof DataView) {
    data = new Uint8Array(dataRaw.buffer, dataRaw.byteOffset, dataRaw.byteLength);
  } else if (dataRaw instanceof Uint8Array) {
    data = dataRaw;
  } else if (dataRaw instanceof ArrayBuffer) {
    data = new Uint8Array(dataRaw);
  } else {
    console.error("Unknown data type:", dataRaw);
    return null;
  }

  const table = tableFromIPC(data);
  const fields = table.schema.fields;
  const vectors = fields.map((_, index) => table.getChildAt(index));
  const rows = new Array(table.numRows);
  for (let i = 0; i < table.numRows; i++) {
    const row = Object.create(null);
    for (let c = 0; c < fields.length; c++) {
      row[fields[c].name] = decodeArrowValue(vectors[c]?.get(i) ?? null, fields[c].type);
    }
    rows[i] = row;
  }
  return rows;
}

// ============================================================================
// Widget Render
// ============================================================================

function render({ model, el }) {
  // Create static widget structure (no interpolated untrusted values)
  el.innerHTML = `
    <div class="sqlctx-widget">
      <div class="widget-header">
        <div class="filter-scroll">
          <div class="filter-pills"></div>
        </div>
        <div class="controls">
          <div class="select-wrap">
            <select class="metric-select"></select>
          </div>
          <div class="select-wrap">
            <select class="grain-select"></select>
          </div>
        </div>
      </div>
      <div class="widget-layout">
        <div class="metrics-col"></div>
        <div class="dimensions-col">
          <div class="dimensions-grid"></div>
        </div>
      </div>
      <div class="widget-status"></div>
    </div>
  `;

  const filterPillsEl = el.querySelector(".filter-pills");
  const metricsColEl = el.querySelector(".metrics-col");
  const dimensionsGridEl = el.querySelector(".dimensions-grid");
  const metricSelectEl = el.querySelector(".metric-select");
  const grainSelectEl = el.querySelector(".grain-select");
  const statusEl = el.querySelector(".widget-status");
  let activeDimTimeout = null;
  let pendingDimension = null;

  // -------------------------------------------------------------------------
  // State Management
  // -------------------------------------------------------------------------

  function getFilters() {
    return model.get("filters") || {};
  }

  function setFilters(filters) {
    model.set("filters", filters);
    model.save_changes();
  }

  function cancelActiveDimensionClear() {
    if (activeDimTimeout !== null) clearTimeout(activeDimTimeout);
    activeDimTimeout = null;
    pendingDimension = null;
  }

  function finishActiveDimension() {
    const owned = pendingDimension !== null && model.get("active_dimension") === pendingDimension;
    cancelActiveDimensionClear();
    if (owned) {
      model.set("active_dimension", "");
      model.save_changes();
    }
  }

  function clearActiveDimension() {
    cancelActiveDimensionClear();
    model.set("active_dimension", "");
  }

  function toggleFilter(dimKey, value) {
    model.set("active_dimension", dimKey);
    setFilters(toggleFilterValue(getFilters(), dimKey, value));
    // All views have observed the new filters. Only this view owns the pending refresh.
    cancelActiveDimensionClear();
    pendingDimension = dimKey;
    activeDimTimeout = setTimeout(finishActiveDimension, 400);
  }

  function removeFilter(dimKey, value) {
    clearActiveDimension();
    setFilters(removeFilterValue(getFilters(), dimKey, value));
  }

  function setBrush(start, end) {
    if (start && end) {
      clearActiveDimension();
      model.set("brush_selection", [start, end]);
    } else {
      model.set("brush_selection", []);
    }
    model.save_changes();
  }

  function clearBrush() {
    clearActiveDimension();
    model.set("brush_selection", []);
    model.save_changes();
  }

  // -------------------------------------------------------------------------
  // Rendering
  // -------------------------------------------------------------------------

  function renderMetrics() {
    const metricsConfig = model.get("metrics_config") || [];
    const selectedMetric = model.get("selected_metric") || "";
    const dateRange = model.get("date_range") || [];
    const brushSelection = model.get("brush_selection") || [];
    const activeRange =
      brushSelection && brushSelection.length === 2 ? brushSelection : dateRange;
    const metricTotals = model.get("metric_totals") || {};
    const transport = model.get("transport") || "base64";
    const metricSeriesDataRaw =
      transport === "binary"
        ? model.get("metric_series_data_binary")
        : model.get("metric_series_data");

    // Show skeletons while loading
    if (
      !metricSeriesDataRaw ||
      (metricSeriesDataRaw.byteLength !== undefined &&
        metricSeriesDataRaw.byteLength === 0)
    ) {
      mountState(metricsColEl, { kind: "loading", message: "Loading metrics…" });
      return;
    }

    try {
      const rows = parseArrowIPC(metricSeriesDataRaw);
      if (!rows) {
        mountState(metricsColEl, { kind: "error", message: "Failed to parse data" });
        return;
      }

      // Extract and format time values so sparkline labels/brushes receive formatted dates.
      const config = model.get("config") || {};
      const preferredTimeCol = config.time_series_column;
      const timeCol =
        preferredTimeCol ||
        Object.keys(rows[0] || {}).find(
          (k) => k.includes("time") || k.includes("date") || k === "__time"
        );
      // Brush endpoints come from these labels. Preserve sub-day timestamps so
      // the backend does not expand a selection to whole calendar days.
      const subDay = ["hour", "minute", "second"].includes(model.get("time_grain"));
      const formattedSeriesRows = timeCol && !subDay
        ? rows.map((row) => Object.assign(Object.create(null), row, { [timeCol]: formatDate(row[timeCol]) }))
        : rows;

      mountMetricCards(metricsColEl, {
        metrics: metricsConfig,
        totals: { rows: [metricTotals] },
        seriesRows: formattedSeriesRows,
        timeKey: timeCol,
        selectedMetric,
        rangeLabel: activeRange?.length === 2 ? formatRangeShort(activeRange[0], activeRange[1]) : "",
        valueFormat: (key) => ({ format: metricsConfig.find((metric) => metric.key === key)?.format }),
        onSelect: ({ metric }) => {
          model.set("selected_metric", metric);
          model.save_changes();
        },
        onBrush: setBrush,
      });
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      mountState(metricsColEl, { kind: "error", message: `Error: ${message}` });
    }
  }

  function renderDimensions() {
    const dimensionsConfig = model.get("dimensions_config") || [];
    const transport = model.get("transport") || "base64";
    const dimensionData =
      transport === "binary"
        ? model.get("dimension_data_binary") || {}
        : model.get("dimension_data") || {};
    const selectedMetric = model.get("selected_metric") || "";
    const filters = getFilters();

    const results = new Map();
    dimensionsConfig.forEach((dimConfig) => {
      const ipcDataView = dimensionData[dimConfig.key];

      // Show skeleton while loading
      if (
        !ipcDataView ||
        (typeof ipcDataView === "string"
          ? ipcDataView.length === 0
          : ipcDataView.byteLength === 0)
      ) {
        results.set(dimConfig.key, []);
        return;
      }

      try {
        const rows = parseArrowIPC(ipcDataView);
        if (!rows) {
          results.set(dimConfig.key, []);
          return;
        }
        results.set(dimConfig.key, rows);
      } catch {
        results.set(dimConfig.key, []);
      }
    });
    mountDimensionLeaderboards(dimensionsGridEl, dimensionsConfig, {
      metricRef: selectedMetric,
      resultForDimension: (dimension) => ({ rows: results.get(dimension.key) || [] }),
      selectedValuesForDimension: (dimension) => filters[dimension.key] || [],
      interactive: true,
      expandable: true,
      onSelect: ({ dimension, value }) => toggleFilter(dimension, value),
    });
  }

  function renderFilters() {
    const filters = getFilters();
    const brushSelection = model.get("brush_selection") || [];

    mountFilterPills(filterPillsEl, filters, ({ dimension, value }) => removeFilter(dimension, value), {
      emptyLabel: "No filters",
      extraPills: brushSelection.length === 2
        ? [{
            key: "active-date-range",
            dimension: "__date_range",
            dimensionLabel: "Date",
            value: formatRangeShort(brushSelection[0], brushSelection[1]),
            onRemove: clearBrush,
          }]
        : [],
    });
  }

  function renderMetricSelect() {
    const metricsConfig = model.get("metrics_config") || [];
    const selectedMetric = model.get("selected_metric") || "";

    renderSelectOptions(metricSelectEl, metricsConfig, selectedMetric, {
      value: (m) => m.key,
      label: (m) => m.label ?? m.key,
    });
  }

  function renderGrainSelect() {
    const grainOptions = model.get("time_grain_options") || [];
    const selectedGrain = model.get("time_grain") || "";

    if (!grainOptions.length) {
      grainSelectEl.replaceChildren();
      grainSelectEl.disabled = true;
      return;
    }

    grainSelectEl.disabled = false;
    renderSelectOptions(grainSelectEl, grainOptions, selectedGrain, {
      value: (grain) => grain,
      label: (grain) => String(grain).replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()),
    });
  }

  function renderStatus() {
    const status = model.get("status") || "loading";
    const error = model.get("error") || "";

    if (status === "error" && error) {
      statusEl.textContent = `Error: ${error}`;
      statusEl.className = "widget-status error";
    } else if (status === "loading") {
      statusEl.textContent = "Loading...";
      statusEl.className = "widget-status loading";
    } else {
      statusEl.textContent = "";
      statusEl.className = "widget-status";
    }
  }

  function renderAll() {
    renderStatus();
    renderFilters();
    renderMetricSelect();
    renderGrainSelect();
    renderMetrics();
    renderDimensions();
  }

  // -------------------------------------------------------------------------
  // Named Event Handlers & Model Observers (safe across multi-view cleanup)
  // -------------------------------------------------------------------------

  const onMetricSelectChange = (e) => {
    clearActiveDimension();
    model.set("selected_metric", e.target.value);
    model.save_changes();
  };

  const onGrainSelectChange = (e) => {
    model.set("time_grain", e.target.value);
    model.save_changes();
  };

  const onFiltersChange = () => {
    // A newer click in another view can select the same dimension.
    cancelActiveDimensionClear();
    renderFilters();
    renderDimensions(); // Update active states
  };

  const onBrushOrRangeChange = () => {
    renderFilters();
    renderMetrics();
  };

  const onSelectedMetricChange = () => {
    renderMetricSelect();
    renderMetrics();
    renderDimensions();
  };

  metricSelectEl.addEventListener("change", onMetricSelectChange);
  grainSelectEl.addEventListener("change", onGrainSelectChange);

  model.on("change:metric_series_data", renderMetrics);
  model.on("change:metric_series_data_binary", renderMetrics);
  model.on("change:metric_totals", renderMetrics);
  model.on("change:dimension_data", renderDimensions);
  model.on("change:dimension_data_binary", renderDimensions);
  model.on("change:filters", onFiltersChange);
  model.on("change:brush_selection", onBrushOrRangeChange);
  model.on("change:date_range", onBrushOrRangeChange);
  model.on("change:selected_metric", onSelectedMetricChange);
  model.on("change:time_grain", renderGrainSelect);
  model.on("change:status", renderStatus);
  model.on("change:error", renderStatus);
  model.on("change:metrics_config", renderAll);
  model.on("change:dimensions_config", renderAll);
  model.on("change:time_grain_options", renderGrainSelect);

  // Initial render
  renderAll();

  // Cleanup
  return () => {
    finishActiveDimension();
    metricSelectEl.removeEventListener("change", onMetricSelectChange);
    grainSelectEl.removeEventListener("change", onGrainSelectChange);
    model.off("change:metric_series_data", renderMetrics);
    model.off("change:metric_series_data_binary", renderMetrics);
    model.off("change:metric_totals", renderMetrics);
    model.off("change:dimension_data", renderDimensions);
    model.off("change:dimension_data_binary", renderDimensions);
    model.off("change:filters", onFiltersChange);
    model.off("change:brush_selection", onBrushOrRangeChange);
    model.off("change:date_range", onBrushOrRangeChange);
    model.off("change:selected_metric", onSelectedMetricChange);
    model.off("change:time_grain", renderGrainSelect);
    model.off("change:status", renderStatus);
    model.off("change:error", renderStatus);
    model.off("change:metrics_config", renderAll);
    model.off("change:dimensions_config", renderAll);
    model.off("change:time_grain_options", renderGrainSelect);
    unmountContainer(filterPillsEl);
    unmountContainer(metricsColEl);
    unmountContainer(dimensionsGridEl);
  };
}

export default { render };
