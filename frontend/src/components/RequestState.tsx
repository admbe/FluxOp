import { AlertTriangle, RefreshCw } from "lucide-react";
import type { ReactNode } from "react";

import type { RequestError } from "../hooks/useRequest";
import { isPermissionError } from "../hooks/useRequest";

import { EmptyState, ErrorPanel, Loading } from "./Ui";

/** Compact failure notice for a card or an action inside one. The
 *  surrounding page keeps its results; only this spot reports the failure. */
export function InlineError({
  error,
  message,
  onRetry,
  retrying = false,
  className = "",
}: {
  error?: RequestError | null;
  message?: string;
  onRetry?: () => void;
  retrying?: boolean;
  className?: string;
}) {
  const text = message ?? error?.message;
  if (!text) return null;
  return (
    <div className={`inline-alert inline-alert--error inline-error ${className}`} role="alert">
      <AlertTriangle size={15} aria-hidden="true" />
      <span className="inline-error__text">
        {text}
        {error?.requestId && <small className="inline-error__request-id"> · Request ID {error.requestId}</small>}
      </span>
      {onRetry && (
        <button type="button" className="button button--ghost" onClick={onRetry} disabled={retrying}>
          <RefreshCw size={13} className={retrying ? "spin" : undefined} aria-hidden="true" />
          {retrying ? "Retrying…" : "Retry"}
        </button>
      )}
    </div>
  );
}

/** Shown above data that is still on screen after a background refresh or
 *  poll failed: the numbers are the last good result, not a live read. */
export function StaleDataNotice({
  error,
  onRetry,
  retrying = false,
}: {
  error: RequestError | null;
  onRetry?: () => void;
  retrying?: boolean;
}) {
  if (!error) return null;
  return (
    <InlineError
      message={`The last refresh failed; showing the previous result. ${error.message}`}
      error={error}
      onRetry={onRetry}
      retrying={retrying}
      className="stale-data-notice"
    />
  );
}

/**
 * Renders the standard states for a page-level request: loading before the
 * first result, an error panel with Retry when there is nothing to show, a
 * permission message for 401/403, an empty state when `isEmpty` says so, and
 * otherwise `children` (with a stale-data notice on top when a refetch over
 * kept data failed).
 */
export function RequestState<T>({
  data,
  error,
  isFetching = false,
  retry,
  isEmpty,
  empty,
  loadingLabel,
  children,
}: {
  data: T | null;
  error: RequestError | null;
  isFetching?: boolean;
  retry: () => void;
  isEmpty?: (data: T) => boolean;
  empty?: ReactNode;
  loadingLabel?: string;
  children: (data: T) => ReactNode;
}) {
  if (data === null) {
    if (error) {
      if (isPermissionError(error)) {
        return (
          <EmptyState
            title="You do not have access to this data"
            description={error.status === 401
              ? "Your session has expired. Sign in again to continue."
              : "Ask a Flux administrator to assign the Flux.Reader or Flux.Admin app role."}
          />
        );
      }
      return <ErrorPanel message={error.message} onRetry={retry} retrying={isFetching} requestId={error.requestId} />;
    }
    return <Loading label={loadingLabel} />;
  }
  if (isEmpty?.(data) && empty) return <>{empty}</>;
  return (
    <>
      {error && <StaleDataNotice error={error} onRetry={retry} retrying={isFetching} />}
      {children(data)}
    </>
  );
}
