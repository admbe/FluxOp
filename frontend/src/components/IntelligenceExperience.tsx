import {
  AlertTriangle,
  Bot,
  Check,
  ChevronRight,
  Copy,
  Eraser,
  ExternalLink,
  LoaderCircle,
  Maximize2,
  Minimize2,
  Send,
  Shuffle,
  Sparkles,
  ThumbsDown,
  ThumbsUp,
  X,
} from "lucide-react";
import {
  Suspense,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

import { api, isAbortError } from "../api";
import { announceActivity } from "../busy";
import { lazyPage } from "../chunkReload";
import { envelopeChips, envelopeToAssistantContext, useContextEnvelope } from "../context";
import { relativeTime, titleCase } from "../format";
import { useDialogFocus } from "../hooks/useDialog";
import {
  answerToMarkdown,
  copyText,
  downloadAnswerExport,
  type AnswerExportBlock,
  type AnswerExportFormat,
} from "../intelligenceExport";
import { pickSuggestions } from "../intelligencePrompts";
import { useChartColors } from "../theme";
import type {
  IntelligenceChartBlock,
  IntelligenceConversationEntry,
  IntelligencePromptSource,
  IntelligenceReview,
  IntelligenceResponse,
  IntelligenceStatus,
  Page,
} from "../types";

import { ErrorBoundary } from "./ErrorBoundary";

// Recharts (~480 kB) loads only when an answer actually contains a chart;
// the Ask Flux panel itself is part of the app shell.
const IntelligenceChartPlot = lazyPage(() => import("./IntelligenceChartPlot"));

function BlockLoading({ label }: { label: string }) {
  return (
    <p className="intelligence-block-loading" role="status" aria-live="polite">
      <LoaderCircle className="spin" size={14} aria-hidden="true" />
      {label}
    </p>
  );
}

const PROGRESS_LABELS = [
  "Selecting governed evidence…",
  "Retrieving cost, inventory, and policy facts…",
  "Checking source coverage and freshness…",
  "Analyzing the governed evidence…",
  "Validating and formatting the response…",
];

function performanceBottleneck(performance: IntelligenceResponse["performance"]) {
  const stages = [
    ["AI analysis", performance.modelMs],
    ["Governed tools", performance.governedToolMs],
    ["DuckDB / reports", performance.databaseMs],
    ["App orchestration", performance.applicationMs],
    ["Response validation", performance.validationMs],
    ["Network + ingress", performance.transportAndIngressMs ?? 0],
    ["Browser render", performance.clientRenderMs ?? 0],
  ] as const;
  return stages.reduce((largest, current) => current[1] > largest[1] ? current : largest);
}

export type IntelligenceController = {
  page: Page;
  entries: IntelligenceConversationEntry[];
  status: IntelligenceStatus | null;
  busy: boolean;
  progressLabel: string;
  error: string;
  modelProfile: "fast" | "benchmark";
  setModelProfile: (value: "fast" | "benchmark") => void;
  ask: (
    question: string,
    profile?: "fast" | "benchmark",
    source?: IntelligencePromptSource,
  ) => Promise<void>;
  cancel: () => void;
  clear: () => void;
  feedback: (
    requestId: string,
    rating: "helpful" | "not_helpful",
  ) => Promise<void>;
};

export function useIntelligenceConversation(page: Page): IntelligenceController {
  const { envelope } = useContextEnvelope();
  const [entries, setEntries] = useState<IntelligenceConversationEntry[]>([]);
  const [status, setStatus] = useState<IntelligenceStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [modelProfile, setModelProfile] = useState<"fast" | "benchmark">("fast");
  const [progressStep, setProgressStep] = useState(0);
  // Real progress from the SSE stream (#76); the timed labels below are the
  // fallback until the first event lands.
  const [liveProgress, setLiveProgress] = useState<string | null>(null);
  const restoredRef = useRef(false);
  // AbortController for the in-flight analysis so the composer can offer
  // Cancel instead of locking the UI for the whole Deep-analysis run.
  const askAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!busy) {
      setProgressStep(0);
      return;
    }
    const timer = window.setInterval(() => {
      setProgressStep((current) => Math.min(current + 1, PROGRESS_LABELS.length - 1));
    }, 3_500);
    return () => window.clearInterval(timer);
  }, [busy]);

  function refreshStatus() {
    api.intelligenceStatus().then(setStatus).catch((e: unknown) => {
      const msg = e instanceof Error ? e.message : String(e ?? "Unknown error");
      setError(`Intelligence status unavailable: ${msg}`);
      void api.postClientError("intelligence-status", e);
    });
  }

  useEffect(refreshStatus, []);

  // Restore the last completed exchange after a refresh (#77): transcripts
  // already persist server-side; without this the panel forgot everything.
  useEffect(() => {
    if (restoredRef.current) return;
    restoredRef.current = true;
    const ac = new AbortController();
    api.intelligenceConversation({ signal: ac.signal }).then((conversation) => {
      if (ac.signal.aborted) return;
      const messages = conversation.messages ?? [];
      const response = conversation.response;
      if (!messages.length || !response) return;
      setEntries((current) => {
        if (current.length) return current;
        const restored: IntelligenceConversationEntry[] = messages.map((message) => ({
          id: crypto.randomUUID(),
          role: message.role,
          content: message.content,
        }));
        restored.push({
          id: conversation.requestId || crypto.randomUUID(),
          role: "assistant",
          content: response.summary || "",
          response,
        });
        return restored;
      });
    }).catch(() => {
      // No stored conversation (or an older backend) — start empty.
    });
    return () => ac.abort();
  }, []);

  function progressFromEvent(event: Record<string, unknown>): string | null {
    const stage = String(event.stage || "");
    if (stage === "model") {
      const pass = Number(event.call) || 1;
      return pass > 1 ? `AI analysis · pass ${pass}…` : "Analyzing with the governed evidence…";
    }
    if (stage === "tool") return `Running governed tool: ${String(event.name || "…")}…`;
    if (stage === "tool_done") {
      const seconds = (Number(event.durationMs) || 0) / 1000;
      return `${String(event.name || "tool")} returned in ${seconds.toFixed(1)}s`;
    }
    if (stage === "validating") return "Validating and formatting the response…";
    return null;
  }

  async function ask(
    question: string,
    profile?: "fast" | "benchmark",
    source: IntelligencePromptSource = "typed",
  ) {
    const content = question.trim();
    if (!content || busy) return;
    // A caller-supplied profile (Review with Flux forces Deep analysis)
    // must apply to THIS request; setModelProfile alone would only affect
    // the next one. The state update keeps the toolbar select honest.
    const effectiveProfile = profile ?? modelProfile;
    if (profile && profile !== modelProfile) setModelProfile(profile);
    const userEntry: IntelligenceConversationEntry = {
      id: crypto.randomUUID(),
      role: "user",
      content,
    };
    const next = [...entries, userEntry];
    setEntries(next);
    setBusy(true);
    setProgressStep(0);
    announceActivity("intelligence", true);
    setError("");
    const askAbort = new AbortController();
    askAbortRef.current = askAbort;
    const clientStarted = performance.now();
    try {
      const context = envelopeToAssistantContext(envelope);
      if (page === "cost-analysis") {
        const params = new URLSearchParams(window.location.hash.split("?")[1] ?? "");
        for (const key of ["currency", "serviceName", "resourceGroup", "region", "resourceId"]) {
          const value = params.get(key);
          if (value) context.filters[key] = value;
        }
      }
      const response = await api.intelligenceChatStream(
        next.map((entry) => ({
          role: entry.role,
          content: entry.response?.summary || entry.content,
        })),
        { page, promptSource: source, ...context },
        effectiveProfile,
        (event) => {
          const label = progressFromEvent(event);
          if (label) setLiveProgress(label);
        },
        { signal: askAbort.signal },
      );
      const responseReceived = performance.now();
      const clientRoundTripMs = Math.round(responseReceived - clientStarted);
      response.performance.clientRoundTripMs = clientRoundTripMs;
      response.performance.transportAndIngressMs = Math.max(
        0,
        clientRoundTripMs - response.performance.durationMs,
      );
      if (!String(response.summary || "").trim() && response.blocks?.length) {
        const firstMarkdown = response.blocks.find((block) => block.type === "markdown");
        const firstText = String(firstMarkdown && "content" in firstMarkdown ? firstMarkdown.content : "").trim();
        if (firstText) response.summary = firstText.split("\n")[0].slice(0, 300);
      }
      if (!String(response.summary || "").trim()) {
        response.summary = "Flux returned an answer without a summary — see details below.";
      }
      setEntries((current) => [
        ...current,
        {
          id: response.requestId,
          role: "assistant",
          content: response.summary,
          response,
        },
      ]);
      requestAnimationFrame(() => {
        const clientRenderMs = Math.round(performance.now() - responseReceived);
        const clientEndToEndMs = Math.round(performance.now() - clientStarted);
        setEntries((current) => current.map((entry) => {
          if (entry.id !== response.requestId || !entry.response) return entry;
          return {
            ...entry,
            response: {
              ...entry.response,
              performance: {
                ...entry.response.performance,
                clientRenderMs,
                clientEndToEndMs,
              },
            },
          };
        }));
        api.intelligencePerformance(
          response.requestId,
          clientRoundTripMs,
          clientRenderMs,
          clientEndToEndMs,
        ).then(refreshStatus).catch((e: unknown) => {
          void api.postClientError("intelligence-performance", e);
        });
      });
    } catch (reason) {
      if (isAbortError(reason)) {
        // Cancelled by the user: keep the question, drop the busy state
        // without an error banner.
      } else {
        setError(reason instanceof Error ? reason.message : "Flux Intelligence could not answer.");
      }
    } finally {
      askAbortRef.current = null;
      setBusy(false);
      setLiveProgress(null);
      announceActivity("intelligence", false);
    }
  }

  function cancel() {
    askAbortRef.current?.abort();
  }

  async function feedback(
    requestId: string,
    rating: "helpful" | "not_helpful",
  ) {
    try {
      await api.intelligenceFeedback(requestId, rating);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Feedback could not be saved.");
    }
  }

  return {
    page,
    entries,
    status,
    busy,
    progressLabel: liveProgress ?? PROGRESS_LABELS[progressStep],
    error,
    modelProfile,
    setModelProfile,
    ask,
    cancel,
    clear: () => {
      setEntries([]);
      setError("");
    },
    feedback,
  };
}
type AnswerExportContext = { requestId: string; question: string };

