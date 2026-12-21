import { CornerDownLeft, Search } from "lucide-react";
import { useEffect, useId, useMemo, useState } from "react";

import { useDialogFocus } from "../hooks/useDialog";

export type PaletteCommand = {
  id: string;
  label: string;
  group: string;
  /** Extra words the filter matches (not shown). */
  keywords?: string;
  run: () => void;
};

/** Every whitespace-separated term must appear in the label, group or keywords. */
export function matchCommands(commands: PaletteCommand[], query: string): PaletteCommand[] {
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return commands;
  return commands.filter((command) => {
    const haystack = `${command.label} ${command.group} ${command.keywords ?? ""}`.toLowerCase();
    return terms.every((term) => haystack.includes(term));
  });
}

/**
 * Ctrl/Cmd+K command palette: jump to any page or report tab, or search the
 * inventory. A modal dialog (focus trapped, Escape closes, focus returns to
 * the opener) with the ARIA combobox + listbox pattern.
 */
export function CommandPalette({
  open,
  onClose,
  commands,
  searchCommand,
}: {
  open: boolean;
  onClose: () => void;
  commands: PaletteCommand[];
  /** Builds the free-text command shown when the query matches nothing
   *  better, e.g. "Search inventory for …". */
  searchCommand?: (query: string) => PaletteCommand | null;
}) {
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const listId = useId();
  const dialogRef = useDialogFocus<HTMLDivElement>(onClose, { active: open });

  const results = useMemo(() => {
    const matched = matchCommands(commands, query);
    const extra = query.trim() && searchCommand ? searchCommand(query.trim()) : null;
    return extra ? [...matched, extra] : matched;
  }, [commands, query, searchCommand]);

  useEffect(() => {
    if (!open) {
      setQuery("");
      setActive(0);
    }
  }, [open]);
  useEffect(() => { setActive(0); }, [query]);

  if (!open) return null;

  function run(command: PaletteCommand | undefined) {
    if (!command) return;
    onClose();
    command.run();
  }

  function onKeyDown(event: React.KeyboardEvent<HTMLInputElement>) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActive((index) => (results.length ? (index + 1) % results.length : 0));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setActive((index) => (results.length ? (index - 1 + results.length) % results.length : 0));
    } else if (event.key === "Enter") {
      event.preventDefault();
      run(results[active]);
    }
  }

  const activeId = results[active] ? `${listId}-${active}` : undefined;
  return (
    <div className="command-palette-scrim" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div
        ref={dialogRef}
        className="command-palette"
        role="dialog"
        aria-modal="true"
        aria-label="Command palette"
        tabIndex={-1}
      >
        <div className="command-palette__search">
          <Search size={16} aria-hidden="true" />
          <input
            data-autofocus
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={onKeyDown}
            placeholder="Go to a page or report, or search the inventory…"
            role="combobox"
            aria-expanded="true"
            aria-controls={listId}
            aria-activedescendant={activeId}
            aria-autocomplete="list"
            aria-label="Command"
          />
          <kbd>Esc</kbd>
        </div>
        <ul className="command-palette__list" id={listId} role="listbox" aria-label="Commands">
          {results.map((command, index) => (
            <li
              key={command.id}
              id={`${listId}-${index}`}
              role="option"
              aria-selected={index === active}
              className={`command-palette__item${index === active ? " command-palette__item--active" : ""}`}
              onMouseMove={() => setActive(index)}
              onMouseDown={(event) => { event.preventDefault(); run(command); }}
            >
              <span>{command.label}</span>
              <small>{command.group}</small>
              {index === active && <CornerDownLeft size={14} aria-hidden="true" />}
            </li>
          ))}
          {!results.length && <li className="command-palette__empty">No matching page or report.</li>}
        </ul>
      </div>
    </div>
  );
}
