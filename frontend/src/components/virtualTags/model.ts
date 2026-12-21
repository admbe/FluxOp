import type { VirtualTagCondition, VirtualTagDimension, VirtualTagRule } from "../../types";

/** Pure helpers and API types for the virtual-tag editor. The backend
 *  (api/virtual_tags.py, api/virtual_tags_config.py) stays authoritative;
 *  validation here only mirrors it so problems show inline before a save. */

export type ConditionGroup = {
  combinator: "and" | "or";
  conditions: VirtualTagCondition[];
  groups: ConditionGroup[];
};

export type ImportMode = "merge" | "replace";
export type ConfigSection = "dimensions" | "rules" | "overrides";
export type ExportFormat = "json" | "xlsx" | "csv";

export const CONFIG_FORMAT = "flux.virtual-tags.config";
export const CONFIG_SCHEMA_VERSION = 1;
export const CONFIG_SECTIONS: ConfigSection[] = ["dimensions", "rules", "overrides"];

export const CONDITION_FIELDS: { id: string; label: string; note?: string }[] = [
  { id: "subscriptionId", label: "Subscription ID" },
  { id: "subscriptionName", label: "Subscription name", note: "The match count preview does not load subscription names; the effective impact and reports do." },
  { id: "resourceGroup", label: "Resource group" },
  { id: "resourceType", label: "Resource type" },
  { id: "region", label: "Region" },
  { id: "name", label: "Resource name" },
  { id: "nativeTag", label: "Native tag" },
  { id: "serviceName", label: "Service name", note: "Only charge-level showback exposes service name; inventory previews never match it." },
  { id: "meterCategory", label: "Meter category", note: "Matches only where the evaluated source exposes meter category." },
  { id: "billingScope", label: "Billing scope", note: "Matches only where the evaluated source exposes billing scope." },
];

export const CONDITION_OPERATORS: { id: string; label: string }[] = [
  { id: "equals", label: "equals" },
  { id: "not_equals", label: "does not equal" },
  { id: "contains", label: "contains" },
  { id: "starts_with", label: "starts with" },
  { id: "matches", label: "matches pattern" },
  { id: "in", label: "is one of" },
  { id: "exists", label: "exists" },
  { id: "not_exists", label: "does not exist" },
];

const VALUELESS_OPERATORS = new Set(["exists", "not_exists"]);

/** Same character set as the backend's [\w.:/@-]{1,120}. */
export const TAG_KEY_PATTERN = new RegExp("^[\\p{L}\\p{N}_.:/@-]{1,120}$", "u");

export function isValueless(operator: string): boolean {
  return VALUELESS_OPERATORS.has(operator);
}

export function fieldLabel(field: string): string {
  return CONDITION_FIELDS.find((item) => item.id === field)?.label ?? field;
}

export function emptyCondition(): VirtualTagCondition {
  return { field: "resourceGroup", operator: "equals", value: "" };
}