/** CSV / XLSX download for one table or chart block of an answer. */
function AnswerExportActions({
  block,
  context,
  label,
}: {
  block: AnswerExportBlock;
  context: AnswerExportContext;
  label: string;
}) {
  const [busy, setBusy] = useState<AnswerExportFormat | null>(null);
  const [error, setError] = useState("");
  async function run(format: AnswerExportFormat) {
    if (busy) return;
    setBusy(format);
    setError("");
    try {
      await downloadAnswerExport(block, format, context);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Export failed.");
      void api.postClientError("intelligence-export", reason);
    } finally {
      setBusy(null);
    }
  }
  return (
    <span className="intelligence-export-actions" role="group" aria-label={`Export ${label}`}>
      {(["csv", "xlsx"] as const).map((format) => (
        <button
          key={format}
          type="button"
          onClick={() => run(format)}
          disabled={busy !== null}
          aria-busy={busy === format}
          aria-label={`Download ${label} as ${format.toUpperCase()}`}
          title={`Download ${label} as ${format.toUpperCase()}`}
        >
          {format.toUpperCase()}
        </button>
      ))}
      {error && <em role="alert">{error}</em>}
    </span>
  );
}

/** Copies the whole answer as Markdown; the label confirms for two seconds. */
function CopyMarkdownButton({ response, question }: { response: IntelligenceResponse; question: string }) {
  const [state, setState] = useState<"idle" | "copied" | "failed">("idle");
  useEffect(() => {
    if (state === "idle") return;
    const timer = window.setTimeout(() => setState("idle"), 2000);
    return () => window.clearTimeout(timer);
  }, [state]);
  return (
    <button
      type="button"
      className="intelligence-copy"
      onClick={() => {
        copyText(answerToMarkdown(response, question))
          .then(() => setState("copied"))
          .catch(() => setState("failed"));
      }}
      aria-label="Copy answer as Markdown"
      title="Copy answer as Markdown"
      aria-live="polite"
    >
      {state === "copied" ? <Check size={12} /> : <Copy size={12} />}
      {state === "copied" ? "Copied" : state === "failed" ? "Copy failed" : "Copy Markdown"}
    </button>
  );
}

