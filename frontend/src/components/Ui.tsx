import { AlertCircle, BookOpen, LoaderCircle, RefreshCw, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent, KeyboardEvent, ReactNode } from "react";

import { useDialogFocus } from "../hooks/useDialog";

export function PageHeader({
  eyebrow,
  title,
  description,
  action,
  docsUrl,
}: {
  eyebrow: string;
  title: string;
  description: string;
  action?: ReactNode;
  /** This page's user guide on the docs site, shown as a small "Guide" link
   *  under the description that opens in a new tab. */
  docsUrl?: string;
}) {
  return (
    <header className="page-header">
      <div>
        <span className="eyebrow">{eyebrow}</span>
        <h1>{title}</h1>
        <p>{description}</p>
        {docsUrl && (
          <a
            className="page-guide-link"
            href={docsUrl}
            target="_blank"
            rel="noopener noreferrer"
            title={`Open the ${title} guide in a new tab`}
            aria-label={`${title} guide (opens in a new tab)`}
          >
            <BookOpen size={13} aria-hidden="true" />
            Guide
          </a>
        )}
      </div>
      {action && <div className="page-actions">{action}</div>}
    </header>
  );
}

/** A clickable card is a button for keyboard and screen-reader users too:
 *  it takes focus, announces as a button, and Enter/Space activate it. */
export function Card({
  children,
  className = "",
  onClick,
  style,
  "aria-busy": ariaBusy,
}: {
  children: ReactNode;
  className?: string;
  onClick?: () => void;
  style?: React.CSSProperties;
  "aria-busy"?: boolean;
}) {
  const interactive = onClick
    ? {
        role: "button",
        tabIndex: 0,
        onKeyDown: (event: KeyboardEvent<HTMLElement>) => {
          if (event.target !== event.currentTarget) return;
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            onClick();
          }
        },
      }
    : {};
  return (
    <section className={`card ${className}`} onClick={onClick} style={style} aria-busy={ariaBusy} {...interactive}>
      {children}
    </section>
  );
}

/** Horizontal tab bar. Roving-tabindex plus arrow-key navigation so the
 *  group behaves as one control for keyboard and screen-reader users,
 *  which a row of plain buttons does not. */
export function Tabs<T extends string>({
  tabs,
  active,
  onChange,
  label,
  panels,
}: {
  tabs: { id: T; label: string; badge?: number }[];
  active: T;
  onChange: (id: T) => void;
  label: string;
  /** Tabs whose content is wrapped in a `role="tabpanel"` element with
   *  id `tabpanel-<id>`. Defaults to every tab. A page that renders a tab's
   *  content inline lists only the tabs that have a panel, so no tab points
   *  aria-controls at an element that does not exist. */
  panels?: readonly T[];
}) {
  // Selection and DOM focus must move together: with roving tabindex the
  // previously active button drops to tabIndex -1, so leaving focus on it
  // strands keyboard users and a second arrow press goes nowhere.
  const buttons = useRef<(HTMLButtonElement | null)[]>([]);
  function onKeyDown(event: KeyboardEvent, index: number) {
    const delta = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    const target = delta
      ? (index + delta + tabs.length) % tabs.length
      : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
    if (target < 0) return;
    event.preventDefault();
    onChange(tabs[target].id);
    buttons.current[target]?.focus();
  }
  return (
    <div className="admin-tabs" role="tablist" aria-label={label}>
      {tabs.map((tab, index) => (
        <button
          key={tab.id}
          ref={(element) => { buttons.current[index] = element; }}
          role="tab"
          id={`tab-${tab.id}`}
          aria-selected={tab.id === active}
          aria-controls={!panels || panels.includes(tab.id) ? `tabpanel-${tab.id}` : undefined}
          tabIndex={tab.id === active ? 0 : -1}
          className={`admin-tab${tab.id === active ? " admin-tab--active" : ""}`}
          onClick={() => onChange(tab.id)}
          onKeyDown={(event) => onKeyDown(event, index)}
        >
          {tab.label}
          {tab.badge ? <span className="admin-tab__badge">{tab.badge}</span> : null}
        </button>
      ))}
    </div>
  );
}

export function Loading({ label = "Loading workspace…" }: { label?: string }) {
  return (
    <div className="state-panel" role="status" aria-live="polite">
      <LoaderCircle className="spin" aria-hidden="true" />
      <p>{label}</p>
    </div>
  );
}

/** Full-panel failure state. `onRetry` adds a Retry button; `requestId` is
 *  the server correlation id so support can find the failed call. */
export function ErrorPanel({
  message,
  title = "Something went wrong",
  onRetry,
  retrying = false,
  requestId,
}: {
  message: string;
  title?: string;
  onRetry?: () => void;
  retrying?: boolean;
  requestId?: string | null;
}) {
  return (
    <div className="state-panel state-panel--error" role="alert">
      <AlertCircle aria-hidden="true" />
      <strong>{title}</strong>
      <p>{message}</p>
      {onRetry && (
        <button type="button" className="button button--secondary" onClick={onRetry} disabled={retrying}>
          <RefreshCw size={14} className={retrying ? "spin" : undefined} aria-hidden="true" />
          {retrying ? "Retrying…" : "Retry"}
        </button>
      )}
      {requestId && <small className="state-panel__request-id">Request ID {requestId}</small>}
    </div>
  );
}

