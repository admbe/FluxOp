import { Pencil, Plus, Save, Search, Trash2, Undo2, X } from "lucide-react";
import { useEffect, useState } from "react";

import { isAbortError } from "../../api";
import { relativeTime } from "../../format";
import type { VirtualTagDimension } from "../../types";
import { Card, ConfirmDialog } from "../Ui";

import { virtualTagConfigApi } from "./configApi";
import { TAG_KEY_PATTERN, type OverridePage, type OverrideRow, errorMessage } from "./model";
import { TagValueInput } from "./shared";

const PAGE_SIZE = 50;

type Filters = { search: string; tagKey: string; source: string };
type OverrideForm = {
  mode: "new" | "edit";
  resourceId: string;
  tagKey: string;
  tagValue: string;
  source: "manual" | "imported";
  note: string;
};
type Notice = { message: string; changeSetId: string | null };

function formIssues(form: OverrideForm, dimensions: VirtualTagDimension[]): Partial<Record<"resourceId" | "tagKey" | "tagValue", string>> {
  const issues: Partial<Record<"resourceId" | "tagKey" | "tagValue", string>> = {};
  if (!form.resourceId.trim()) issues.resourceId = "Enter the Azure resource ID.";
  if (!form.tagKey.trim()) issues.tagKey = "Choose a dimension.";
  else if (!TAG_KEY_PATTERN.test(form.tagKey.trim())) issues.tagKey = "Use 1–120 letters, digits or _ . : / @ -.";
  if (!form.tagValue.trim()) issues.tagValue = "Enter a value.";
  const dimension = dimensions.find((item) => item.key.toLowerCase() === form.tagKey.trim().toLowerCase());
  const allowed = dimension?.allowedValues ?? null;
  if (allowed && form.tagValue.trim() && !allowed.some((member) => member.toLowerCase() === form.tagValue.trim().toLowerCase())) {
    issues.tagValue = `Not in ${dimension?.name ?? form.tagKey}'s allowed values — pick one or clear the list on the dimension.`;
  }
  return issues;
}

function shortResource(resourceId: string): string {
  return resourceId.split("/").filter(Boolean).pop() ?? resourceId;
}