function IntelligenceChart({
  block,
  exportContext,
}: {
  block: IntelligenceChartBlock;
  exportContext?: AnswerExportContext;
}) {
  return (
    <section className="intelligence-chart">
      <header>
        <h4>{block.title}</h4>
        {exportContext && block.data?.length > 0 && (
          <AnswerExportActions
            block={{ kind: "chart", title: block.title, xKey: block.xKey, yKeys: block.yKeys, data: block.data }}
            context={exportContext}
            label={block.title ? `chart "${block.title}"` : "chart"}
          />
        )}
      </header>
      <div>
        <Suspense fallback={<BlockLoading label="Loading chart…" />}>
          <IntelligenceChartPlot block={block} />
        </Suspense>
      </div>
    </section>
  );
}

function MermaidDiagram({ title, content }: { title: string; content: string }) {
  const chart = useChartColors();
  const id = `flux-mermaid-${useId().replace(/[^a-zA-Z0-9]/g, "")}`;
  const ref = useRef<HTMLDivElement>(null);
  const [error, setError] = useState("");
  const [rendering, setRendering] = useState(true);

  useEffect(() => {
    let active = true;
    setRendering(true);
    // Mermaid and its diagram/KaTeX chunks load only when an answer has a diagram.
    import("mermaid")
      .then(async ({ default: mermaid }) => {
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: "strict",
          theme: "base",
          themeVariables: {
            background: chart.background,
            primaryColor: chart.surface,
            primaryTextColor: chart.text,
            primaryBorderColor: chart.primary,
            secondaryColor: chart.series[1],
            tertiaryColor: chart.series[2],
            lineColor: chart.muted,
            textColor: chart.text,
            edgeLabelBackground: chart.surface,
            fontFamily: "Inter, Segoe UI Variable, Segoe UI, sans-serif",
          },
          flowchart: { htmlLabels: false },
        });
        const result = await mermaid.render(id, content);
        if (active && ref.current) ref.current.innerHTML = result.svg;
      })
      .catch(() => {
        if (active) setError("This diagram could not be rendered.");
      })
      .finally(() => {
        if (active) setRendering(false);
      });
    return () => {
      active = false;
    };
  }, [chart, content, id]);

  return (
    <section className="intelligence-mermaid">
      <h4>{title}</h4>
      {error ? <p>{error}</p> : (
        <>
          {rendering && <BlockLoading label="Rendering diagram…" />}
          <div ref={ref} />
        </>
      )}
    </section>
  );
}

