import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type DependencyList,
  type Dispatch,
  type SetStateAction,
} from "react";

import { ApiError, isAbortError } from "../api";

/**
 * Shared request lifecycle for page and card data (MVP usability).
 *
 * - One in-flight request per hook: a re-request (dependency change, retry,
 *   refetch) aborts the previous fetch and a stale response can never
 *   overwrite a newer one (ticket check on settle).
 * - Aborts on unmount.
 * - `keepPreviousData` keeps the last good result on screen while a
 *   refetch/poll runs, so filters and polling never flash an empty page.
 *   A later success clears an earlier error automatically.
 * - Errors are normalised to one shape (message, HTTP status, X-Request-Id).
 */

export type RequestStatus = "idle" | "loading" | "success" | "error";

export interface RequestError {
  message: string;
  status: number | null;
  requestId: string | null;
  cause: unknown;
}

const NETWORK_MESSAGE = "Flux could not reach the server. Check the connection and try again.";

export function toRequestError(reason: unknown, fallback = "The request failed."): RequestError {
  if (reason instanceof ApiError) {
    return { message: reason.message || fallback, status: reason.status, requestId: reason.requestId, cause: reason };
  }
  // fetch() rejects with a TypeError when the network or server is unreachable.
  if (reason instanceof TypeError) {
    return { message: NETWORK_MESSAGE, status: null, requestId: null, cause: reason };
  }
  const message = reason instanceof Error ? reason.message : String(reason ?? "");
  return { message: message || fallback, status: null, requestId: null, cause: reason };
}

/** True for 401/403: the reader lacks the role rather than the data being broken. */
export function isPermissionError(error: RequestError | null): boolean {
  return error?.status === 401 || error?.status === 403;
}

export interface UseRequestOptions<T> {
  /** Re-request when any of these change (like useEffect deps). */
  deps?: DependencyList;
  /** Skip the request while false; the hook reports `idle`. */
  enabled?: boolean;
  /** Keep the last successful data while a newer request runs. */
  keepPreviousData?: boolean;
  /** Wait this long after a dependency change before requesting (search boxes). */
  debounceMs?: number;
  initialData?: T | null;
  onSuccess?: (data: T) => void;
}

export interface RequestResult<T> {
  data: T | null;
  error: RequestError | null;
  status: RequestStatus;
  /** A request is running and there is no data to show yet. */
  isLoading: boolean;
  /** Any request is running (including a background refetch over kept data). */
  isFetching: boolean;
  /** Re-run the request through the effect (honours debounce and `enabled`). */
  retry: () => void;
  /** Run the request now, regardless of debounce; resolves when it settles. */
  refetch: () => Promise<void>;
  setData: Dispatch<SetStateAction<T | null>>;
}

export function useRequest<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  options: UseRequestOptions<T> = {},
): RequestResult<T> {
  const {
    deps = [],
    enabled = true,
    keepPreviousData = false,
    debounceMs = 0,
    initialData = null,
    onSuccess,
  } = options;
  const [data, setData] = useState<T | null>(initialData);
  const [error, setError] = useState<RequestError | null>(null);
  const [status, setStatus] = useState<RequestStatus>(enabled ? "loading" : "idle");
  const [isFetching, setIsFetching] = useState(false);
  const [version, setVersion] = useState(0);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const onSuccessRef = useRef(onSuccess);
  onSuccessRef.current = onSuccess;
  const controllerRef = useRef<AbortController | null>(null);
  const sequence = useRef(0);

  const refetch = useCallback((): Promise<void> => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    const ticket = ++sequence.current;
    setIsFetching(true);
    if (keepPreviousData) {
      setStatus((current) => (current === "success" ? current : "loading"));
    } else {
      setData(null);
      setStatus("loading");
    }
    return fetcherRef.current(controller.signal)
      .then((result) => {
        if (ticket !== sequence.current || controller.signal.aborted) return;
        setData(result);
        setError(null);
        setStatus("success");
        onSuccessRef.current?.(result);
      })
      .catch((reason: unknown) => {
        if (isAbortError(reason) || ticket !== sequence.current) return;
        setError(toRequestError(reason));
        setStatus("error");
      })
      .finally(() => {
        if (ticket === sequence.current) setIsFetching(false);
      });
  }, [keepPreviousData]);

  useEffect(() => {
    if (!enabled) return;
    if (debounceMs > 0) {
      const timer = window.setTimeout(() => { void refetch(); }, debounceMs);
      return () => {
        window.clearTimeout(timer);
        controllerRef.current?.abort();
      };
    }
    void refetch();
    return () => controllerRef.current?.abort();
    // `deps` is the caller's dependency list; spreading it is the point.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, version, refetch, debounceMs, ...deps]);

  const retry = useCallback(() => setVersion((value) => value + 1), []);

  return {
    data,
    error,
    status,
    isLoading: isFetching && data === null,
    isFetching,
    retry,
    refetch,
    setData,
  };
}

export interface ActionResult<Args extends unknown[], R> {
  /** Runs the action; resolves with the result, or undefined when it failed. */
  run: (...args: Args) => Promise<R | undefined>;
  /** Re-runs the action with the arguments of the last call. */
  retry: () => void;
  reset: () => void;
  pending: boolean;
  error: RequestError | null;
}

/**
 * Lifecycle for a mutation (review status, lifecycle, acknowledgement).
 * The error stays with the component that owns the hook, so a failed action
 * on one card never replaces the surrounding results.
 */
export function useAction<Args extends unknown[], R>(
  action: (...args: Args) => Promise<R>,
): ActionResult<Args, R> {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<RequestError | null>(null);
  const actionRef = useRef(action);
  actionRef.current = action;
  const lastArgs = useRef<Args | null>(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const run = useCallback(async (...args: Args): Promise<R | undefined> => {
    lastArgs.current = args;
    setPending(true);
    setError(null);
    try {
      return await actionRef.current(...args);
    } catch (reason) {
      if (mounted.current) setError(toRequestError(reason, "The action failed."));
      return undefined;
    } finally {
      if (mounted.current) setPending(false);
    }
  }, []);

  const retry = useCallback(() => {
    if (lastArgs.current) void run(...lastArgs.current);
  }, [run]);

  const reset = useCallback(() => setError(null), []);

  return { run, retry, reset, pending, error };
}
