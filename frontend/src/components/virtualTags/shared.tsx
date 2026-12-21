import type { ReactNode } from "react";
import { useId, useState } from "react";

import type { EffectiveValue, SectionCounts } from "./model";

export function Stat({ label, value, hint }: { label: string; value: ReactNode; hint?: string }) {
  return (
    <div className="vt-stat">
      <small>{label}</small>
      <strong>{value}</strong>
      {hint && <span>{hint}</span>}
    </div>
  );
}

export function TagValue({ value }: { value: EffectiveValue }) {
  if (!value) return <span className="muted">none</span>;
  return (
    <span className="vt-tag-value">
      {value.value} <span className="pill vt-pill--muted">{value.source}</span>
    </span>
  );
}

export function Counts({ counts }: { counts?: SectionCounts }) {
  if (!counts) return <span className="muted">not in file</span>;
  return (
    <span className="vt-delta">
      <span className="vt-delta__add" title="added">+{counts.added}</span>
      <span className="vt-delta__change" title="changed">~{counts.changed}</span>
      <span className="vt-delta__remove" title="removed">−{counts.removed}</span>
      <span className="muted">{counts.unchanged} same</span>
    </span>
  );
}

/** Closed-vocabulary value picker: a dropdown of the dimension's allowed
 *  values when it has a list, a free-text input when it is open vocabulary.
 *  A typed value outside the list is kept as text so the backend's
 *  "pick one or clear the list" error stays reachable, never silently
 *  rewritten. Blank is always allowed (required-field checks own that).
 */
export function TagValueInput({
  value,
  allowedValues,
  placeholder,
  ariaLabel,
  onChange,
}: {
  value: string;
  allowedValues: string[] | null | undefined;
  placeholder?: string;
  ariaLabel?: string;
  onChange: (value: string) => void;
}) {
  const listId = useId();
  const [custom, setCustom] = useState(false);
  const list = allowedValues ?? null;
  if (list === null) {
    return (
      <input
        value={value}
        placeholder={placeholder}
        aria-label={ariaLabel}
        onChange={(event) => onChange(event.target.value)}
      />
    );
  }
  const inList =
    value === "" || list.some((member) => member.toLowerCase() === value.trim().toLowerCase());
  const showCustom = custom || !inList;
  if (!showCustom) {
    return (
      <select
        value={value}
        aria-label={ariaLabel ?? "Value"}
        onChange={(event) => {
          if (event.target.value === "__custom__") setCustom(true);
          else onChange(event.target.value);
        }}
      >
        <option value="">Select…</option>
        {list.map((member) => (
          <option key={member} value={member}>{member}</option>
        ))}
        <option value="__custom__">Type a new value…</option>
      </select>
    );
  }
  return (
    <span className="vt-value-picker">
      <input
        value={value}
        list={listId}
        placeholder={placeholder}
        aria-label={ariaLabel ?? "Value"}
        onChange={(event) => onChange(event.target.value)}
      />
      <datalist id={listId}>
        {list.map((member) => (
          <option key={member} value={member} />
        ))}
      </datalist>
      {value !== "" && !inList && (
        <small className="vt-hint">Not in the allowed list — the save will be refused unless the list is extended.</small>
      )}
      <button type="button" className="button button--ghost" onClick={() => { setCustom(false); onChange(""); }}>
        Pick from list
      </button>
    </span>
  );
}
