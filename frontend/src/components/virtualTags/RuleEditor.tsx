import { AlertTriangle, Eye, Save, X } from "lucide-react";
import { useMemo, useState } from "react";

import { api } from "../../api";
import { currency } from "../../format";
import type { VirtualTagDimension, VirtualTagPreview, VirtualTagRule } from "../../types";
import { Card } from "../Ui";

import { ConditionGroupEditor } from "./ConditionGroupEditor";
import { virtualTagConfigApi } from "./configApi";
import {
  CONFIG_FORMAT,
  CONFIG_SCHEMA_VERSION,
  type ConfigDryRun,
  type RuleDraft,
  type RuleField,
  draftFromRule,
  draftToPayload,
  errorMessage,
  legacyToGroup,
  summarizeConditions,
  validateDraft,
} from "./model";
import { Stat, TagValue, TagValueInput } from "./shared";

type PreviewState = { key: string; match: VirtualTagPreview; impact: ConfigDryRun | null };

export function RuleEditor({
  rule,
  initialTagKey,
  dimensions,
  onSaved,
  onCancel,
}: {
  rule: Partial<VirtualTagRule> | null;
  initialTagKey: string;
  dimensions: VirtualTagDimension[];
  onSaved: (message: string) => void;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useState<RuleDraft>(() => draftFromRule(rule, initialTagKey));
  const [touched, setTouched] = useState<Record<string, boolean>>({});
  const [attempted, setAttempted] = useState(false);
  const [busy, setBusy] = useState<"" | "preview" | "save">("");
  const [error, setError] = useState("");
  const [notes, setNotes] = useState<string[]>([]);
  const [preview, setPreview] = useState<PreviewState | null>(null);

  const issues = useMemo(() => validateDraft(draft, dimensions), [draft, dimensions]);
  const payload = useMemo(() => draftToPayload(draft), [draft]);
  const payloadKey = JSON.stringify(payload);
  const blocked = Object.keys(issues.fields).length > 0 || Object.keys(issues.conditions).length > 0;
  const isNew = !draft.ruleId;
  const stale = preview !== null && preview.key !== payloadKey;
  const impact = preview?.impact?.impact ?? null;

  const dimensionOptions = useMemo(() => {
    const options = dimensions.map((item) => ({
      key: item.key,
      label: `${item.name}${item.status === "inactive" ? " (inactive)" : ""}${item.implicit ? " (discovered)" : ""}`,
    }));
    if (draft.tagKey && !options.some((option) => option.key.toLowerCase() === draft.tagKey.toLowerCase())) {
      options.push({ key: draft.tagKey, label: `${draft.tagKey} (not registered)` });
    }
    return options;
  }, [dimensions, draft.tagKey]);

  function fieldIssue(field: RuleField): string | undefined {
    return attempted || touched[field] ? issues.fields[field] : undefined;
  }

  function update<K extends keyof RuleDraft>(field: K, value: RuleDraft[K]) {
    setDraft((current) => ({ ...current, [field]: value }));
    setTouched((current) => ({ ...current, [field]: true }));
  }

  function convertLegacy() {
    if (!draft.legacy) return;
    const conversion = legacyToGroup(draft.legacy);
    setDraft((current) => ({ ...current, legacy: null, group: conversion.group }));
    setNotes(
      conversion.exact
        ? ["Converted with the same matching behavior. Preview to confirm the matched count before saving.", ...conversion.notes]
        : conversion.notes,
    );
  }

  async function runPreview() {
    setAttempted(true);
    if (blocked) return;
    setBusy("preview");
    setError("");
    try {
      // The dry run resolves effective values with precedence, so it shows
      // what the rule would really change, not just what its conditions match.
      const document = JSON.stringify({
        format: CONFIG_FORMAT,
        schemaVersion: CONFIG_SCHEMA_VERSION,
        rules: [{ ...payload, ruleId: draft.ruleId || `draft-preview-${Date.now()}` }],
      });
      const [match, dryRun] = await Promise.all([
        api.previewVirtualTagRule(payload),
        virtualTagConfigApi
          .dryRun(document, { format: "json", mode: "merge", fileName: "rule-editor-preview.json" })
          .catch(() => null),
      ]);
      setPreview({ key: payloadKey, match, impact: dryRun });
    } catch (reason) {
      setError(errorMessage(reason, "The preview failed."));
    } finally {
      setBusy("");
    }
  }

  async function save() {
    setAttempted(true);
    if (blocked) return;
    setBusy("save");
    setError("");
    try {
      const result = await api.saveVirtualTagRule(payload);
      onSaved(`Rule "${payload.name}" ${result.action === "created" ? "created" : "saved"} (version ${result.version}).`);
    } catch (reason) {
      setError(errorMessage(reason, "The rule could not be saved."));
      setBusy("");
    }
  }

  const showConditionIssues = attempted || touched.conditions;

  return (
    <Card className="integration-form vt-panel vt-editor">
      <div className="section-heading">
        <div>
          <span className="eyebrow">{isNew ? "New rule" : `Version ${rule?.version ?? ""}`}</span>
          <h2>{isNew ? "Create a rule" : `Edit ${rule?.name ?? "rule"}`}</h2>
          <p>Assign or exclude a value for the resources that match. Saving creates a new audited version.</p>
        </div>
        <button type="button" className="icon-button" aria-label="Close the rule editor" onClick={onCancel}>
          <X size={16} />
        </button>
      </div>
      {error && <div className="inline-alert inline-alert--error" role="alert">{error}</div>}

      <div className="form-grid">
        <label className={fieldIssue("name") ? "vt-invalid" : ""}>
          <span>Rule name</span>
          <input value={draft.name} placeholder="EU production servers" onChange={(event) => update("name", event.target.value)} />
          {fieldIssue("name") && <small className="vt-field-error">{fieldIssue("name")}</small>}
        </label>
        <label className={fieldIssue("tagKey") ? "vt-invalid" : ""}>
          <span>Dimension</span>
          <select value={draft.tagKey} onChange={(event) => update("tagKey", event.target.value)}>
            <option value="">Select…</option>
            {dimensionOptions.map((option) => (
              <option key={option.key} value={option.key}>{option.label}</option>
            ))}
          </select>
          {fieldIssue("tagKey") && <small className="vt-field-error">{fieldIssue("tagKey")}</small>}
        </label>
        <label>
          <span>Effect</span>
          <select value={draft.effect} onChange={(event) => update("effect", event.target.value === "exclude" ? "exclude" : "include")}>
            <option value="include">Assign a value</option>
            <option value="exclude">Exclude a rule assignment</option>
          </select>
        </label>
        <label className={fieldIssue("tagValue") ? "vt-invalid" : ""}>
          <span>{draft.effect === "exclude" ? "Only exclude this value (optional)" : "Value"}</span>
          <TagValueInput
            value={draft.tagValue}
            allowedValues={dimensions.find((item) => item.key.toLowerCase() === draft.tagKey.trim().toLowerCase())?.allowedValues}
            placeholder={draft.effect === "exclude" ? "Blank excludes any rule value" : "EU"}
            ariaLabel="Rule value"
            onChange={(value) => update("tagValue", value)}
          />
          {fieldIssue("tagValue") && <small className="vt-field-error">{fieldIssue("tagValue")}</small>}
        </label>
        <label className={fieldIssue("priority") ? "vt-invalid" : ""}>
          <span>Priority</span>
          <input type="number" min="1" max="1000" step="1" value={draft.priority} onChange={(event) => update("priority", event.target.value)} />
          {fieldIssue("priority") ? (
            <small className="vt-field-error">{fieldIssue("priority")}</small>
          ) : (
            <small className="vt-hint">Lower numbers win among this dimension's rules.</small>
          )}
        </label>
        <label>
          <span>Status</span>
          <select value={draft.status} onChange={(event) => update("status", event.target.value === "inactive" ? "inactive" : "active")}>
            <option value="active">Active</option>
            <option value="inactive">Inactive</option>
          </select>
        </label>
        <label>
          <span>Effective from</span>
          <input type="date" value={draft.effectiveFrom} onChange={(event) => update("effectiveFrom", event.target.value)} />
        </label>
        <label className={fieldIssue("effectiveTo") ? "vt-invalid" : ""}>
          <span>Effective to</span>
          <input type="date" value={draft.effectiveTo} onChange={(event) => update("effectiveTo", event.target.value)} />
          {fieldIssue("effectiveTo") && <small className="vt-field-error">{fieldIssue("effectiveTo")}</small>}
        </label>
      </div>

      <div className="vt-editor__conditions">
        <div>
          <h3 className="vt-section-title">Conditions</h3>
          <p className="muted">Resource properties and native tags. Comparisons ignore case; patterns use * and ?.</p>
        </div>
        {draft.legacy ? (
          <div className="inline-alert vt-alert--warning">
            <AlertTriangle size={15} />
            <span>
              Legacy condition format: <strong>{summarizeConditions(draft.legacy)}</strong>. It saves unchanged; convert it to edit the
              conditions here.
            </span>
            <button type="button" className="button button--ghost vt-alert__action" onClick={convertLegacy}>
              Convert
            </button>
          </div>
        ) : (
          <ConditionGroupEditor
            group={draft.group}
            issues={showConditionIssues ? issues.conditions : {}}
            onChange={(group) => {
              setDraft((current) => ({ ...current, group }));
              setTouched((current) => ({ ...current, conditions: true }));
            }}
          />
        )}
        {notes.map((note) => (
          <p key={note} className="vt-hint">{note}</p>
        ))}
        {issues.warnings.map((warning) => (
          <p key={warning} className="vt-hint vt-hint--warning">
            <AlertTriangle size={12} />
            {warning}
          </p>
        ))}
      </div>

      <div className="vt-toolbar vt-toolbar--end vt-editor__actions">
        {attempted && blocked && <span className="vt-field-error">Fix the highlighted fields first.</span>}
        <button type="button" className="button button--ghost" onClick={onCancel} disabled={!!busy}>
          Cancel
        </button>
        <button type="button" className="button button--secondary" onClick={() => void runPreview()} disabled={!!busy}>
          <Eye size={15} />
          {busy === "preview" ? "Previewing…" : "Preview"}
        </button>
        <button type="button" className="button" onClick={() => void save()} disabled={!!busy}>
          <Save size={15} />
          {busy === "save" ? "Saving…" : "Save rule"}
        </button>
      </div>

      {preview && (
        <div className={`vt-preview${stale ? " vt-preview--stale" : ""}`} aria-live="polite">
          {stale && <p className="vt-hint">The rule changed after this preview. Preview again to refresh it.</p>}
          <div className="vt-stats">
            <Stat
              label="Resources matched"
              value={`${preview.match.matchedCount.toLocaleString()} of ${preview.match.totalResources.toLocaleString()}`}
              hint="by the conditions alone"
            />
            <Stat label="Matched monthly cost" value={currency(preview.match.matchedMonthlyCost, "USD")} hint="current ActualCost" />
            <Stat
              label="Effective values that change"
              value={impact ? impact.resourcesChanged.toLocaleString() : "—"}
              hint={impact ? "after overrides, other rules and exclusions" : "impact unavailable"}
            />
          </div>
          {preview.match.sample.length > 0 && (
            <>
              <h4 className="vt-section-title">Matched resources (sample)</h4>
              <div className="report-table-wrap">
                <table>
                  <thead>
                    <tr><th>Resource</th><th>Resource group</th><th>Region</th><th>Monthly cost</th></tr>
                  </thead>
                  <tbody>
                    {preview.match.sample.slice(0, 10).map((item) => (
                      <tr key={item.resourceId}>
                        <td title={item.resourceId}>{item.name}</td>
                        <td>{item.resourceGroup}</td>
                        <td>{item.region}</td>
                        <td>{currency(item.monthlyCost, "USD")}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
          {impact && impact.sample.length > 0 && (
            <>
              <h4 className="vt-section-title">Effective value changes (sample)</h4>
              <div className="report-table-wrap">
                <table>
                  <thead>
                    <tr><th>Resource</th><th>Dimension</th><th>Before</th><th>After</th></tr>
                  </thead>
                  <tbody>
                    {impact.sample.slice(0, 10).map((item) => (
                      <tr key={`${item.resourceId}-${item.tagKey}`}>
                        <td title={item.resourceId}>{item.name || item.resourceId}</td>
                        <td>{item.tagKey}</td>
                        <td><TagValue value={item.before} /></td>
                        <td><TagValue value={item.after} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </div>
      )}
    </Card>
  );
}
