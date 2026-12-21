import { AlertTriangle } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";

import type { AvdEstate, AvdFilters } from "../../avd";
import { avdApi, count, money, pct } from "../../avd";
import { absoluteTime } from "../../format";

import { AvdTabState, Metric, NoRows, TableCard, useAvdTab } from "./AvdShared";

const HEADROOM_KEY = "flux.avd.estate.headroom";
const PLAN_KEY = "flux.avd.estate.planning";
const SHARED_SHOWN = 40;
const MIN_DAYS = 30;

/** Inputs for the three-year scenarios. Kept in this browser only: they are
 *  planning assumptions, not measurements. */
interface PlanInputs {
  devices: number;
  allowance: number;
  refreshDevices: number;
  hardwareUnit: number;
  esu1: number;
  esu2: number;
  esu3: number;
  monthsAtToday: number;
  decline: number;
}

const PLAN_DEFAULTS: PlanInputs = {
  devices: 468,
  allowance: 183,
  refreshDevices: 468,
  hardwareUnit: 1000,
  esu1: 61,
  esu2: 122,
  esu3: 244,
  monthsAtToday: 2,
  decline: 20,
};

const PLAN_FIELDS: { key: keyof PlanInputs; label: string; hint: string }[] = [
  { key: "devices", label: "Windows 10 devices in scope for ESU", hint: "Intune, synced recently" },
  { key: "allowance", label: "Covered by the AVD ESU allowance", hint: "Devices whose users are on AVD: no charge" },
  { key: "refreshDevices", label: "Devices in the hardware refresh", hint: "0 models no refresh" },
  { key: "hardwareUnit", label: "Hardware unit cost", hint: "Blended laptop / desktop replacement" },
  { key: "esu1", label: "ESU per device, year 1", hint: "Microsoft list" },
  { key: "esu2", label: "ESU per device, year 2", hint: "Doubles" },
  { key: "esu3", label: "ESU per device, year 3", hint: "Doubles again" },
  { key: "monthsAtToday", label: "Months at today's rate in year 1", hint: "Before the optimisation lands" },
  { key: "decline", label: "Annual AVD decline, scenario 3 (%)", hint: "Once endpoints displace demand" },
];

function readStored<T extends object>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key);
    return raw ? { ...fallback, ...(JSON.parse(raw) as Partial<T>) } : fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key: string, value: unknown) {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Private windows and blocked storage: the inputs simply do not persist.
  }
}

function scenarios(inputs: PlanInputs, today: number, planning: number) {
  const chargeable = Math.max(0, inputs.devices - inputs.allowance);
  const esu = [inputs.esu1, inputs.esu2, inputs.esu3].map((price) => chargeable * price);
  const hardware = inputs.refreshDevices * inputs.hardwareUnit;
  const months = Math.min(12, Math.max(0, inputs.monthsAtToday));
  const blended = (today * months) / 12 + (planning * (12 - months)) / 12;
  const decline = Math.min(100, Math.max(0, inputs.decline)) / 100;
  const rows = [
    { name: "1 · AVD as it runs today", note: "No change to AVD; ESU carries the Windows 10 fleet until a year-3 refresh.", esu, avd: [today, today, today], hardware: [0, 0, hardware] },
    { name: "2 · AVD optimised", note: "Scaling plans and profile right-sizing land after the months above; ESU and hardware unchanged.", esu, avd: [blended, planning, planning], hardware: [0, 0, hardware] },
    {
      name: "3 · Endpoints refreshed in year 1",
      note: "New hardware in year 1, no ESU, AVD demand declines each year.",
      esu: [0, 0, 0],
      avd: [planning, planning * (1 - decline), planning * (1 - decline) * (1 - decline)],
      hardware: [hardware, 0, 0],
    },
  ];
  return rows.map((row) => {
    const totals = [0, 1, 2].map((index) => row.esu[index] + row.avd[index] + row.hardware[index]);
    return { ...row, chargeable, totals, threeYear: totals.reduce((sum, value) => sum + value, 0) };
  });
}