/** One Markdown block; every table in it gets its own CSV/XLSX actions. */
function MarkdownAnswerBlock({
  content,
  exportContext,
}: {
  content: string;
  exportContext: AnswerExportContext;
}) {
  // Memoized so re-renders of the answer (the render-timing update, a
  // rating) do not remount the export toolbars mid-download.
  const components = useMemo<Components>(() => ({
    a: ({ children, ...props }) => (
      <a {...props} target="_blank" rel="noreferrer">{children}</a>
    ),
    table: ({ children, node }) => {
      // The table's own Markdown source, sliced by the parser's position,
      // is what the export parses; a block sent whole falls back to its
      // first table.
      const start = node?.position?.start.offset;
      const end = node?.position?.end.offset;
      const markdown = typeof start === "number" && typeof end === "number"
        ? content.slice(start, end)
        : content;
      return (
        <div className="intelligence-table-block">
          <div className="intelligence-table-tools">
            <AnswerExportActions
              block={{ kind: "table", markdown, tableIndex: 0 }}
              context={exportContext}
              label="table"
            />
          </div>
          <div className="intelligence-table-scroll"><table>{children}</table></div>
        </div>
      );
    },
  }), [content, exportContext]);
  return (
    <div className="intelligence-markdown">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
        {content}
      </ReactMarkdown>
    </div>
  );
}

