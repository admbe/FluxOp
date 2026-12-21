import { Bell } from "lucide-react";
import { useCallback, useEffect, useId, useRef, useState } from "react";

import { api } from "../api";
import type { InAppAlert } from "../types";

/**
 * The header bell (F12): new cost anomalies, sources that are not current and
 * budget overruns, from GET /api/alerts. Nothing leaves Flux: there are no
 * emails or webhooks here. "Read" is per browser (localStorage) and keyed by
 * each alert's content-derived id, so an alert comes back only when what it
 * says changes.
 */

const READ_KEY = "flux-alerts-read";
const POLL_MS = 5 * 60_000;

function readIds(): Set<string> {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(READ_KEY) ?? "[]") as unknown;
    return new Set(Array.isArray(parsed) ? parsed.map(String) : []);
  } catch {
    return new Set();
  }
}

function saveIds(ids: Set<string>) {
  try {
    window.localStorage.setItem(READ_KEY, JSON.stringify([...ids]));
  } catch {
    // Storage unavailable: read state lasts for this page view only.
  }
}

export function AlertBell() {
  const [alerts, setAlerts] = useState<InAppAlert[] | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const [read, setRead] = useState<Set<string>>(readIds);
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);

  const load = useCallback((signal?: AbortSignal) => {
    api.alerts({ signal })
      .then((value) => {
        setAlerts(value.alerts);
        setErrors(value.errors);
      })
      .catch(() => {
        // The bell is ambient: a failed poll keeps the last list rather than
        // replacing it with an error; the next poll retries.
      });
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal);
    const timer = window.setInterval(() => load(), POLL_MS);
    const onFocus = () => load();
    window.addEventListener("focus", onFocus);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocus);
    };
  }, [load]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setOpen(false);
      buttonRef.current?.focus();
    };
    const onPointer = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onPointer);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onPointer);
    };
  }, [open]);

  const current = alerts ?? [];
  const unread = current.filter((alert) => !read.has(alert.id));

  function markRead(ids: string[]) {
    // Keep only ids that are still current, so the stored set cannot grow
    // without bound.
    const next = new Set([...read, ...ids].filter((id) => current.some((alert) => alert.id === id)));
    setRead(next);
    saveIds(next);
  }

  const label = unread.length
    ? `Alerts: ${unread.length} unread`
    : "Alerts";

  return (
    <div className="alert-bell" ref={rootRef}>
      <button
        ref={buttonRef}
        type="button"
        className="icon-button alert-bell__button"
        aria-label={label}
        aria-expanded={open}
        aria-controls={panelId}
        title={label}
        onClick={() => setOpen((value) => !value)}
      >
        <Bell size={17} />
        {unread.length > 0 && <span className="alert-bell__count" aria-hidden="true">{unread.length > 9 ? "9+" : unread.length}</span>}
      </button>
      {open && (
        <div className="alert-bell__panel" id={panelId} role="region" aria-label="Alerts">
          <div className="alert-bell__head">
            <strong>Alerts</strong>
            {unread.length > 0 && (
              <button type="button" className="button button--ghost" onClick={() => markRead(current.map((alert) => alert.id))}>
                Mark all read
              </button>
            )}
          </div>
          {alerts === null && <p className="muted">Loading…</p>}
          {alerts !== null && current.length === 0 && <p className="muted">Nothing needs attention.</p>}
          {current.length > 0 && (
            <ul className="alert-bell__list">
              {current.map((alert) => (
                <li key={alert.id} className={read.has(alert.id) ? "is-read" : ""}>
                  <span className={`alert-bell__dot alert-bell__dot--${alert.severity}`} aria-hidden="true" />
                  <a
                    href={alert.href}
                    onClick={() => {
                      markRead([alert.id]);
                      setOpen(false);
                    }}
                  >
                    <strong>{alert.title}</strong>
                    <span>{alert.detail}</span>
                    {!read.has(alert.id) && <span className="visually-hidden"> (unread)</span>}
                  </a>
                </li>
              ))}
            </ul>
          )}
          {errors.length > 0 && (
            <p className="alert-bell__errors">Some checks could not run: {errors.join(", ")}.</p>
          )}
        </div>
      )}
    </div>
  );
}
