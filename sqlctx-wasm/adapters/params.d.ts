export type ParamType = "string" | "number" | "date" | "yesno" | "unquoted";

export interface InterpolateParamsOptions {
  /** Target SQL dialect for string literal escaping (e.g. "snowflake", "bigquery", "clickhouse"). */
  dialect?: string;
}

export function interpolateParams(
  sql: string,
  params?: Record<string, unknown>,
  paramTypes?: Record<string, ParamType>,
  options?: InterpolateParamsOptions,
): string;