function NumberField({ label, value, hint, onCommit }: { label: string; value: number; hint?: string; onCommit: (value: number) => void }) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => setDraft(String(value)), [value]);
  const commit = () => {
    const next = Number(draft);
    if (Number.isFinite(next) && next !== value) onCommit(next);
    else setDraft(String(value));
  };
  return (
    <label className="select-field avd-input" title={hint}>
      <span className="field-label">{label}</span>
      <input
        type="number"
        inputMode="decimal"
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
        onBlur={commit}
        onKeyDown={(event) => {
          if (event.key === "Enter") (event.target as HTMLInputElement).blur();
        }}
      />
    </label>
  );
}

function Scaled({ value, currency }: { value: { window: number | null; monthly: number | null; annual: number | null }; currency: string | null }) {
  return (
    <>
      <td className="num">{money(value.window, currency)}</td>
      <td className="num">{money(value.monthly, currency)}</td>
      <td className="num">{money(value.annual, currency)}</td>
    </>
  );
}

export function AvdEstateTab({ filters }: { filters: AvdFilters }) {
  const [headroom, setHeadroom] = useState<number>(() => readStored(HEADROOM_KEY, { value: 10 }).value);
  const [plan, setPlan] = useState<PlanInputs>(() => readStored(PLAN_KEY, PLAN_DEFAULTS));
  const [showShared, setShowShared] = useState(false);
  useEffect(() => writeStored(HEADROOM_KEY, { value: headroom }), [headroom]);
  useEffect(() => writeStored(PLAN_KEY, plan), [plan]);
  // A run rate scaled from a week swings with weekends and month-end
  // billing; the estate is priced over at least the last 30 days.
  const fetcher = useCallback(
    (current: AvdFilters, signal: AbortSignal) => avdApi.estate({ ...current, days: Math.max(MIN_DAYS, current.days) }, headroom, signal),
    [headroom],
  );
  const request = useAvdTab(fetcher, filters, [headroom]);
  const setPlanField = (key: keyof PlanInputs) => (value: number) => setPlan((current) => ({ ...current, [key]: value }));

  return (
    <AvdTabState request={request} label="estate cost">
      {(data) => <EstateBody data={data} headroom={headroom} onHeadroom={setHeadroom} plan={plan} setPlanField={setPlanField} showShared={showShared} onToggleShared={() => setShowShared((value) => !value)} />}
    </AvdTabState>
  );
}