function ResponseContent({
  response,
  question = "",
  onAsk,
  onFeedback,
}: {
  response: IntelligenceResponse;
  /** The user message this answer replied to; recorded in export metadata. */
  question?: string;
  onAsk: (value: string) => void;
  onFeedback: (rating: "helpful" | "not_helpful") => void;
}) {
  const [rated, setRated] = useState(false);
  const exportContext = useMemo<AnswerExportContext>(
    () => ({ requestId: response.requestId, question }),
    [response.requestId, question],
  );
  const endToEndMs = (
    response.performance.clientEndToEndMs
    ?? response.performance.clientRoundTripMs
    ?? response.performance.durationMs
  );
  // Expected, self-resolving gaps first: telemetry evidence windows still
  // accumulating and billing-finalization lag are working as designed, and
  // labelling them "degraded" tells the reader something is broken when
  // nothing needs their attention. Only unmatched coverage language falls
  // through to the needs-attention tone.
  const limitations = response.limitations.flatMap((item) => item
    .split(/(?=(?:Partial coverage:|FOCUS charge evidence|[\w-]+ cost collection failed))/i)
    .map((part) => part.trim())
    .filter(Boolean));
  // "Flagged for review" is reserved for policy flags: limitations that begin
  // "Review flag:" (a content-filter stop, or a declined read-only,
  // credential, SQL, or data-access portion). The server strips that prefix
  // from any other model-authored limitation, so an assumed scope, a
  // clarifying question, or a derived measure never lands under this heading.
  const reviewLimitations = limitations.filter((item) => /^review flag:/i.test(item));
  const expectedLimitations = limitations.filter((item) =>
    !reviewLimitations.includes(item)
    && /\b(warming[ -]?up|not finalized|finaliz\w* (24|48|hour|late)|lands? 24|24-48 hours|evidence window|more evidence|accumulat)\b/i.test(item),
  );
  const criticalLimitations = limitations.filter(
    (item) =>
      !reviewLimitations.includes(item)
      && !expectedLimitations.includes(item)
      && (/^coverage action needed:/i.test(item)
        || /\b(HTTP\s*(401|403|429)|authorization|authentication|failed|unavailable)\b/i.test(item)),
  );
  // Coverage language is an evidence caveat, not a policy flag.
  const coverageLimitations = limitations.filter((item) =>
    !reviewLimitations.includes(item)
    && !expectedLimitations.includes(item)
    && !criticalLimitations.includes(item)
    && /\b(coverage|missing|partial|stale|retained)\b/i.test(item),
  );
  const otherLimitations = limitations.filter(
    (item) =>
      !reviewLimitations.includes(item)
      && !expectedLimitations.includes(item)
      && !criticalLimitations.includes(item)
      && !coverageLimitations.includes(item),
  );
  const bottleneck = performanceBottleneck(response.performance);
  const limitationPanel = (
    items: string[],
    tone: "standard" | "critical" | "review" | "coverage" | "expected" = "standard",
  ) => items.length > 0 && (
    <div className={`intelligence-limitations intelligence-limitations--${tone}`}>
      <AlertTriangle size={14} />
      <div>
        <strong>
          {tone === "critical"
            ? "Coverage needs attention"
            : tone === "review"
              ? "Flagged for review"
              : tone === "coverage"
                ? "Coverage caveats"
                : tone === "expected"
                  ? "Expected data lag · no action needed"
                  : "Limitations"}
        </strong>
        {items.map((item) => <span key={item}>{item}</span>)}
      </div>
    </div>
  );
  return (
    <>
      {endToEndMs >= 20_000 && (
        <div className="intelligence-slow-notice">
          <AlertTriangle size={14} />
          <span>
            <strong>Slow response detected</strong>
            {bottleneck[0]} was the largest measured stage at {(bottleneck[1] / 1000).toFixed(1)}s of {(endToEndMs / 1000).toFixed(1)}s end to end.
          </span>
        </div>
      )}
      {limitationPanel(criticalLimitations, "critical")}
      {limitationPanel(expectedLimitations, "expected")}
      {limitationPanel(reviewLimitations, "review")}
      {(response.blocks.length === 0 || response.blocks.every((block) => !String("content" in block ? block.content : "").trim())) && (
        <div className="intelligence-markdown">
          <p>
            {response.summary && response.summary !== "No answer was returned." ? response.summary : "Flux did not return a written answer. The governed sources below show what was retrieved; try asking again."}
          </p>
        </div>
      )}
      {response.blocks.map((block, index) => {
        if (block.type === "chart") return <IntelligenceChart key={index} block={block} exportContext={exportContext} />;
        if (block.type === "mermaid") {
          return <MermaidDiagram key={index} title={block.title} content={block.content} />;
        }
        const content = block.content.trim();
        if (!content) return null;
        return <MarkdownAnswerBlock key={index} content={content} exportContext={exportContext} />;
      })}
      {(response.facts.length > 0 || response.interpretations.length > 0) && (
        <div className="intelligence-evidence">
          {response.facts.length > 0 && (
            <div>
              <strong>Retrieved facts</strong>
              <ul>{response.facts.map((item) => <li key={item}>{item}</li>)}</ul>
            </div>
          )}
          {response.interpretations.length > 0 && (
            <div>
              <strong>Interpretation</strong>
              <ul>{response.interpretations.map((item) => <li key={item}>{item}</li>)}</ul>
            </div>
          )}
        </div>
      )}
      {limitationPanel(otherLimitations)}
      {response.sources.length > 0 && (
        <details className="intelligence-sources">
          <summary>Governed sources ({response.sources.length})</summary>
          {response.sources.map((source, index) => (
            <p key={`${source.tool}-${index}`}><code>{source.tool}</code> {source.description}</p>
          ))}
        </details>
      )}
      {(response.actions || []).length > 0 && (
        <div className="intelligence-actions">
          {(response.actions || []).map((action) => (
            <a key={`${action.href}-${action.label}`} href={action.href}>
              <span><strong>{action.label}</strong>{action.description}</span>
              <ExternalLink size={14} />
            </a>
          ))}
        </div>
      )}
      {response.followUps.length > 0 && (
        <div className="intelligence-followups">
          {response.followUps.map((item) => (
            <button key={item} onClick={() => onAsk(item)}>
              {item}<ChevronRight size={13} />
            </button>
          ))}
        </div>
      )}
      <details className="intelligence-performance">
        <summary>Performance · {(endToEndMs / 1000).toFixed(1)}s end to end</summary>
        <div>
          <span><strong>AI analysis</strong>{(response.performance.modelMs / 1000).toFixed(2)}s · {response.performance.modelCallCount} call{response.performance.modelCallCount === 1 ? "" : "s"}</span>
          {response.performance.answerFirstRetry && (
            <span><strong>Answer first</strong>Retried once to answer with stated defaults instead of asking</span>
          )}
          <span><strong>Governed tools</strong>{(response.performance.governedToolMs / 1000).toFixed(2)}s · {response.performance.toolCallCount} call{response.performance.toolCallCount === 1 ? "" : "s"}</span>
          <span><strong>Tool cache</strong>{response.performance.toolCacheHits || 0} hit{response.performance.toolCacheHits === 1 ? "" : "s"}</span>
          <span><strong>DuckDB / reports</strong>{(response.performance.databaseMs / 1000).toFixed(2)}s</span>
          <span><strong>App orchestration</strong>{(response.performance.applicationMs / 1000).toFixed(2)}s</span>
          <span><strong>Response validation</strong>{(response.performance.validationMs / 1000).toFixed(2)}s</span>
          <span><strong>Network + ingress</strong>{response.performance.transportAndIngressMs === undefined ? "Collecting…" : `${(response.performance.transportAndIngressMs / 1000).toFixed(2)}s`}</span>
          <span><strong>Browser render</strong>{response.performance.clientRenderMs === undefined ? "Collecting…" : `${(response.performance.clientRenderMs / 1000).toFixed(2)}s`}</span>
          <span><strong>Response format</strong>{({
            structured: "Structured",
            structured_repair: "Structured after one repair",
            plain_text: "Plain-text fallback",
            plain_text_review: "Plain text · flagged for review",
            structured_review: "Structured · flagged for review",
            synthesized: "Governed tool results listed · no written answer",
          } as Record<string, string>)[response.performance.responseMode ?? "structured"] ?? "Structured"}</span>
          <span><strong>Rill</strong>Not in this request path</span>
        </div>
        {response.performance.toolDurations.length > 0 && (
          <ul>
            {response.performance.toolDurations.map((item, index) => (
              <li key={`${item.name}-${index}`}><code>{item.name}</code> {(item.durationMs / 1000).toFixed(2)}s · {item.dataPath}{item.cacheHit ? " · cached" : ""}</li>
            ))}
          </ul>
        )}
      </details>
      <div className="intelligence-rating">
        <CopyMarkdownButton response={response} question={question} />
        <span>
          {(endToEndMs / 1000).toFixed(1)}s
          {" · "}
          {response.performance.toolCallCount} governed tool
          {response.performance.toolCallCount === 1 ? "" : "s"}
        </span>
        {!rated ? (
          <>
            <button aria-label="Helpful response" onClick={() => { onFeedback("helpful"); setRated(true); }}><ThumbsUp size={13} /></button>
            <button aria-label="Not helpful response" onClick={() => { onFeedback("not_helpful"); setRated(true); }}><ThumbsDown size={13} /></button>
          </>
        ) : <span><Check size={12} /> Feedback saved</span>}
      </div>
    </>
  );
}

