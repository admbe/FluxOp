import { Plus, Trash2 } from "lucide-react";
import { useState } from "react";

import type { VirtualTagCondition } from "../../types";

import {
  CONDITION_FIELDS,
  CONDITION_OPERATORS,
  type ConditionGroup,
  emptyCondition,
  emptyGroup,
  isValueless,
} from "./model";

const MAX_DEPTH = 3;

function splitValues(text: string): string[] {
  return text
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

/** Comma-separated list input that keeps what the user typed (a trailing
 *  comma, spacing) while syncing parsed values out, and resyncs when the
 *  values change from outside. */
function ValuesInput({ values, onChange, label }: { values: string[]; onChange: (values: string[]) => void; label: string }) {
  const joined = values.join("");
  const [text, setText] = useState(values.join(", "));
  const [synced, setSynced] = useState(joined);
  if (synced !== joined) {
    setSynced(joined);
    if (splitValues(text).join("") !== joined) setText(values.join(", "));
  }
  return (
    <input
      aria-label={label}
      value={text}
      placeholder="first, second"
      onChange={(event) => {
        setText(event.target.value);
        onChange(splitValues(event.target.value));
      }}
    />
  );
}

function ConditionRow({
  condition,
  index,
  issue,
  canRemove,
  onChange,
  onRemove,
}: {
  condition: VirtualTagCondition;
  index: number;
  issue?: string;
  canRemove: boolean;
  onChange: (next: VirtualTagCondition) => void;
  onRemove: () => void;
}) {
  const field = CONDITION_FIELDS.find((item) => item.id === condition.field);
  const isTag = condition.field === "nativeTag";
  const valueless = isValueless(condition.operator);
  const list = condition.operator === "in" || Array.isArray(condition.values);
  const label = `Condition ${index + 1}`;

  function changeField(next: string) {
    const { key: _key, ...rest } = condition;
    onChange(next === "nativeTag" ? { ...rest, field: next, key: condition.key ?? "" } : { ...rest, field: next });
  }

  function changeOperator(operator: string) {
    const base: VirtualTagCondition = { field: condition.field, operator, ...(isTag ? { key: condition.key ?? "" } : {}) };
    if (isValueless(operator)) {
      onChange(base);
      return;
    }
    const current = Array.isArray(condition.values) ? condition.values : condition.value ? [condition.value] : [];
    if (operator === "in" || current.length > 1) onChange({ ...base, values: current });
    else onChange({ ...base, value: current[0] ?? "" });
  }

  return (
    <div className={`vt-condition${isTag ? " vt-condition--tag" : ""}${issue ? " vt-invalid" : ""}`} role="group" aria-label={label}>
      <label>
        <span>Field</span>
        <select value={condition.field} onChange={(event) => changeField(event.target.value)}>
          {!field && <option value={condition.field}>{condition.field}</option>}
          {CONDITION_FIELDS.map((option) => (
            <option key={option.id} value={option.id}>{option.label}</option>
          ))}
        </select>
      </label>
      {isTag && (
        <label>
          <span>Tag key</span>
          <input value={condition.key ?? ""} placeholder="CostCenter" onChange={(event) => onChange({ ...condition, key: event.target.value })} />
        </label>
      )}
      <label>
        <span>Operator</span>
        <select value={condition.operator} onChange={(event) => changeOperator(event.target.value)}>
          {CONDITION_OPERATORS.map((option) => (
            <option key={option.id} value={option.id}>{option.label}</option>
          ))}
        </select>
      </label>
      {valueless ? (
        <span aria-hidden="true" />
      ) : list ? (
        <label>
          <span>Values (comma separated)</span>
          <ValuesInput
            label={`${label} values`}
            values={condition.values ?? []}
            onChange={(values) => {
              const { value: _value, ...rest } = condition;
              onChange({ ...rest, values });
            }}
          />
        </label>
      ) : (
        <label>
          <span>{condition.operator === "matches" ? "Pattern (* ? [ ])" : "Value"}</span>
          <input
            value={condition.value ?? ""}
            placeholder={condition.operator === "matches" ? "prod-*" : ""}
            onChange={(event) => {
              const { values: _values, ...rest } = condition;
              onChange({ ...rest, value: event.target.value });
            }}
          />
        </label>
      )}
      <button type="button" className="icon-button vt-danger-icon" aria-label={`Remove condition ${index + 1}`} disabled={!canRemove} onClick={onRemove}>
        <Trash2 size={14} />
      </button>
      {issue ? <p className="vt-field-error">{issue}</p> : field?.note ? <p className="vt-hint">{field.note}</p> : null}
    </div>
  );
}

/** Recursive AND/OR condition group editor over the generalized rule format
 *  that api/virtual_tags.py evaluates (nested groups included). */
export function ConditionGroupEditor({
  group,
  onChange,
  onRemove,
  issues,
  depth = 0,
  path = "root",
}: {
  group: ConditionGroup;
  onChange: (next: ConditionGroup) => void;
  onRemove?: () => void;
  issues: Record<string, string>;
  depth?: number;
  path?: string;
}) {
  const members = group.conditions.length + group.groups.length;
  const update = (patch: Partial<ConditionGroup>) => onChange({ ...group, ...patch });
  return (
    <div className={`vt-group vt-group--depth-${depth}`} role="group" aria-label={depth ? `Nested group, level ${depth}` : "Rule conditions"}>
      <div className="vt-group__head">
        <select aria-label="Group logic" value={group.combinator} onChange={(event) => update({ combinator: event.target.value === "or" ? "or" : "and" })}>
          <option value="and">All of these match (AND)</option>
          <option value="or">Any of these match (OR)</option>
        </select>
        <span className="vt-group__actions">
          <button type="button" className="button button--ghost" onClick={() => update({ conditions: [...group.conditions, emptyCondition()] })}>
            <Plus size={14} />Condition
          </button>
          {depth < MAX_DEPTH && (
            <button type="button" className="button button--ghost" onClick={() => update({ groups: [...group.groups, emptyGroup()] })}>
              <Plus size={14} />Group
            </button>
          )}
          {onRemove && (
            <button type="button" className="icon-button vt-danger-icon" aria-label="Remove group" onClick={onRemove}>
              <Trash2 size={14} />
            </button>
          )}
        </span>
      </div>
      {issues[path] && <p className="vt-field-error">{issues[path]}</p>}
      {group.conditions.map((condition, index) => (
        <ConditionRow
          key={index}
          index={index}
          condition={condition}
          issue={issues[`${path}.c${index}`]}
          canRemove={members > 1 || depth > 0}
          onChange={(next) => update({ conditions: group.conditions.map((item, itemIndex) => (itemIndex === index ? next : item)) })}
          onRemove={() => update({ conditions: group.conditions.filter((_, itemIndex) => itemIndex !== index) })}
        />
      ))}
      {group.groups.map((child, index) => (
        <ConditionGroupEditor
          key={index}
          group={child}
          depth={depth + 1}
          path={`${path}.g${index}`}
          issues={issues}
          onChange={(next) => update({ groups: group.groups.map((item, itemIndex) => (itemIndex === index ? next : item)) })}
          onRemove={() => update({ groups: group.groups.filter((_, itemIndex) => itemIndex !== index) })}
        />
      ))}
    </div>
  );
}
