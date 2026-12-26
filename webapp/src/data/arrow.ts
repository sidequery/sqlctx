import { DataType, tableFromIPC } from "apache-arrow";
import type { ResultRow } from "./types";

const MAX_SAFE_BIGINT = BigInt(Number.MAX_SAFE_INTEGER);
const MIN_SAFE_BIGINT = BigInt(Number.MIN_SAFE_INTEGER);

function formatDecimalString(unscaledStr: string, scale: number): number | string {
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
    // Fall through to exact string formatting.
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

function unwrapType(type: DataType): DataType {
  let current = type;
  while (DataType.isDictionary(current)) {
    current = current.valueType;
  }
  return current;
}

function normalize(value: unknown, rawType: DataType): string | number | boolean | null {
  if (value === null || value === undefined) return null;
  const type = unwrapType(rawType);
  // Arrow JS exposes dates/timestamps as epoch milliseconds and decimals as unscaled
  // integers. Recover their logical values from the schema, matching the JSON transport.
  if (DataType.isDate(type)) {
    const date = new Date(Number(value));
    if (!Number.isFinite(date.getTime())) return String(value);
    return date.toISOString().split("T")[0];
  }
  if (DataType.isTimestamp(type)) {
    const date = new Date(Number(value));
    if (!Number.isFinite(date.getTime())) return String(value);
    const iso = date.toISOString().replace(".000Z", "Z");
    return type.timezone ? iso : iso.slice(0, -1);
  }
  if (DataType.isDecimal(type)) {
    return formatDecimalString(String(value), type.scale);
  }
  if (typeof value === "bigint") {
    const asNumber = Number(value);
    return Number.isSafeInteger(asNumber) ? asNumber : value.toString();
  }
  if (value instanceof Date) {
    if (!Number.isFinite(value.getTime())) return String(value);
    // Date-only columns (grain buckets) read better as ISO dates.
    const iso = value.toISOString();
    return iso.endsWith("T00:00:00.000Z") ? iso.split("T")[0] : iso;
  }
  if (typeof value === "object") return String(value);
  return value as string | number | boolean;
}

/** Decode an Arrow IPC stream (the body of POST /query?format=arrow) into plain rows. */
export function decodeArrow(bytes: Uint8Array): { columns: string[]; rows: ResultRow[] } {
  const table = tableFromIPC(bytes);
  const fields = table.schema.fields;
  const columns = fields.map((field) => field.name);
  const vectors = fields.map((_, index) => table.getChildAt(index));
  const rows: ResultRow[] = new Array(table.numRows);
  for (let i = 0; i < table.numRows; i++) {
    const row: ResultRow = Object.create(null);
    for (let col = 0; col < fields.length; col++) {
      row[columns[col]] = normalize(vectors[col]?.get(i) ?? null, fields[col].type);
    }
    rows[i] = row;
  }
  return { columns, rows };
}