function EstateBody({
  data,
  headroom,
  onHeadroom,
  plan,
  setPlanField,
  showShared,
  onToggleShared,
}: {
  data: AvdEstate;
  headroom: number;
  onHeadroom: (value: number) => void;
  plan: PlanInputs;
  setPlanField: (key: keyof PlanInputs) => (value: number) => void;
  showShared: boolean;
  onToggleShared: () => void;
}) {
  const s = data.summary;
  const c = data.currency;
  const rows = useMemo(
    () => (s.total.annual !== null && s.planning.annual !== null ? scenarios(plan, s.total.annual, s.planning.annual) : []),
    [plan, s.total.annual, s.planning.annual],
  );
  const shared = showShared ? data.shared : data.shared.slice(0, SHARED_SHOWN);
  return (
    <>
      <p className="avd-note avd-note--top">
        Everything the estate billed from {data.window.start} to {data.window.end} ({data.window.days} complete billed days; this tab always prices at least {MIN_DAYS}):
        the host pools, the {count(s.resourceGroups)} resource groups their hosts live in, and the profile storage that serves them, wherever it sits. Monthly and
        annual figures are this window scaled to 365 days: a run rate, not a forecast.
      </p>
      {data.limitations.length ? (
        <div className="inline-alert avd-alert avd-alert--inline" role="status">
          <AlertTriangle size={15} aria-hidden="true" />
          <ul className="avd-limitations">{data.limitations.map((item) => <li key={item}>{item}</li>)}</ul>
        </div>
      ) : null}
      <div className="avd-metrics">
        <Metric label="AVD today, per year" value={money(s.total.annual, c)} detail={`${money(s.total.monthly, c)} a month · ${money(s.total.window, c)} in the window`} />
        <Metric label="Host pools" value={money(s.pools.annual, c)} detail={`${count(s.hostsSeen)} hosts billed, ${count(s.hostsUnregistered)} not in the register`} tone={s.hostsUnregistered ? "warn" : "none"} />
        <Metric label="Shared and profile storage" value={money(s.shared.annual, c)} detail={`${pct(s.total.annual && s.shared.annual !== null ? (100 * s.shared.annual) / s.total.annual : null)} of the bill sits outside the pool view`} />
        <Metric label="Cost per user, per month" value={money(s.costPerUserMonth, c)} detail={`${count(s.users)} users connected in the window`} />
        <Metric label="Optimised, per year" value={money(s.optimised.annual, c)} detail={`after ${money(s.reductions.annual, c)} of reductions already measured`} tone={s.reductions.annual ? "good" : "none"} />
        <Metric label={`Planning figure (+${s.headroomPercent}% headroom)`} value={money(s.planning.annual, c)} detail="use this for budgets and comparisons" />
      </div>

      <div className="report-grid report-grid--single avd-gap">
        <TableCard title="What AVD costs, by component" description="Pool lines come from the Cost & efficiency view; the rest is everything else billed in the AVD resource groups, plus profile storage anywhere.">
          <table>
            <thead><tr><th>Component</th><th>Resources</th><th>Window</th><th>Per month</th><th>Per year</th><th>Note</th></tr></thead>
            <tbody>
              {data.stack.map((row) => (
                <tr key={row.key} className={row.cost ? undefined : "avd-row--muted"}>
                  <td>{row.label}</td>
                  <td className="num">{count(row.resources)}</td>
                  <td className="num">{money(row.cost, c)}</td>
                  <td className="num">{money(row.monthlyCost, c)}</td>
                  <td className="num">{money(row.annualCost, c)}</td>
                  <td className="avd-message">{row.note}</td>
                </tr>
              ))}
              <tr className="avd-stack-total">
                <td>AVD today</td>
                <td />
                <Scaled value={s.total} currency={c} />
                <td />
              </tr>
            </tbody>
          </table>
        </TableCard>
      </div>

      <div className="report-grid report-grid--single avd-gap">
        <TableCard title="Cost by host pool" description="Direct cost is the pool's hosts, disks and NICs, including hosts autoscale created and deleted between register snapshots. Profile storage is attributed by tag, resource group or name and split by users.">
          {data.hostPools.length ? (
            <table>
              <thead>
                <tr><th>Host pool</th><th>Hosts</th><th>Direct</th><th>Profile storage</th><th>Total</th><th>Per month</th><th>Per year</th><th>Users</th><th>Per user / month</th><th>Excess</th></tr>
              </thead>
              <tbody>
                {data.hostPools.map((row) => (
                  <tr key={row.id} className={row.idle ? "avd-row--attention" : undefined}>
                    <td>
                      {row.name}
                      <small className="avd-sub">{row.hostPoolType}{row.scalingPlan ? ` · ${row.scalingPlan}` : " · no scaling plan"}{row.idle ? " · no users" : ""}</small>
                    </td>
                    <td className="num">{count(row.hostsSeen)}{row.hostsUnregistered ? <small className="avd-sub">{count(row.hostsUnregistered)} not registered</small> : null}</td>
                    <td className="num">{money(row.directCost, c)}{row.unregisteredCost ? <small className="avd-sub">{money(row.unregisteredCost, c)} unregistered</small> : null}</td>
                    <td className="num">{money(row.profileCost, c)}{row.profileAccounts.length ? <small className="avd-sub">{row.profileAccounts.join(", ")}</small> : null}</td>
                    <td className="num"><strong>{money(row.totalCost, c)}</strong></td>
                    <td className="num">{money(row.monthlyCost, c)}</td>
                    <td className="num">{money(row.annualCost, c)}</td>
                    <td className="num">{count(row.users)}</td>
                    <td className="num">{money(row.costPerUserMonth, c)}</td>
                    <td className="num">{pct(row.excessShare)}<small className="avd-sub">{money(row.excessBilledComputeCost, c)}</small></td>
                  </tr>
                ))}
                <tr className="avd-stack-total">
                  <td>All host pools</td>
                  <td className="num">{count(s.hostsSeen)}</td>
                  <td />
                  <td />
                  <Scaled value={s.pools} currency={c} />
                  <td className="num">{count(s.users)}</td>
                  <td />
                  <td />
                </tr>
              </tbody>
            </table>
          ) : <NoRows />}
        </TableCard>
      </div>

      <div className="report-grid report-grid--single avd-gap">
        <TableCard
          title="Reductions already measured"
          description="What is on the page today, not a target. Optimised = today less these; the planning figure adds headroom for growth, estimate error and hosts still being built."
          action={<NumberField label="Headroom %" value={headroom} hint="Applied to the optimised run rate" onCommit={(value) => onHeadroom(Math.max(0, Math.min(100, value)))} />}
        >
          <table>
            <thead><tr><th>Action</th><th>Window</th><th>Per month</th><th>Per year</th><th>Basis</th></tr></thead>
            <tbody>
              {data.reductions.map((row) => (
                <tr key={row.key}>
                  <td>{row.label}</td>
                  <td className="num">{row.cost !== null ? `−${money(row.cost, c)}` : "–"}</td>
                  <td className="num">{row.monthlyCost !== null ? `−${money(row.monthlyCost, c)}` : "–"}</td>
                  <td className="num">{row.annualCost !== null ? `−${money(row.annualCost, c)}` : "–"}</td>
                  <td className="avd-message">{row.basis}</td>
                </tr>
              ))}
              <tr className="avd-stack-total"><td>AVD optimised</td><Scaled value={s.optimised} currency={c} /><td /></tr>
              <tr className="avd-stack-total"><td>Planning figure (+{s.headroomPercent}%)</td><Scaled value={s.planning} currency={c} /><td /></tr>
            </tbody>
          </table>
        </TableCard>
      </div>

      <div className="report-grid report-grid--single avd-gap">
        <TableCard
          title="Profile storage: provisioned against used"
          description={`Premium file shares bill on provisioned capacity. ${s.profileProvisionedGib !== null ? `${count(s.profileProvisionedGib)} GiB provisioned, ${count(s.profileUsedGib)} GiB used across ${count(s.profileAccounts)} accounts` : ""}${s.sharesCollectedAt ? ` · shares read ${absoluteTime(s.sharesCollectedAt)}` : ""}. Saving = right-size to used × 1.3 (floor 100 GiB) at the account's own rate, capped at the premium list rate.`}
        >
          {data.profileStorage.length ? (
            <table>
              <thead><tr><th>Account</th><th>SKU</th><th>Provisioned</th><th>Used</th><th>Used %</th><th>Window</th><th>Per year</th><th>Serves</th><th>Saving / year</th></tr></thead>
              <tbody>
                {data.profileStorage.map((row) => (
                  <tr key={row.id} className={row.attribution === "unattributed" ? "avd-row--attention" : undefined}>
                    <td>{row.name}<small className="avd-sub">{row.resourceGroup} · {row.shares.join(", ")}</small></td>
                    <td>{row.sku}</td>
                    <td className="num">{row.provisionedGib !== null ? `${count(Math.round(row.provisionedGib))} GiB` : "–"}</td>
                    <td className="num">{row.usedGib !== null ? `${count(Math.round(row.usedGib))} GiB` : "–"}</td>
                    <td className="num">{pct(row.usedPercent, 0)}</td>
                    <td className="num">{money(row.cost, c)}</td>
                    <td className="num">{money(row.annualCost, c)}</td>
                    <td>
                      {row.hostPools.length ? row.hostPools.join(", ") : <span className="pill pill--muted">Not attributed</span>}
                      <small className="avd-sub">by {row.attribution === "resource-group" ? "resource group" : row.attribution === "tag" ? "avd-pool tag" : row.attribution}</small>
                    </td>
                    <td className="num">{row.rightsizeSavingAnnual ? money(row.rightsizeSavingAnnual, c) : row.premium ? "–" : <small className="avd-sub">bills on use</small>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <NoRows text="No file shares have been read yet; the next flux-avd run collects them." />}
        </TableCard>
      </div>

      <div className="report-grid report-grid--single avd-gap">
        <TableCard
          title="Shared resources in the AVD groups"
          description={`Billed in the AVD resource groups and claimed by no pool: ${count(data.sharedTotal)} resources.`}
          action={data.shared.length > SHARED_SHOWN ? <button type="button" className="button button--ghost" onClick={onToggleShared}>{showShared ? `Show ${SHARED_SHOWN}` : `Show all ${count(data.shared.length)}`}</button> : undefined}
        >
          {shared.length ? (
            <table>
              <thead><tr><th>Resource</th><th>Type</th><th>Bucket</th><th>Window</th><th>Per month</th><th>Per year</th></tr></thead>
              <tbody>
                {shared.map((row) => (
                  <tr key={row.resourceId}>
                    <td>{row.name}<small className="avd-sub">{row.resourceGroup}</small></td>
                    <td>{row.resourceType.split("/").pop()}</td>
                    <td>{data.stack.find((item) => item.key === row.bucket)?.label.split(":")[0] ?? row.bucket}</td>
                    <td className="num">{money(row.cost, c)}</td>
                    <td className="num">{money(row.monthlyCost, c)}</td>
                    <td className="num">{money(row.annualCost, c)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <NoRows text="Nothing in the AVD groups is unclaimed." />}
        </TableCard>
      </div>

      <div className="report-grid report-grid--single avd-gap">
        <TableCard
          title="Three-year scenarios"
          description="Planning assumptions, kept in this browser. Year 1 of scenario 2 blends today's rate with the planning figure; scenario 3 buys no ESU and lets AVD demand decline once endpoints are refreshed."
        >
          <div className="avd-inputs">
            {PLAN_FIELDS.map((field) => (
              <NumberField key={field.key} label={field.label} hint={field.hint} value={plan[field.key]} onCommit={setPlanField(field.key)} />
            ))}
          </div>
          {rows.length ? (
            <table>
              <thead><tr><th>Scenario</th><th>Year 1</th><th>Year 2</th><th>Year 3</th><th>Three years</th><th>Against scenario 1</th></tr></thead>
              <tbody>
                {rows.map((row, index) => (
                  <tr key={row.name}>
                    <td>
                      {row.name}
                      <small className="avd-sub">{row.note} ESU on {count(row.chargeable)} chargeable devices.</small>
                    </td>
                    {row.totals.map((value, year) => (
                      <td key={year} className="num">
                        {money(value, c)}
                        <small className="avd-sub">AVD {money(row.avd[year], c)}{row.esu[year] ? ` · ESU ${money(row.esu[year], c)}` : ""}{row.hardware[year] ? ` · hardware ${money(row.hardware[year], c)}` : ""}</small>
                      </td>
                    ))}
                    <td className="num"><strong>{money(row.threeYear, c)}</strong></td>
                    <td className="num">{index ? money(row.threeYear - rows[0].threeYear, c) : "–"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : <NoRows text="Scenarios need a priced estate: a subscription without complete cost history blanks the total." />}
        </TableCard>
      </div>
    </>
  );
}