export function emptyGroup(): ConditionGroup {
  return { combinator: "and", conditions: [emptyCondition()], groups: [] };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

export function isGeneralized(conditions: unknown): boolean {
  return isRecord(conditions) && ("combinator" in conditions || "conditions" in conditions || "groups" in conditions);
}

export function toGroup(raw: unknown): ConditionGroup {
  const value = isRecord(raw) ? raw : {};
  return {
    combinator: String(value.combinator ?? "and").toLowerCase() === "or" ? "or" : "and",
    conditions: Array.isArray(value.conditions)
      ? value.conditions.filter(isRecord).map((item) => ({ ...item }) as VirtualTagCondition)
      : [],
    groups: Array.isArray(value.groups) ? value.groups.filter(isRecord).map((item) => toGroup(item)) : [],
  };
}

const LEGACY_LIST_FIELDS: Record<string, string> = {
  subscriptionIds: "subscriptionId",
  resourceGroups: "resourceGroup",
  resourceTypes: "resourceType",
  regions: "region",
};

/** Legacy condition keys -> one AND group with the same matching behavior. */
export function legacyToGroup(conditions: Record<string, unknown>): { group: ConditionGroup; exact: boolean; notes: string[] } {
  const group: ConditionGroup = { combinator: "and", conditions: [], groups: [] };
  const notes: string[] = [];
  let exact = true;
  const list = (value: unknown) => (Array.isArray(value) ? value.map((item) => String(item ?? "")) : []);
  for (const [key, value] of Object.entries(conditions)) {
    if (key in LEGACY_LIST_FIELDS || key === "nameContains" || key === "namePatterns") {
      const values = list(value);
      if (!values.length) {
        notes.push(`${key} was empty and constrained nothing, so it was dropped.`);
        continue;
      }
      if (key in LEGACY_LIST_FIELDS) group.conditions.push({ field: LEGACY_LIST_FIELDS[key], operator: "in", values });
      else group.conditions.push({ field: "name", operator: key === "nameContains" ? "contains" : "matches", values });
    } else if (key === "tagEquals" && isRecord(value)) {
      for (const [tag, allowed] of Object.entries(value)) {
        group.conditions.push({ field: "nativeTag", key: tag, operator: "in", values: list(allowed) });
      }
    } else if (key === "tagExists") {
      for (const tag of list(value)) group.conditions.push({ field: "nativeTag", key: tag, operator: "exists" });
    } else {
      exact = false;
      notes.push(`The legacy key ${key} is not supported and could not be converted.`);
    }
  }
  if (!group.conditions.length) {
    exact = false;
    notes.push("No constraints remain. An empty group matches nothing, while the legacy rule matched every resource.");
    group.conditions.push(emptyCondition());
  }
  return { group, exact, notes };
}

/** A dimension's default value is an ordinary rule of this shape: it
 *  assigns a value wherever the native tag is absent, at the lowest
 *  precedence. No evaluation change is involved. */
export function defaultRuleConditions(key: string): ConditionGroup {
  return { combinator: "and", conditions: [{ field: "nativeTag", key, operator: "not_exists" }], groups: [] };
}

export function isDefaultRule(rule: Pick<VirtualTagRule, "tagKey" | "effect" | "conditions">): boolean {
  if (rule.effect === "exclude" || !isGeneralized(rule.conditions)) return false;
  const group = toGroup(rule.conditions);
  if (group.groups.length || group.conditions.length !== 1) return false;
  const [condition] = group.conditions;
  return (
    condition.field === "nativeTag" &&
    condition.operator === "not_exists" &&
    (condition.key ?? "").trim().toLowerCase() === rule.tagKey.trim().toLowerCase()
  );
}

/** Evaluation order within a dimension: lowest priority first; among equal
 *  priorities the engine lets the highest ruleId win, so it is listed first. */
export function evaluationOrder(rules: VirtualTagRule[]): VirtualTagRule[] {
  return [...rules].sort(
    (left, right) => left.priority - right.priority || (left.ruleId < right.ruleId ? 1 : left.ruleId > right.ruleId ? -1 : 0),
  );
}

export function effectiveWindow(rule: Pick<VirtualTagRule, "effectiveFrom" | "effectiveTo">): string {
  if (!rule.effectiveFrom && !rule.effectiveTo) return "Always";
  return `${rule.effectiveFrom ?? "…"} → ${rule.effectiveTo ?? "…"}`;
}

const OPERATOR_TEXT: Record<string, string> = {
  equals: "=",
  not_equals: "≠",
  contains: "contains",
  starts_with: "starts with",
  matches: "matches",
  in: "in",
  exists: "exists",
  not_exists: "does not exist",
};

function conditionText(condition: VirtualTagCondition): string {
  const subject = condition.field === "nativeTag" ? `tag ${condition.key ?? ""}` : fieldLabel(condition.field).toLowerCase();
  const operator = OPERATOR_TEXT[condition.operator] ?? condition.operator;
  if (isValueless(condition.operator)) return `${subject} ${operator}`;
  const values = Array.isArray(condition.values) ? `[${condition.values.join(", ")}]` : `"${condition.value ?? ""}"`;
  return `${subject} ${operator} ${values}`;
}

export function groupText(group: ConditionGroup): string {
  const parts = [...group.conditions.map(conditionText), ...group.groups.map((child) => `(${groupText(child)})`)];
  return parts.length ? parts.join(group.combinator === "or" ? " OR " : " AND ") : "(empty group)";
}

export function summarizeConditions(conditions: unknown): string {
  if (isGeneralized(conditions)) return groupText(toGroup(conditions));
  if (!isRecord(conditions)) return "";
  return Object.entries(conditions)
    .map(([key, value]) => {
      if (isRecord(value)) {
        return `${key} ${Object.entries(value)
          .map(([tag, items]) => `${tag} in [${Array.isArray(items) ? items.join(", ") : String(items)}]`)
          .join("; ")}`;
      }
      return `${key} ${Array.isArray(value) ? `[${value.join(", ")}]` : String(value)}`;
    })
    .join("; ");
}

export type RuleDraft = {
  ruleId: string;
  name: string;
  tagKey: string;
  tagValue: string;
  effect: "include" | "exclude";
  priority: string;
  status: "active" | "inactive";
  effectiveFrom: string;
  effectiveTo: string;
  group: ConditionGroup;
  /** Conditions in the legacy key format, kept verbatim until converted. */
  legacy: Record<string, unknown> | null;
};

export type RuleField = "name" | "tagKey" | "tagValue" | "priority" | "effectiveTo";

export type RuleIssues = {
  fields: Partial<Record<RuleField, string>>;
  /** Keyed by condition path: root, root.c0, root.g1.c2 ... */
  conditions: Record<string, string>;
  warnings: string[];
};

export function draftFromRule(rule: Partial<VirtualTagRule> | null, tagKey: string): RuleDraft {
  const conditions = rule?.conditions;
  const generalized = isGeneralized(conditions);
  const legacy = !generalized && isRecord(conditions) && Object.keys(conditions).length ? conditions : null;
  return {
    ruleId: rule?.ruleId ?? "",
    name: rule?.name ?? "",
    tagKey: rule?.tagKey ?? tagKey,
    tagValue: rule?.tagValue ?? "",
    effect: rule?.effect === "exclude" ? "exclude" : "include",
    priority: String(rule?.priority ?? 100),
    status: rule?.status === "inactive" ? "inactive" : "active",
    effectiveFrom: rule?.effectiveFrom ?? "",
    effectiveTo: rule?.effectiveTo ?? "",
    group: generalized ? toGroup(conditions) : emptyGroup(),
    legacy,
  };
}

export function draftToPayload(draft: RuleDraft): Partial<VirtualTagRule> {
  return {
    ...(draft.ruleId ? { ruleId: draft.ruleId } : {}),
    name: draft.name.trim(),
    tagKey: draft.tagKey.trim(),
    tagValue: draft.tagValue.trim(),
    effect: draft.effect,
    priority: Number(draft.priority),
    status: draft.status,
    effectiveFrom: draft.effectiveFrom || null,
    effectiveTo: draft.effectiveTo || null,
    conditions: (draft.legacy ?? draft.group) as VirtualTagRule["conditions"],
  };
}

function validateGroup(group: ConditionGroup, path: string, issues: Record<string, string>, warnings: string[]) {
  if (!group.conditions.length && !group.groups.length) {
    issues[path] = "An empty group never matches. Add a condition or remove the group.";
  }
  group.conditions.forEach((condition, index) => {
    const key = `${path}.c${index}`;
    if (condition.field === "nativeTag" && !(condition.key ?? "").trim()) {
      issues[key] = "Enter the native tag key.";
      return;
    }
    if (isValueless(condition.operator)) return;
    const values = Array.isArray(condition.values) ? condition.values : [condition.value ?? ""];
    if (!values.some((value) => String(value).trim())) {
      issues[key] = Array.isArray(condition.values) ? "List at least one value." : "Enter a value.";
    } else if (condition.operator === "matches" && values.every((value) => !/[*?[]/.test(String(value)))) {
      warnings.push(`"${values[0]}" has no wildcard, so "matches pattern" behaves like "equals".`);
    }
  });
  group.groups.forEach((child, index) => validateGroup(child, `${path}.g${index}`, issues, warnings));
}

export function validateDraft(draft: RuleDraft, dimensions: VirtualTagDimension[]): RuleIssues {
  const fields: RuleIssues["fields"] = {};
  const conditions: Record<string, string> = {};
  const warnings: string[] = [];
  if (!draft.name.trim()) fields.name = "Give the rule a name.";
  const key = draft.tagKey.trim();
  if (!key) fields.tagKey = "Choose a dimension.";
  else if (!TAG_KEY_PATTERN.test(key)) fields.tagKey = "Use 1–120 letters, digits or _ . : / @ -.";
  if (draft.effect === "include" && !draft.tagValue.trim()) fields.tagValue = "An assignment needs a value.";
  const priority = Number(draft.priority);
  if (!draft.priority.trim() || !Number.isInteger(priority) || priority < 1 || priority > 1000) {
    fields.priority = "Use a whole number from 1 to 1000.";
  }
  if (draft.effectiveFrom && draft.effectiveTo && draft.effectiveFrom > draft.effectiveTo) {
    fields.effectiveTo = "The end date is before the start date.";
  }
  if (!draft.legacy) validateGroup(draft.group, "root", conditions, warnings);
  const dimension = dimensions.find((item) => item.key.toLowerCase() === key.toLowerCase());
  if (key && !dimension) warnings.push(`${key} is not a registered dimension; it will appear as a discovered one.`);
  if (dimension?.status === "inactive") warnings.push("This dimension is inactive, so reports do not offer it.");
  const allowed = dimension?.allowedValues ?? null;
  if (allowed && draft.tagValue.trim() && !allowed.some((member) => member.toLowerCase() === draft.tagValue.trim().toLowerCase())) {
    fields.tagValue = `Not in ${dimension?.name ?? key}'s allowed values — pick one or clear the list on the dimension.`;
  }
  return { fields, conditions, warnings: [...new Set(warnings)] };
}

export function errorMessage(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

export function detectFormat(fileName: string): string {
  const match = /\.([a-z0-9]+)$/i.exec(fileName);
  return match ? match[1].toLowerCase() : "";
}

export function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(0)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

const SECTION_NOUNS: Record<ConfigSection, string> = { dimensions: "dimension", rules: "rule", overrides: "override" };

export function summaryText(summary: Partial<Record<ConfigSection, SectionCounts>>): string {
  const parts: string[] = [];
  for (const section of CONFIG_SECTIONS) {
    const counts = summary[section];
    if (!counts) continue;
    const bits = [
      counts.added ? `${counts.added} added` : "",
      counts.changed ? `${counts.changed} changed` : "",
      counts.removed ? `${counts.removed} removed` : "",
    ].filter(Boolean);
    if (bits.length) parts.push(`${SECTION_NOUNS[section]}s: ${bits.join(", ")}`);
  }
  return parts.join(" · ") || "no changes";
}

// ---- configuration transfer API shapes (api/virtual_tags_config.py) ----

export type ConfigProblem = { section: string; location: string; field: string; message: string };
export type SectionCounts = { added: number; changed: number; removed: number; unchanged: number };
export type DimensionItem = { key: string; name: string; description: string; status: string; position: number; allowedValues?: string[] | null };
export type RuleItem = {
  ruleId: string | null;
  name: string;
  tagKey: string;
  tagValue: string;
  effect: string;
  priority: number;
  status: string;
  effectiveFrom: string | null;
  effectiveTo: string | null;
  conditions: Record<string, unknown>;
};
export type OverrideItem = { resourceId: string; tagKey: string; tagValue: string; source: string; note: string };

export type DiffEntry<T> = {
  id: string | null;
  label: string;
  before: T | null;
  after: T | null;
  fields: string[];
  matchedBefore?: number | null;
  matchedAfter?: number | null;
};

export type SectionDiff<T> = {
  added: DiffEntry<T>[];
  changed: DiffEntry<T>[];
  removed: DiffEntry<T>[];
  counts: SectionCounts;
  truncated: boolean;
};

export type EffectiveValue = { value: string; source: string } | null;

export type ConfigImpact = {
  inventoryAvailable: boolean;
  inventoryResources: number;
  resourcesChanged: number;
  changedMonthlyCost: number;
  /** Changed resources with no cost data, left out of changedMonthlyCost. */
  changedWithoutCost?: number;
  overridesOutsideInventory: number;
  byDimension: { tagKey: string; resources: number; gained: number; lost: number; valueChanged: number }[];
  sample: { resourceId: string; name: string; resourceGroup: string; tagKey: string; before: EffectiveValue; after: EffectiveValue }[];
};

export type ConfigDryRun = {
  valid: boolean;
  hasChanges: boolean;
  format: string;
  mode: ImportMode;
  sourceName: string;
  sections: ConfigSection[];
  summary: Partial<Record<ConfigSection, SectionCounts>>;
  diff: { dimensions?: SectionDiff<DimensionItem>; rules?: SectionDiff<RuleItem>; overrides?: SectionDiff<OverrideItem> };
  impact: ConfigImpact | null;
  baseFingerprint: string | null;
  planFingerprint: string | null;
  errors: ConfigProblem[];
  warnings: ConfigProblem[];
  errorCount: number;
  warningCount: number;
};

export type ApplyResult = {
  applied: boolean;
  changeSetId: string | null;
  summary: Partial<Record<ConfigSection, SectionCounts>>;
  actor: string;
  appliedAt: string;
};

export type ChangeSet = {
  changeSetId: string;
  kind: string;
  status: string;
  sourceName: string;
  sourceFormat: string;
  mode: string;
  summary: Partial<Record<ConfigSection, SectionCounts>>;
  actor: string;
  createdAt: string | null;
  rollbackOf: string;
  rolledBackBy: string;
  rolledBackAt: string | null;
};

export type RollbackResult = {
  changeSetId: string;
  dryRun: boolean;
  total: number;
  restorable: number;
  conflictCount: number;
  conflicts: { entity: string; label: string }[];
  restored?: number;
  rollbackChangeSetId?: string | null;
};

export type OverrideRow = OverrideItem & {
  updatedBy: string;
  updatedAt: string | null;
  resourceName: string;
  resourceGroup: string;
  inInventory: boolean | null;
};

export type OverridePage = { items: OverrideRow[]; total: number; limit: number; offset: number };
