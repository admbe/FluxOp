import { Check, X } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { api, isAbortError } from "../api";
import type { VirtualTagDimension, VirtualTagRule } from "../types";

import { Loading, Tabs } from "./Ui";
import { DimensionsRulesPanel } from "./virtualTags/DimensionsRulesPanel";
import { ImportExportPanel } from "./virtualTags/ImportExportPanel";
import { OverridesPanel } from "./virtualTags/OverridesPanel";
import "./virtualTags/virtualTags.css";

type VirtualTagTab = "vt-rules" | "vt-overrides" | "vt-transfer";

/** Administration > Configuration > Virtual tags. Admin-only: the page is
 *  gated on canManageIntegrations and every endpoint requires Flux.Admin. */
export function VirtualTagsAdmin() {
  const [tab, setTab] = useState<VirtualTagTab>("vt-rules");
  const [dimensions, setDimensions] = useState<VirtualTagDimension[]>([]);
  const [rules, setRules] = useState<VirtualTagRule[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async (signal?: AbortSignal) => {
    const [dimensionResult, ruleResult] = await Promise.all([api.virtualTagDimensions({ signal }), api.virtualTagRules()]);
    setDimensions(dimensionResult.dimensions);
    setRules(ruleResult.rules);
    setLoaded(true);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal).catch((reason: unknown) => {
      if (!isAbortError(reason)) setError(reason instanceof Error ? reason.message : "Virtual tags could not be loaded.");
    });
    return () => controller.abort();
  }, [load]);

  const refresh = useCallback(
    async (message?: string) => {
      setError("");
      try {
        await load();
        setNotice(message ?? "");
      } catch (reason) {
        setError(reason instanceof Error ? reason.message : "Virtual tags could not be reloaded.");
      }
    },
    [load],
  );

  return (
    <div className="report-wide-card vt-admin">
      <div className="section-heading">
        <div>
          <span className="eyebrow">Flux metadata</span>
          <h2>Virtual tags</h2>
          <p>
            Govern dimensions, rules and per-resource overrides without changing Azure resources. Precedence is manual override, imported override,
            rule (lowest priority number first), then native tag.
          </p>
        </div>
      </div>
      {error && <div className="inline-alert inline-alert--error" role="alert">{error}</div>}
      {notice && (
        <div className="inline-alert" role="status">
          <Check size={15} />
          {notice}
          <button type="button" className="icon-button vt-alert__action" aria-label="Dismiss" onClick={() => setNotice("")}>
            <X size={14} />
          </button>
        </div>
      )}
      <Tabs
        label="Virtual tag sections"
        active={tab}
        onChange={(next) => {
          setTab(next);
          setNotice("");
        }}
        tabs={[
          { id: "vt-rules", label: "Dimensions & rules" },
          { id: "vt-overrides", label: "Overrides" },
          { id: "vt-transfer", label: "Import & export" },
        ]}
      />
      {tab === "vt-rules" && (
        <div role="tabpanel" id="tabpanel-vt-rules" aria-labelledby="tab-vt-rules">
          {loaded ? <DimensionsRulesPanel dimensions={dimensions} rules={rules} onChanged={refresh} /> : !error && <Loading />}
        </div>
      )}
      {tab === "vt-overrides" && (
        <div role="tabpanel" id="tabpanel-vt-overrides" aria-labelledby="tab-vt-overrides">
          <OverridesPanel dimensions={dimensions} />
        </div>
      )}
      {tab === "vt-transfer" && (
        <div role="tabpanel" id="tabpanel-vt-transfer" aria-labelledby="tab-vt-transfer">
          <ImportExportPanel onApplied={() => refresh()} />
        </div>
      )}
    </div>
  );
}