export function OverridesPanel({ dimensions }: { dimensions: VirtualTagDimension[] }) {
  const [draftFilters, setDraftFilters] = useState<Filters>({ search: "", tagKey: "", source: "" });
  const [filters, setFilters] = useState<Filters>({ search: "", tagKey: "", source: "" });
  const [offset, setOffset] = useState(0);
  const [reload, setReload] = useState(0);
  const [page, setPage] = useState<OverridePage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState<Notice | null>(null);
  const [form, setForm] = useState<OverrideForm | null>(null);
  const [formTouched, setFormTouched] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<OverrideRow | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    virtualTagConfigApi
      .overrides({ ...filters, limit: PAGE_SIZE, offset }, { signal: controller.signal })
      .then((result) => {
        setPage(result);
        setError("");
      })
      .catch((reason: unknown) => {
        if (!isAbortError(reason)) setError(errorMessage(reason, "Overrides could not be loaded."));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [filters, offset, reload]);

  const issues = form ? formIssues(form, dimensions) : {};
  const showIssue = (field: "resourceId" | "tagKey" | "tagValue") => (formTouched ? issues[field] : undefined);
  const dimensionOptions = dimensions.map((item) => item.key);
  if (form?.tagKey && !dimensionOptions.some((key) => key.toLowerCase() === form.tagKey.toLowerCase())) dimensionOptions.push(form.tagKey);

  function applyFilters(next: Filters) {
    setDraftFilters(next);
    setFilters(next);
    setOffset(0);
  }

  async function saveForm() {
    if (!form) return;
    setFormTouched(true);
    if (Object.keys(formIssues(form, dimensions)).length) return;
    setBusy(true);
    setError("");
    try {
      const result = await virtualTagConfigApi.saveOverride({
        resourceId: form.resourceId.trim(),
        tagKey: form.tagKey.trim(),
        tagValue: form.tagValue.trim(),
        source: form.source,
        note: form.note,
      });
      setForm(null);
      setNotice({
        message: result.applied ? `Override for ${form.tagKey.trim()} saved.` : "No change: the override already has these values.",
        changeSetId: result.changeSetId,
      });
      setReload((value) => value + 1);
    } catch (reason) {
      setError(errorMessage(reason, "The override could not be saved."));
    } finally {
      setBusy(false);
    }
  }

  async function deleteRow(row: OverrideRow) {
    setBusy(true);
    setError("");
    try {
      const result = await virtualTagConfigApi.deleteOverride(row.resourceId, row.tagKey);
      setConfirmDelete(null);
      setNotice({ message: `Override for ${row.tagKey} on ${row.resourceName || shortResource(row.resourceId)} deleted.`, changeSetId: result.changeSetId });
      setReload((value) => value + 1);
    } catch (reason) {
      setConfirmDelete(null);
      setError(errorMessage(reason, "The override could not be deleted."));
    } finally {
      setBusy(false);
    }
  }

  async function undo(changeSetId: string) {
    setBusy(true);
    setError("");
    try {
      await virtualTagConfigApi.rollback(changeSetId);
      setNotice({ message: "Undone.", changeSetId: null });
      setReload((value) => value + 1);
    } catch (reason) {
      setError(errorMessage(reason, "The change could not be undone."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="vt-card-stack">
      {error && <div className="inline-alert inline-alert--error" role="alert">{error}</div>}
      {notice && (
        <div className="inline-alert" role="status">
          <span>{notice.message}</span>
          <span className="vt-alert__action vt-toolbar">
            {notice.changeSetId && (
              <button type="button" className="button button--ghost" disabled={busy} onClick={() => void undo(notice.changeSetId as string)}>
                <Undo2 size={14} />Undo
              </button>
            )}
            <button type="button" className="icon-button" aria-label="Dismiss" onClick={() => setNotice(null)}>
              <X size={14} />
            </button>
          </span>
        </div>
      )}
      <Card className="vt-panel integration-form">
        <div className="section-heading">
          <div>
            <h2>Per-resource overrides</h2>
            <p>An override beats every rule and native tag for its dimension; a manual override beats an imported one. Every change is recorded and can be undone.</p>
          </div>
          <button
            type="button"
            className="button"
            disabled={busy}
            onClick={() => {
              setForm({ mode: "new", resourceId: "", tagKey: dimensions.find((item) => item.status === "active")?.key ?? "", tagValue: "", source: "manual", note: "" });
              setFormTouched(false);
            }}
          >
            <Plus size={15} />Add override
          </button>
        </div>

        {form && (
          <div className="vt-inline-form">
            <h3 className="vt-section-title">{form.mode === "new" ? "New override" : "Edit override"}</h3>
            <div className="form-grid">
              <label className={`full${showIssue("resourceId") ? " vt-invalid" : ""}`}>
                <span>Resource ID</span>
                <input
                  value={form.resourceId}
                  disabled={form.mode === "edit"}
                  placeholder="/subscriptions/…/resourceGroups/…/providers/…"
                  onChange={(event) => setForm({ ...form, resourceId: event.target.value })}
                />
                {showIssue("resourceId") ? (
                  <small className="vt-field-error">{showIssue("resourceId")}</small>
                ) : (
                  form.resourceId.trim() &&
                  !form.resourceId.trim().toLowerCase().startsWith("/subscriptions/") && <small className="vt-hint">This does not look like an Azure resource ID.</small>
                )}
              </label>
              <label className={showIssue("tagKey") ? "vt-invalid" : ""}>
                <span>Dimension</span>
                <select value={form.tagKey} disabled={form.mode === "edit"} onChange={(event) => setForm({ ...form, tagKey: event.target.value })}>
                  <option value="">Select…</option>
                  {dimensionOptions.map((key) => (
                    <option key={key} value={key}>{key}</option>
                  ))}
                </select>
                {showIssue("tagKey") && <small className="vt-field-error">{showIssue("tagKey")}</small>}
              </label>
              <label className={showIssue("tagValue") ? "vt-invalid" : ""}>
                <span>Value</span>
                <TagValueInput
                  value={form.tagValue}
                  allowedValues={dimensions.find((item) => item.key.toLowerCase() === form.tagKey.trim().toLowerCase())?.allowedValues}
                  ariaLabel="Override value"
                  onChange={(value) => setForm({ ...form, tagValue: value })}
                />
                {showIssue("tagValue") && <small className="vt-field-error">{showIssue("tagValue")}</small>}
              </label>
              <label>
                <span>Source</span>
                <select value={form.source} onChange={(event) => setForm({ ...form, source: event.target.value === "imported" ? "imported" : "manual" })}>
                  <option value="manual">Manual</option>
                  <option value="imported">Imported</option>
                </select>
              </label>
              <label>
                <span>Note</span>
                <input value={form.note} placeholder="Why this override exists" onChange={(event) => setForm({ ...form, note: event.target.value })} />
              </label>
            </div>
            <div className="vt-toolbar vt-toolbar--end">
              <button type="button" className="button button--ghost" onClick={() => setForm(null)} disabled={busy}>
                Cancel
              </button>
              <button type="button" className="button" onClick={() => void saveForm()} disabled={busy}>
                <Save size={15} />
                {busy ? "Saving…" : "Save override"}
              </button>
            </div>
          </div>
        )}

        <form
          className="vt-filters"
          onSubmit={(event) => {
            event.preventDefault();
            applyFilters(draftFilters);
          }}
        >
          <label>
            <span>Search</span>
            <input
              type="search"
              value={draftFilters.search}
              placeholder="Resource ID, value or note"
              onChange={(event) => setDraftFilters({ ...draftFilters, search: event.target.value })}
            />
          </label>
          <label>
            <span>Dimension</span>
            <select value={draftFilters.tagKey} onChange={(event) => applyFilters({ ...draftFilters, tagKey: event.target.value })}>
              <option value="">All</option>
              {dimensions.map((item) => (
                <option key={item.key} value={item.key}>{item.name}</option>
              ))}
            </select>
          </label>
          <label>
            <span>Source</span>
            <select value={draftFilters.source} onChange={(event) => applyFilters({ ...draftFilters, source: event.target.value })}>
              <option value="">All</option>
              <option value="manual">Manual</option>
              <option value="imported">Imported</option>
            </select>
          </label>
          <button type="submit" className="button button--secondary">
            <Search size={15} />Search
          </button>
        </form>

        <div className="report-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Resource</th>
                <th>Dimension</th>
                <th>Value</th>
                <th>Source</th>
                <th>Note</th>
                <th>Updated</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {page?.items.length ? (
                page.items.map((row) => (
                  <tr key={`${row.resourceId}|${row.tagKey}`}>
                    <td>
                      <strong>{row.resourceName || shortResource(row.resourceId)}</strong>
                      {row.inInventory === false && <span className="pill vt-pill--warning">not in inventory</span>}
                      <br />
                      <small className="vt-mono" title={row.resourceId}>{row.resourceId}</small>
                    </td>
                    <td>{row.tagKey}</td>
                    <td>{row.tagValue}</td>
                    <td>
                      <span className={`pill${row.source === "imported" ? " vt-pill--info" : ""}`}>{row.source}</span>
                    </td>
                    <td>{row.note || <span className="muted">—</span>}</td>
                    <td className="vt-nowrap">
                      {relativeTime(row.updatedAt)}
                      <br />
                      <small className="muted">{row.updatedBy}</small>
                    </td>
                    <td className="vt-nowrap">
                      <button
                        type="button"
                        className="icon-button"
                        aria-label={`Edit the ${row.tagKey} override`}
                        disabled={busy}
                        onClick={() => {
                          setForm({
                            mode: "edit",
                            resourceId: row.resourceId,
                            tagKey: row.tagKey,
                            tagValue: row.tagValue,
                            source: row.source === "imported" ? "imported" : "manual",
                            note: row.note,
                          });
                          setFormTouched(false);
                        }}
                      >
                        <Pencil size={14} />
                      </button>
                      <button type="button" className="icon-button vt-danger-icon" aria-label={`Delete the ${row.tagKey} override`} disabled={busy} onClick={() => setConfirmDelete(row)}>
                        <Trash2 size={14} />
                      </button>
                    </td>
                  </tr>
                ))
              ) : (
                <tr>
                  <td colSpan={7} className="vt-left muted">
                    {loading ? "Loading…" : "No overrides match."}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {page && page.total > 0 && (
          <div className="vt-pagination">
            <span>
              {(offset + 1).toLocaleString()}–{Math.min(offset + page.items.length, page.total).toLocaleString()} of {page.total.toLocaleString()}
            </span>
            <span className="vt-toolbar">
              <button type="button" className="button button--ghost" disabled={loading || offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
                Previous
              </button>
              <button type="button" className="button button--ghost" disabled={loading || offset + PAGE_SIZE >= page.total} onClick={() => setOffset(offset + PAGE_SIZE)}>
                Next
              </button>
            </span>
          </div>
        )}
      </Card>
      {confirmDelete && (
        <ConfirmDialog
          title="Delete this override?"
          description={`${confirmDelete.tagKey} = ${confirmDelete.tagValue} on ${confirmDelete.resourceName || shortResource(confirmDelete.resourceId)}. Rules or the native tag decide the value afterwards. You can undo this from the notice or the import history.`}
          confirmLabel="Delete override"
          danger
          busy={busy}
          onConfirm={() => void deleteRow(confirmDelete)}
          onCancel={() => setConfirmDelete(null)}
        />
      )}
    </div>
  );
}
