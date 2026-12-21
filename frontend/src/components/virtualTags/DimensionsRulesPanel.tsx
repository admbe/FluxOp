import { AlertTriangle, ArrowDown, ArrowUp, Copy, Pencil, Plus, Save, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../../api";
import { relativeTime } from "../../format";
import type { VirtualTagDimension, VirtualTagRule } from "../../types";
import { Card } from "../Ui";

import { RuleEditor } from "./RuleEditor";
import { virtualTagConfigApi } from "./configApi";
import {
  TAG_KEY_PATTERN,
  defaultRuleConditions,
  effectiveWindow,
  errorMessage,
  evaluationOrder,
  isDefaultRule,
  summarizeConditions,
} from "./model";

type DimensionForm = {
  mode: "new" | "edit";
  key: string;
  name: string;
  description: string;
  status: "active" | "inactive";
  defaultValue: string;
  allowedValues: string[];
};

type EditorState = { id: number; rule: Partial<VirtualTagRule> | null };

const sameKey = (left: string, right: string) => left.trim().toLowerCase() === right.trim().toLowerCase();

export function DimensionsRulesPanel({
  dimensions,
  rules,
  onChanged,
}: {
  dimensions: VirtualTagDimension[];
  rules: VirtualTagRule[];
  onChanged: (message?: string) => Promise<void>;
}) {
  const [selectedKey, setSelectedKey] = useState(dimensions[0]?.key ?? "");
  const [form, setForm] = useState<DimensionForm | null>(null);
  const [formTouched, setFormTouched] = useState(false);
  const [editor, setEditor] = useState<EditorState | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const editorRef = useRef<HTMLDivElement>(null);

  const selected = dimensions.find((item) => sameKey(item.key, selectedKey)) ?? dimensions[0] ?? null;
  const selectedDimensionKey = selected?.key ?? "";
  const explicit = dimensions.filter((item) => !item.implicit);

  const counts = useMemo(() => {
    const map = new Map<string, { active: number; total: number }>();
    for (const rule of rules) {
      const key = rule.tagKey.trim().toLowerCase();
      const entry = map.get(key) ?? { active: 0, total: 0 };
      entry.total += 1;
      if (rule.status === "active") entry.active += 1;
      map.set(key, entry);
    }
    return map;
  }, [rules]);

  const dimensionRules = useMemo(
    () => evaluationOrder(rules.filter((rule) => selectedDimensionKey && sameKey(rule.tagKey, selectedDimensionKey))),
    [rules, selectedDimensionKey],
  );
  const defaults = dimensionRules.filter((rule) => isDefaultRule(rule));
  const defaultRule = defaults.find((rule) => rule.status === "active") ?? null;
  const assignmentPriorities = new Map<number, number>();
  for (const rule of dimensionRules) {
    if (rule.status === "active" && rule.effect !== "exclude") {
      assignmentPriorities.set(rule.priority, (assignmentPriorities.get(rule.priority) ?? 0) + 1);
    }
  }
  const defaultNotLast =
    !!defaultRule &&
    dimensionRules.some(
      (rule) => rule !== defaultRule && rule.status === "active" && rule.effect !== "exclude" && rule.priority > defaultRule.priority,
    );

  useEffect(() => {
    if (editor) editorRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [editor]);

  async function run(action: () => Promise<unknown>, message: string): Promise<boolean> {
    setBusy(true);
    setError("");
    try {
      await action();
      await onChanged(message);
      return true;
    } catch (reason) {
      setError(errorMessage(reason, "The change could not be saved."));
      return false;
    } finally {
      setBusy(false);
    }
  }

  function moveDimension(index: number, delta: number) {
    const keys = explicit.map((item) => item.key);
    const target = index + delta;
    if (index < 0 || target < 0 || target >= keys.length) return;
    [keys[index], keys[target]] = [keys[target], keys[index]];
    void run(() => virtualTagConfigApi.reorderDimensions(keys), "Dimension order saved.");
  }

  function moveRule(index: number, delta: number) {
    const key = selectedDimensionKey;
    const ids = dimensionRules.map((rule) => rule.ruleId);
    const target = index + delta;
    if (!key || target < 0 || target >= ids.length) return;
    [ids[index], ids[target]] = [ids[target], ids[index]];
    void run(() => virtualTagConfigApi.reorderRules(key, ids), "Rule order saved; priorities were renumbered to match.");
  }

  function openNewDimension(key = "") {
    setForm({ mode: "new", key, name: key, description: "", status: "active", defaultValue: "", allowedValues: [] });
    setFormTouched(false);
  }

  function openEditDimension() {
    if (!selected) return;
    setForm({
      mode: "edit",
      key: selected.key,
      name: selected.name,
      description: selected.description,
      status: selected.status,
      defaultValue: defaultRule?.tagValue ?? "",
      allowedValues: [...(selected.allowedValues ?? [])],
    });
    setFormTouched(false);
  }

  const formIssues: Partial<Record<"key", string>> = {};
  if (form) {
    const key = form.key.trim();
    if (!key) formIssues.key = "Enter a key.";
    else if (!TAG_KEY_PATTERN.test(key)) formIssues.key = "Use 1–120 letters, digits or _ . : / @ -.";
    else if (form.mode === "new" && explicit.some((item) => sameKey(item.key, key))) formIssues.key = "A dimension with this key already exists.";
  }

  async function saveDimension() {
    if (!form) return;
    setFormTouched(true);
    if (formIssues.key) return;
    const key = form.key.trim();
    const name = form.name.trim() || key;
    const value = form.defaultValue.trim();
    const allowedValues = form.allowedValues.map((entry) => entry.trim()).filter(Boolean);
    if (value && allowedValues.length && !allowedValues.some((member) => member.toLowerCase() === value.toLowerCase())) {
      setError("Default value " + JSON.stringify(value) + " is not in the allowed values — add it to the list or clear it.");
      return;
    }
    const existingDefaults = rules.filter((rule) => sameKey(rule.tagKey, key) && isDefaultRule(rule));
    const existing = existingDefaults.find((rule) => rule.status === "active") ?? existingDefaults[0];
    const ok = await run(async () => {
      await api.saveVirtualTagDimension({ key, name, description: form.description, status: form.status, allowedValues });
      if (value && (!existing || existing.tagValue !== value || existing.status !== "active")) {
        await api.saveVirtualTagRule({
          ...(existing ? { ruleId: existing.ruleId } : {}),
          name: existing?.name ?? "Default " + name,
          tagKey: existing?.tagKey ?? key,
          tagValue: value,
          effect: "include",
          priority: existing?.priority ?? 1000,
          status: "active",
          effectiveFrom: existing?.effectiveFrom ?? null,
          effectiveTo: existing?.effectiveTo ?? null,
          conditions: existing?.conditions ?? defaultRuleConditions(key),
        });
      } else if (!value && existing?.status === "active") {
        await api.setVirtualTagRuleStatus(existing.ruleId, "inactive");
      }
    }, form.mode === "new" ? `Dimension ${name} created.` : `Dimension ${name} saved.`);
    if (ok) {
      setSelectedKey(key);
      setForm(null);
    }
  }

  const keyIssue = formTouched || form?.key ? formIssues.key : undefined;

  return (
    <div className="vt-card-stack">
      {error && <div className="inline-alert inline-alert--error" role="alert">{error}</div>}
      <div className="vt-layout">
        <Card className="vt-panel">
          <div className="vt-toolbar">
            <div>
              <h3 className="vt-panel__title">Dimensions</h3>
              <p className="muted">Reports list them in this order.</p>
            </div>
            <span className="vt-spacer" />
            <button type="button" className="button button--ghost" onClick={() => openNewDimension()} disabled={busy}>
              <Plus size={15} />New
            </button>
          </div>
          {dimensions.length === 0 ? (
            <p className="muted vt-empty">No dimensions yet. Create one, such as BusinessRegion or CostCenter, to start classifying resources.</p>
          ) : (
            <ul className="vt-dim-list">
              {dimensions.map((item) => {
                const explicitIndex = explicit.indexOf(item);
                const count = counts.get(item.key.toLowerCase()) ?? { active: 0, total: 0 };
                const active = !!selected && sameKey(selected.key, item.key);
                return (
                  <li key={item.key}>
                    <button
                      type="button"
                      className={`vt-dim${active ? " vt-dim--active" : ""}`}
                      aria-pressed={active}
                      onClick={() => {
                        setSelectedKey(item.key);
                        setForm(null);
                      }}
                    >
                      <span className="vt-dim__name">
                        {item.name}
                        {item.status === "inactive" && <span className="pill vt-pill--muted">inactive</span>}
                        {item.implicit && <span className="pill vt-pill--warning">discovered</span>}
                      </span>
                      <span className="vt-dim__meta">
                        {item.key} · {count.active} of {count.total} rules active
                      </span>
                    </button>
                    {!item.implicit && (
                      <span className="vt-order">
                        <button type="button" className="icon-button" aria-label={`Move ${item.name} up`} disabled={busy || explicitIndex <= 0} onClick={() => moveDimension(explicitIndex, -1)}>
                          <ArrowUp size={14} />
                        </button>
                        <button
                          type="button"
                          className="icon-button"
                          aria-label={`Move ${item.name} down`}
                          disabled={busy || explicitIndex === explicit.length - 1}
                          onClick={() => moveDimension(explicitIndex, 1)}
                        >
                          <ArrowDown size={14} />
                        </button>
                      </span>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </Card>

        <Card className="vt-panel integration-form">
          {form ? (
            <>
              <div className="section-heading">
                <div>
                  <span className="eyebrow">{form.mode === "new" ? "New dimension" : "Edit dimension"}</span>
                  <h2>{form.mode === "new" ? "Create a dimension" : form.name || form.key}</h2>
                  <p>A dimension is a business axis for reports and allocation.</p>
                </div>
                <button type="button" className="icon-button" aria-label="Close the dimension form" onClick={() => setForm(null)}>
                  <X size={16} />
                </button>
              </div>
              <div className="form-grid">
                <label className={keyIssue ? "vt-invalid" : ""}>
                  <span>Key</span>
                  <input value={form.key} disabled={form.mode === "edit"} placeholder="BusinessRegion" onChange={(event) => setForm({ ...form, key: event.target.value })} />
                  {keyIssue ? (
                    <small className="vt-field-error">{keyIssue}</small>
                  ) : (
                    form.mode === "new" && <small className="vt-hint">The tag key rules and reports use. It cannot be renamed later.</small>
                  )}
                </label>
                <label>
                  <span>Name</span>
                  <input value={form.name} placeholder="Business region" onChange={(event) => setForm({ ...form, name: event.target.value })} />
                </label>
                <label className="full">
                  <span>Description</span>
                  <input value={form.description} onChange={(event) => setForm({ ...form, description: event.target.value })} />
                </label>
                {form.mode === "edit" && (
                  <label>
                    <span>Status</span>
                    <select value={form.status} onChange={(event) => setForm({ ...form, status: event.target.value === "inactive" ? "inactive" : "active" })}>
                      <option value="active">Active</option>
                      <option value="inactive">Inactive</option>
                    </select>
                  </label>
                )}
                <label className={form.mode === "edit" ? "" : "full"}>
                  <span>Default value</span>
                  <input value={form.defaultValue} placeholder="Unassigned" onChange={(event) => setForm({ ...form, defaultValue: event.target.value })} />
                  <small className="vt-hint">
                    Used when no override or other rule assigns a value and the resource has no native tag with this key. Saved as a
                    priority 1000 rule; leave blank for none. When the dimension has allowed values, the default must be one of them.
                  </small>
                </label>
                <label className="full">
                  <span>Allowed values <span className="vt-hint">(optional — blank means any value; one per line or comma-separated)</span></span>
                  <textarea
                    value={(form.allowedValues ?? []).join("\n")}
                    placeholder="EU, US, APAC"
                    rows={3}
                    onChange={(event) => setForm({ ...form, allowedValues: event.target.value.split(/[,;\n]+/).map((entry) => entry.trim()).filter(Boolean) })}
                  />
                  <small className="vt-hint">
                    A closed vocabulary for this dimension. Rules and overrides for it are then restricted to these values —
                    a save with any other value is refused with the value named.
                  </small>
                </label>
              </div>
              <div className="vt-toolbar vt-toolbar--end vt-form-actions">
                <button type="button" className="button button--ghost" onClick={() => setForm(null)} disabled={busy}>
                  Cancel
                </button>
                <button type="button" className="button" onClick={() => void saveDimension()} disabled={busy}>
                  <Save size={15} />
                  {busy ? "Saving…" : "Save dimension"}
                </button>
              </div>
            </>
          ) : selected ? (
            <>
              <div className="section-heading">
                <div>
                  <span className="eyebrow">{selected.implicit ? "Discovered dimension" : "Dimension"}</span>
                  <h2>
                    {selected.name} {selected.status === "inactive" && <span className="pill vt-pill--muted">inactive</span>}
                  </h2>
                  <p>
                    {selected.description || "No description."} <span className="vt-mono">{selected.key}</span>
                  </p>
                  <p className="muted">
                    Default value: {defaultRule ? <strong>{defaultRule.tagValue}</strong> : "none"}
                    {" · "}
                    {selected.implicit
                      ? "Referenced by rules or overrides but not registered."
                      : `version ${selected.version}, updated ${relativeTime(selected.updatedAt)}${selected.updatedBy ? ` by ${selected.updatedBy}` : ""}`}
                  </p>
                </div>
                <div className="vt-toolbar">
                  {selected.implicit ? (
                    <button type="button" className="button button--ghost" onClick={() => openNewDimension(selected.key)} disabled={busy}>
                      <Plus size={14} />Register
                    </button>
                  ) : (
                    <>
                      <button type="button" className="button button--ghost" onClick={openEditDimension} disabled={busy}>
                        <Pencil size={14} />Edit
                      </button>
                      {selected.status === "active" ? (
                        <button
                          type="button"
                          className="button button--ghost"
                          disabled={busy}
                          onClick={() => void run(() => api.deleteVirtualTagDimension(selected.key), `Dimension ${selected.name} disabled.`)}
                        >
                          Disable
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="button button--ghost"
                          disabled={busy}
                          onClick={() =>
                            void run(
                              () => api.saveVirtualTagDimension({ key: selected.key, name: selected.name, description: selected.description, status: "active" }),
                              `Dimension ${selected.name} enabled.`,
                            )
                          }
                        >
                          Enable
                        </button>
                      )}
                    </>
                  )}
                </div>
              </div>

              <div className="vt-toolbar">
                <div>
                  <h3 className="vt-panel__title">Rules</h3>
                  <p className="muted">Evaluation order: the first matching assignment wins, exclusions apply afterwards, and overrides always win.</p>
                </div>
                <span className="vt-spacer" />
                <button type="button" className="button" onClick={() => setEditor({ id: Date.now(), rule: null })} disabled={busy}>
                  <Plus size={15} />New rule
                </button>
              </div>
              {defaultNotLast && (
                <p className="vt-hint vt-hint--warning">
                  <AlertTriangle size={12} />
                  The default-value rule is not last, so it wins over the assignments below it.
                </p>
              )}
              {dimensionRules.length === 0 ? (
                <p className="muted vt-empty">No rules for this dimension yet.</p>
              ) : (
                <div className="report-table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>Order</th>
                        <th>Rule</th>
                        <th>Assignment</th>
                        <th>Conditions</th>
                        <th>Priority</th>
                        <th>Effective</th>
                        <th>Status</th>
                        <th />
                      </tr>
                    </thead>
                    <tbody>
                      {dimensionRules.map((rule, index) => {
                        const summary = summarizeConditions(rule.conditions);
                        const tie = rule.status === "active" && rule.effect !== "exclude" && (assignmentPriorities.get(rule.priority) ?? 0) > 1;
                        return (
                          <tr key={rule.ruleId} className={rule.status === "inactive" ? "vt-row--muted" : ""}>
                            <td className="vt-nowrap">
                              <span className="vt-order">
                                <button type="button" className="icon-button" aria-label={`Move ${rule.name} up`} disabled={busy || index === 0} onClick={() => moveRule(index, -1)}>
                                  <ArrowUp size={14} />
                                </button>
                                <button
                                  type="button"
                                  className="icon-button"
                                  aria-label={`Move ${rule.name} down`}
                                  disabled={busy || index === dimensionRules.length - 1}
                                  onClick={() => moveRule(index, 1)}
                                >
                                  <ArrowDown size={14} />
                                </button>
                              </span>
                            </td>
                            <td>
                              <button type="button" className="table-link" onClick={() => setEditor({ id: Date.now(), rule })}>
                                {rule.name}
                              </button>
                              {isDefaultRule(rule) && <span className="pill vt-pill--info">default</span>}
                              <br />
                              <small className="muted">
                                v{rule.version}
                                {rule.updatedBy ? ` · ${rule.updatedBy}` : ""}
                              </small>
                            </td>
                            <td>
                              {rule.effect === "exclude" ? (
                                <span className="pill vt-pill--danger">exclude {rule.tagValue ? `"${rule.tagValue}"` : "any rule value"}</span>
                              ) : (
                                rule.tagValue
                              )}
                            </td>
                            <td className="vt-summary" title={summary}>{summary}</td>
                            <td className="vt-nowrap">
                              {rule.priority}
                              {tie && (
                                <span className="pill vt-pill--warning" title="Equal priority: the engine breaks the tie by rule ID. Reorder to make it explicit.">
                                  tie
                                </span>
                              )}
                            </td>
                            <td className="vt-nowrap">{effectiveWindow(rule)}</td>
                            <td>
                              <span className={`pill${rule.status === "active" ? "" : " vt-pill--muted"}`}>{rule.status}</span>
                            </td>
                            <td className="vt-nowrap">
                              <button
                                type="button"
                                className="icon-button"
                                aria-label={`Duplicate ${rule.name}`}
                                title="Duplicate"
                                disabled={busy}
                                onClick={() => setEditor({ id: Date.now(), rule: { ...rule, ruleId: "", version: 0, name: `${rule.name} (copy)` } })}
                              >
                                <Copy size={14} />
                              </button>
                              <button
                                type="button"
                                className="table-link vt-inline-action"
                                disabled={busy}
                                onClick={() =>
                                  void run(
                                    () => api.setVirtualTagRuleStatus(rule.ruleId, rule.status === "active" ? "inactive" : "active"),
                                    `Rule "${rule.name}" ${rule.status === "active" ? "disabled" : "enabled"}.`,
                                  )
                                }
                              >
                                {rule.status === "active" ? "Disable" : "Enable"}
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          ) : (
            <p className="muted vt-empty">Select or create a dimension.</p>
          )}
        </Card>
      </div>

      {editor && (
        <div ref={editorRef} className="vt-editor-anchor">
          <RuleEditor
            key={editor.id}
            rule={editor.rule}
            initialTagKey={selectedDimensionKey}
            dimensions={dimensions}
            onCancel={() => setEditor(null)}
            onSaved={(message) => {
              setEditor(null);
              void onChanged(message);
            }}
          />
        </div>
      )}
    </div>
  );
}
