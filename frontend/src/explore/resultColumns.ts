/**
 * explore/resultColumns.ts — column helpers shared by the SQL console's
 * automatic chart and its quick chart. DuckDB type names decide first; value
 * sniffing is the fallback for responses from an older backend without types.
 */
import { compactNumber, currency } from "../format";

export type SqlCell = string | number | boolean | null;

export const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}/;

export function isTimeType(type: string | undefined, name: string, sample: SqlCell): boolean {
  if (type && /^(DATE|TIMESTAMP)/i.test(type)) return true;
  if (type) return false;
  return /date|day|week|month|period/i.test(name) && typeof sample === "string" && ISO_DATE_RE.test(sample);
}

export function isNumericType(type: string | undefined, sample: SqlCell): boolean {
  if (type) return /INT|DOUBLE|FLOAT|DECIMAL|REAL|NUMERIC/i.test(type);
  return typeof sample === "number";
}

/** First non-null value in a column, for type sniffing. */
export function sampleFor(rows: SqlCell[][], index: number): SqlCell {
  return rows.find((row) => row[index] !== null)?.[index] ?? null;
}

/** Column-name heuristic for value formatting; raw SQL carries no format
 *  metadata, so cost-looking names read as dollars and rate-looking names as
 *  percentages. The table always shows the raw value. */
export function formatterFor(name: string): (v: number) => string {
  if (/percent|rate|pct|esr|utili[sz]ation/i.test(name)) return (v) => `${v.toFixed(1)}%`;
  if (/cost|amount|spend|saving|billed|effective|price|charge/i.test(name)) return (v) => currency(v);
  return (v) => compactNumber(v);
}

export function shortDate(value: string): string {
  return ISO_DATE_RE.test(value) ? value.slice(5, 10) : value;
}
