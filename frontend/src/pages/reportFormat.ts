/** Currency formatting shared by the Reports tabs. */
export function money(value: number | null, code: string): string {
  if (value === null) return "Not available";
  // Keep cents for small deltas (<$100) so tight variances stay visible;
  // larger totals keep whole-unit formatting for readability.
  const small = Math.abs(value) < 100;
  return Intl.NumberFormat("en-US", {
    style: "currency",
    currency: code || "USD",
    minimumFractionDigits: small ? 2 : 0,
    maximumFractionDigits: small ? 2 : 0,
  }).format(value);
}