/** Modal chrome shared by every overlay dialog: backdrop click and Escape
 *  close it, focus is trapped inside and returned to the opener on close. */
export function Modal({
  label,
  onClose,
  children,
  className = "",
  role = "dialog",
}: {
  label: string;
  onClose: () => void;
  children: ReactNode;
  className?: string;
  role?: "dialog" | "alertdialog";
}) {
  const panelRef = useDialogFocus<HTMLDivElement>(onClose);
  return (
    <div className="rz-overlay" onClick={onClose}>
      <div
        ref={panelRef}
        className={`rz-modal ${className}`}
        role={role}
        aria-modal="true"
        aria-label={label}
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
      >
        {children}
      </div>
    </div>
  );
}

/** Styled stand-in for window.confirm, so a destructive action gets the
 *  same modal chrome as everything else on the page instead of a bare
 *  browser dialog. Escape and backdrop click both cancel. */
export function ConfirmDialog({
  title,
  description,
  confirmLabel = "Confirm",
  danger = false,
  busy = false,
  onConfirm,
  onCancel,
}: {
  title: string;
  description: ReactNode;
  confirmLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Modal label={title} onClose={onCancel} className="rz-modal--confirm" role="alertdialog">
      <div className="rz-modal__head">
        <h2>{title}</h2>
        <button className="icon-button" onClick={onCancel} aria-label="Cancel"><X size={16} /></button>
      </div>
      <p className="muted">{description}</p>
      <div className="rz-modal__actions">
        <button className="button button--secondary" onClick={onCancel} disabled={busy}>Cancel</button>
        <button
          className={danger ? "button button--danger" : "button"}
          onClick={onConfirm}
          disabled={busy}
          data-autofocus
        >
          {busy ? "Working…" : confirmLabel}
        </button>
      </div>
    </Modal>
  );
}

/** Styled stand-in for window.prompt: one text field with validation in the
 *  same modal chrome as ConfirmDialog. Enter saves, Escape and backdrop click
 *  cancel. Focus lands in the field on open, Tab stays inside the dialog, and
 *  focus returns to the opener when it closes. */
export function PromptDialog({
  title,
  description,
  label,
  placeholder,
  initialValue = "",
  confirmLabel = "Save",
  maxLength = 80,
  validate,
  onConfirm,
  onCancel,
}: {
  title: string;
  description?: ReactNode;
  label: string;
  placeholder?: string;
  initialValue?: string;
  confirmLabel?: string;
  /** Longest value accepted, after trimming. */
  maxLength?: number;
  /** Extra rule over the trimmed value: a message when it cannot be saved,
   *  null when it can (for example a duplicate-name check). */
  validate?: (value: string) => string | null;
  onConfirm: (value: string) => void;
  onCancel: () => void;
}) {
  const id = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const formRef = useRef<HTMLFormElement>(null);
  const [value, setValue] = useState(initialValue);
  const [submitted, setSubmitted] = useState(false);
  const trimmed = value.trim();
  const problem = !trimmed
    ? "Enter a name."
    : trimmed.length > maxLength
      ? `Use at most ${maxLength} characters (${trimmed.length} now).`
      : (validate?.(trimmed) ?? null);
  // An empty field only complains once the user tries to save; the other
  // rules read live as the user types.
  const error = problem && (submitted || trimmed) ? problem : null;

  useEffect(() => {
    const opener = document.activeElement;
    inputRef.current?.focus();
    inputRef.current?.select();
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);

  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onCancel]);

  function trapFocus(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key !== "Tab" || !formRef.current) return;
    const focusable = Array.from(
      formRef.current.querySelectorAll<HTMLElement>("input, button:not([disabled])"),
    );
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitted(true);
    if (problem) {
      inputRef.current?.focus();
      return;
    }
    onConfirm(trimmed);
  }

  return (
    <div className="rz-overlay" onClick={onCancel}>
      <form
        ref={formRef}
        className="rz-modal rz-modal--prompt"
        role="dialog"
        aria-modal="true"
        aria-labelledby={`${id}-title`}
        onClick={(event) => event.stopPropagation()}
        onKeyDown={trapFocus}
        onSubmit={submit}
        noValidate
      >
        <div className="rz-modal__head">
          <h2 id={`${id}-title`}>{title}</h2>
          <button type="button" className="icon-button" onClick={onCancel} aria-label="Cancel"><X size={16} /></button>
        </div>
        {description && <p className="muted">{description}</p>}
        <label htmlFor={`${id}-input`}>{label}</label>
        <input
          ref={inputRef}
          id={`${id}-input`}
          type="text"
          value={value}
          placeholder={placeholder}
          autoComplete="off"
          spellCheck={false}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? `${id}-error` : undefined}
          onChange={(event) => setValue(event.target.value)}
        />
        {error && (
          <p id={`${id}-error`} className="rz-modal__error" role="alert">{error}</p>
        )}
        <div className="rz-modal__actions">
          <button type="button" className="button button--secondary" onClick={onCancel}>Cancel</button>
          <button type="submit" className="button">{confirmLabel}</button>
        </div>
      </form>
    </div>
  );
}

export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description: string;
  action?: ReactNode;
}) {
  return (
    <div className="empty-state">
      <span className="empty-orbit" />
      <h3>{title}</h3>
      <p>{description}</p>
      {action}
    </div>
  );
}