export function IntelligenceConversation({
  controller,
  compact = false,
}: {
  controller: IntelligenceController;
  compact?: boolean;
}) {
  const [question, setQuestion] = useState("");
  // Drawn once per mount so the set stays put while the user reads it, and
  // redrawn on clear or on demand.
  const [suggestions, setSuggestions] = useState(() => pickSuggestions(controller.page));
  const endRef = useRef<HTMLDivElement>(null);
  // Braced body, not an implicit return: scrollIntoView's return value must
  // not become the effect cleanup. Browsers with a patched scrollIntoView
  // (smooth-scroll extensions return a Promise) made React call that value
  // as the cleanup when entries.length changed -- i.e. the moment a first
  // message was added -- crashing the workspace with "V is not a function"
  // at commitHookEffectListUnmount (prod incident 2026-08-01).
  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [
    controller.entries.length,
    controller.busy,
  ]);

  function submit(event: FormEvent) {
    event.preventDefault();
    const value = question;
    setQuestion("");
    controller.ask(value);
  }

  return (
    <div className={`intelligence-conversation ${compact ? "intelligence-conversation--compact" : ""}`}>
      <div className="intelligence-toolbar">
        <label>
          Model
          <select
            value={controller.modelProfile}
            onChange={(event) => controller.setModelProfile(event.target.value as "fast" | "benchmark")}
            disabled={controller.busy}
          >
            <option value="fast">Fast · default</option>
            <option value="benchmark">Deep analysis</option>
          </select>
        </label>
        <button
          className="icon-button"
          onClick={() => {
            controller.clear();
            setSuggestions(pickSuggestions(controller.page));
          }}
          title="Clear visible conversation"
          aria-label="Clear visible conversation"
        >
          <Eraser size={16} />
        </button>
      </div>
      <div className="intelligence-thread">
        {controller.entries.length === 0 && (
          <div className="intelligence-welcome">
            <span><Sparkles size={19} /></span>
            <h3>Ask Flux about your cloud estate</h3>
            <p>Answers use authenticated, governed Flux APIs. The model cannot query Azure, Rill, DuckDB, or SQL directly.</p>
            <div>
              {suggestions.map((item) => (
                <button key={item} onClick={() => controller.ask(item, undefined, "suggested")}>
                  {item}<ChevronRight size={13} />
                </button>
              ))}
            </div>
            <button
              className="intelligence-shuffle"
              onClick={() => setSuggestions(pickSuggestions(controller.page))}
            >
              <Shuffle size={12} />Show me other questions
            </button>
          </div>
        )}
        {controller.entries.map((entry, index) => (
          <article key={entry.id} className={`intelligence-message intelligence-message--${entry.role}`}>
            <header>
              {entry.role === "assistant" ? <Sparkles size={14} /> : <span>You</span>}
              {entry.role === "assistant" && <span>Flux Intelligence</span>}
            </header>
            {entry.response ? (
              <ResponseContent
                response={entry.response}
                question={
                  controller.entries.slice(0, index).reverse().find((item) => item.role === "user")?.content ?? ""
                }
                onAsk={(value) => controller.ask(value, undefined, "follow-up")}
                onFeedback={(rating) => controller.feedback(entry.response!.requestId, rating)}
              />
            ) : <p>{entry.content}</p>}
          </article>
        ))}
        {controller.busy && (
          <article className="intelligence-message intelligence-message--assistant intelligence-thinking">
            <header><Bot size={14} /><span>Flux Intelligence</span></header>
            <p>{controller.progressLabel}</p>
          </article>
        )}
        {controller.error && <div className="inline-alert inline-alert--error">{controller.error}</div>}
        <div ref={endRef} />
      </div>
      <form className="intelligence-composer" onSubmit={submit}>
        <textarea
          value={question}
          onChange={(event) => setQuestion(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
          placeholder="Ask about cost, usage, anomalies, governance, or opportunities…"
          aria-label="Ask Flux a question"
          maxLength={12000}
          rows={compact ? 2 : 3}
          disabled={controller.busy || !controller.status?.configured}
          data-autofocus
        />
        <button type="submit" disabled={controller.busy || !question.trim() || !controller.status?.configured} aria-label="Send">
          <Send size={17} />
        </button>
        {controller.busy && (
          <button type="button" className="button button--secondary" onClick={controller.cancel} aria-label="Cancel analysis">
            Cancel
          </button>
        )}
      </form>
      <footer className="intelligence-disclaimer">
        AI may make mistakes · read-only · prompts and replies retained for {controller.status?.transcriptRetentionDays || 30} days
      </footer>
    </div>
  );
}

export function IntelligencePanel({
  open,
  onClose,
  onOpenWorkspace,
  controller,
}: {
  open: boolean;
  onClose: () => void;
  onOpenWorkspace: () => void;
  controller: IntelligenceController;
}) {
  if (!open) return null;
  return <IntelligencePanelDialog onClose={onClose} onOpenWorkspace={onOpenWorkspace} controller={controller} />;
}

/** The open panel is a modal side drawer: focus lands in the composer,
 *  Tab stays inside, Escape closes, and focus returns to the Ask Flux
 *  button (or whatever opened it) on close. */
function IntelligencePanelDialog({
  onClose,
  onOpenWorkspace,
  controller,
}: {
  onClose: () => void;
  onOpenWorkspace: () => void;
  controller: IntelligenceController;
}) {
  const panelRef = useDialogFocus<HTMLElement>(onClose);
  return (
    <>
      <button className="intelligence-panel-scrim" onClick={onClose} aria-label="Close Flux Intelligence" tabIndex={-1} />
      <aside className="intelligence-panel" ref={panelRef} role="dialog" aria-modal="true" aria-label="Ask Flux" tabIndex={-1}>
        <GroundingChips />
        <header>
          <div><Sparkles size={17} /><strong>Ask Flux</strong><span>Read-only</span></div>
          <div>
            <button className="icon-button" onClick={onOpenWorkspace} title="Open Intelligence Workspace" aria-label="Open Intelligence Workspace"><Maximize2 size={16} /></button>
            <button className="icon-button" onClick={onClose} title="Close" aria-label="Close Ask Flux"><X size={18} /></button>
          </div>
        </header>
        {!controller.status?.configured && (
          <div className="intelligence-notice">
            <AlertTriangle size={15} />
            <span>Flux Intelligence is not configured. Governed reporting remains available elsewhere in Flux.</span>
          </div>
        )}
        {/* Scoped to the conversation content, not the whole drawer: a
            render crash here (a malformed chart or table in a response)
            must not take the header/close button down with it, or the
            entire overlay appears to vanish with no way to dismiss it. */}
        <ErrorBoundary area="Ask Flux">
          <IntelligenceConversation controller={controller} compact />
        </ErrorBoundary>
      </aside>
    </>
  );
}

export function IntelligenceWorkspace({
  controller,
  onMinimize,
  canManageReview = false,
}: {
  controller: IntelligenceController;
  onMinimize: () => void;
  canManageReview?: boolean;
}) {
  const [review, setReview] = useState<IntelligenceReview | null>(null);
  const [reviewError, setReviewError] = useState("");
  useEffect(() => {
    if (!canManageReview) return;
    api.intelligenceReview(25)
      .then(setReview)
      .catch((reason) => setReviewError(reason instanceof Error ? reason.message : "Quality review could not load."));
  }, [canManageReview]);
  const quality = controller.status?.quality;
  return (
    <div className="intelligence-workspace">
      <div className="page-header">
        <div>
          <span className="eyebrow">Governed AI analysis</span>
          <h1>Flux Intelligence</h1>
          <p>Investigate cloud cost, usage, anomalies, governance, and optimization through authenticated, governed Flux data.</p>
        </div>
        <div className="page-actions">
          <button className="button button--secondary" onClick={onMinimize}><Minimize2 size={16} /> Open as panel</button>
        </div>
      </div>
      <div className="intelligence-status-strip card">
        <span><strong>Access</strong>{controller.status?.authorizationRole || "Flux.Reader"}</span>
        <span><strong>Data boundary</strong>Governed Flux APIs</span>
        <span><strong>Conversation</strong>{controller.status?.conversationRetention || "30 days"} review retention</span>
        <span><strong>Recent performance</strong>{controller.status?.usage.requestCount ? `${((controller.status.usage.averageClientEndToEndMs || controller.status.usage.averageLatencyMs) / 1000).toFixed(1)}s avg · ${((controller.status.usage.p95ClientEndToEndMs || controller.status.usage.p95LatencyMs) / 1000).toFixed(1)}s p95` : "No requests yet"}</span>
        <span><strong>Quality</strong>{quality ? `${titleCase(quality.status)} · ${quality.averageScore === null ? "warming up" : `${quality.averageScore}/100 avg`}` : "Collecting"}</span>
      </div>
      {canManageReview && quality && (
        <details className="intelligence-quality-review card">
          <summary>
            <span><strong>Quality and performance review</strong>{quality.requestCount} retained requests · {quality.slowRequestCount} slow · {quality.flaggedForReviewCount} flagged</span>
            <span>{titleCase(quality.status)}</span>
          </summary>
          <div className="intelligence-quality-summary">
            <span><small>Helpful</small><strong>{quality.helpfulPercent === null ? "No ratings" : `${quality.helpfulPercent}%`}</strong></span>
            <span><small>Average score</small><strong>{quality.averageScore === null ? "Warming up" : `${quality.averageScore}/100`}</strong></span>
            <span><small>Regression reviews</small><strong>{quality.regressionFailureCount}</strong></span>
            <span><small>Slow responses</small><strong>{quality.slowRequestCount}</strong></span>
            <span><small>Primary bottleneck</small><strong>{quality.bottlenecks[0] ? titleCase(quality.bottlenecks[0].stage) : "Warming up"}</strong></span>
          </div>
          <p className="muted">{quality.openItem}</p>
          {reviewError && <div className="inline-alert inline-alert--error">{reviewError}</div>}
          {review && (
            <div className="intelligence-review-list">
              {review.items.map((item) => {
                const prompt = [...item.messages].reverse().find((message) => message.role === "user")?.content || "No user prompt retained.";
                const duration = item.performance.clientEndToEndMs ?? item.performance.serverMs;
                const stage = performanceBottleneck({
                  durationMs: item.performance.serverMs,
                  modelMs: item.performance.modelMs,
                  governedToolMs: item.performance.governedToolMs,
                  databaseMs: item.performance.databaseMs,
                  validationMs: item.performance.validationMs,
                  applicationMs: item.performance.applicationMs,
                  promptTokens: 0,
                  completionTokens: 0,
                  toolCallCount: item.performance.toolDurations.length,
                  toolCacheHits: item.performance.toolDurations.filter((tool) => tool.cacheHit).length,
                  modelCallCount: 0,
                  toolDurations: item.performance.toolDurations,
                  clientEndToEndMs: item.performance.clientEndToEndMs ?? undefined,
                  transportAndIngressMs: item.performance.transportAndIngressMs ?? undefined,
                  clientRenderMs: item.performance.renderMs ?? undefined,
                  rillInPath: false,
                });
                return (
                  <details key={item.requestId}>
                    <summary>
                      <span><strong>{prompt}</strong>{relativeTime(item.occurredAt)} · {(duration / 1000).toFixed(1)}s · {stage[0]}{item.response?.quality ? ` · ${item.response.quality.score}/100` : ""}</span>
                      <span>{item.feedback ? titleCase(item.feedback) : titleCase(item.status)}</span>
                    </summary>
                    <p><b>Reply:</b> {item.response?.summary || item.rawResponse || "No validated response retained."}</p>
                    <p><b>Timing:</b> AI {(item.performance.modelMs / 1000).toFixed(2)}s · tools {(item.performance.governedToolMs / 1000).toFixed(2)}s · database {(item.performance.databaseMs / 1000).toFixed(2)}s · network {((item.performance.transportAndIngressMs || 0) / 1000).toFixed(2)}s</p>
                    {item.response?.quality?.flags.length ? <p><b>Quality flags:</b> {item.response.quality.flags.map(titleCase).join(", ")}</p> : null}
                  </details>
                );
              })}
              {!review.items.length && <p className="muted">No retained conversations are available yet.</p>}
            </div>
          )}
        </details>
      )}
      <div className="intelligence-workspace-surface">
        <IntelligenceConversation controller={controller} />
      </div>
    </div>
  );
}

/** What the assistant is grounded on right now: the selected entity, time
 *  window, basis, scope and knowledge generation from the ContextEnvelope.
 *  Removing a chip clears that dimension; the assistant never infers the
 *  selection from the page name alone. */
function GroundingChips() {
  const { envelope, clear } = useContextEnvelope();
  const chips = envelopeChips(envelope);
  if (!chips.length) return null;
  return (
    <div className="grounding-chips" role="group" aria-label="Assistant grounding">
      <span className="muted">Grounded on:</span>
      {chips.map((chip) => (
        <span key={chip.key} className="pill grounding-chip">
          {chip.label}
          <button type="button" className="grounding-chip__remove" aria-label={`Remove ${chip.label}`} onClick={() => clear(chip.key)}>×</button>
        </span>
      ))}
    </div>
  );
}

