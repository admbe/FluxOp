import { Suspense, useEffect, useState } from "react";

import { api } from "./api";
import { lazyPage } from "./chunkReload";
import { ErrorBoundary } from "./components/ErrorBoundary";
import {
  IntelligencePanel,
  IntelligenceWorkspace,
  useIntelligenceConversation,
} from "./components/IntelligenceExperience";
import { RequestState } from "./components/RequestState";
import { Shell } from "./components/Shell";
import { Card, EmptyState, ErrorPanel, Loading } from "./components/Ui";
import { FeaturesContext, featuresOf } from "./features";
import { useRequest } from "./hooks/useRequest";
import type { Page, Session } from "./types";
import { navigateWithParams } from "./viewState";

const OverviewPage = lazyPage(() =>
  import("./pages/OverviewPage").then((module) => ({ default: module.OverviewPage })),
);
const InventoryPage = lazyPage(() =>
  import("./pages/InventoryPage").then((module) => ({ default: module.InventoryPage })),
);
const ChangesPage = lazyPage(() =>
  import("./pages/ChangesPage").then((module) => ({ default: module.ChangesPage })),
);
const CostAnomaliesPage = lazyPage(() =>
  import("./pages/CostAnomaliesPage").then((module) => ({ default: module.CostAnomaliesPage })),
);
const CostAnalysisPage = lazyPage(() =>
  import("./pages/CostAnalysisPage").then((module) => ({ default: module.CostAnalysisPage })),
);
const ReportsPage = lazyPage(() =>
  import("./pages/ReportsPage").then((module) => ({ default: module.ReportsPage })),
);
const OpportunitiesPage = lazyPage(() =>
  import("./pages/OpportunitiesPage").then((module) => ({ default: module.OpportunitiesPage })),
);
const IntegrationsPage = lazyPage(() =>
  import("./pages/IntegrationsPage").then((module) => ({ default: module.IntegrationsPage })),
);
const ExploreNativePage = lazyPage(() =>
  import("./explore/ExploreNativePage").then((module) => ({ default: module.ExploreNativePage })),
);
const RightsizingPlanPage = lazyPage(() =>
  import("./pages/RightsizingPlanPage").then((module) => ({ default: module.RightsizingPlanPage })),
);
const VirtualDesktopPage = lazyPage(() =>
  import("./pages/VirtualDesktopPage").then((module) => ({ default: module.VirtualDesktopPage })),
);
const CommitmentOptimizerPage = lazyPage(() =>
  import("./pages/CommitmentOptimizerPage").then((module) => ({ default: module.CommitmentOptimizerPage })),
);
const WatchPage = lazyPage(() =>
  import("./pages/WatchPage").then((module) => ({ default: module.WatchPage })),
);
const KnowledgePage = lazyPage(() =>
  import("./pages/KnowledgePage").then((module) => ({ default: module.KnowledgePage })),
);
// Cytoscape and fcose load only with this route's chunk.
const EstateMapPage = lazyPage(() =>
  import("./pages/EstateMapPage").then((module) => ({ default: module.EstateMapPage })),
);

function pageFromHash(): Page {
  const value = window.location.hash.replace("#/", "").split("?")[0] as Page;
  if (["overview", "inventory", "changes", "avd", "cost-analysis", "cost-anomalies", "reports", "opportunities", "analytics", "rightsizing", "commitments", "intelligence", "integrations", "watch", "knowledge", "estate-map"].includes(value)) return value as Page;
  return "overview";
}

export default function App() {
  const [page, setPage] = useState<Page>(pageFromHash);
  const [intelligenceOpen, setIntelligenceOpen] = useState(false);
  const intelligence = useIntelligenceConversation(page);

  const sessionRequest = useRequest((signal) => api.session({ signal }));
  const session: Session | null = sessionRequest.data;

  // The overview is kept on screen across polls and manual refreshes: a poll
  // that fails leaves the last good data up with a stale-data notice, and a
  // later poll that succeeds clears that notice. It never presents an old
  // failure once a newer request has succeeded.
  const overview = useRequest((signal) => api.overview({ signal }), {
    enabled: Boolean(session?.permissions.canRead),
    keepPreviousData: true,
  });
  const refreshOverview = overview.refetch;

  useEffect(() => {
    const onHashChange = () => setPage(pageFromHash());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  // Operational health is an Administration concern and one of the most
  // expensive endpoints, so it is fetched only by the Integrations page.
  // Loading it in the shell put a multi-second request on every page view.

  useEffect(() => {
    if (page === "integrations" && session && !session.permissions.canManageIntegrations) {
      navigate("overview");
    }
  }, [page, session]);

  const syncStatus = overview.data?.latestSync?.status ?? "";
  useEffect(() => {
    if (!["queued", "running"].includes(syncStatus)) return;
    // A sync can stay queued for a long time behind a long-running collector.
    // Poll slowly: the overview costs seconds, so a tight interval stacks
    // overlapping requests instead of refreshing faster. refetch() aborts a
    // poll still in flight, so requests never overlap.
    const timer = window.setInterval(() => { void refreshOverview(); }, 20000);
    return () => window.clearInterval(timer);
  }, [syncStatus, refreshOverview]);

  // One hash writer for the app: shell navigation and deep links both go
  // through navigateWithParams, which carries the ContextEnvelope keys
  // (selection, basis, dates, scope, generation, investigation) across
  // pages; page-specific filters are left behind.
  function navigate(nextPage: Page) {
    navigateWithParams(nextPage, {});
    setPage(nextPage);
  }

  if (!session) {
    return (
      <div className="auth-gate">
        {sessionRequest.error
          ? <ErrorPanel message={sessionRequest.error.message} onRetry={sessionRequest.retry} retrying={sessionRequest.isFetching} requestId={sessionRequest.error.requestId} />
          : <Loading />}
      </div>
    );
  }
  if (!session.authenticated) {
    return (
      <div className="auth-gate">
        <Card>
          <EmptyState
            title="Sign in to Flux"
            description="Microsoft Entra authentication is required before cloud inventory can be viewed."
            action={<a className="button" href={session.authActions.loginPath}>Sign in with Microsoft</a>}
          />
        </Card>
      </div>
    );
  }
  if (!session.permissions.canRead) {
    return (
      <div className="auth-gate">
        <Card>
          <EmptyState
            title="Access has not been assigned"
            description="Ask a Flux administrator to assign the Flux.Reader or Flux.Admin app role."
            action={<a className="button button--secondary" href={session.authActions.logoutPath}>Sign out</a>}
          />
        </Card>
      </div>
    );
  }

  const features = featuresOf(session);

  return (
    <FeaturesContext.Provider value={features}>
    <Shell
      page={page}
      onPageChange={navigate}
      session={session}
      onOpenIntelligence={() => setIntelligenceOpen(true)}
      sourceFreshness={overview.data?.sourceFreshness ?? []}
    >
      <ErrorBoundary area="This page">
      <Suspense fallback={<Loading />}>
        {page === "overview" && (
          <RequestState data={overview.data} error={overview.error} isFetching={overview.isFetching} retry={overview.retry} loadingLabel="Loading the overview…">
            {(data) => <OverviewPage data={data} onNavigate={navigate} canManageIntegrations={session.permissions.canManageIntegrations} />}
          </RequestState>
        )}
        {page === "inventory" && <InventoryPage />}
        {page === "knowledge" && (
          features.knowledge ? <KnowledgePage canManage={session.permissions.canManageIntegrations} onAskFlux={() => setIntelligenceOpen(true)} /> : <EmptyState title="Relationships are not enabled" description="The knowledge service is switched off on this server (FLUX_KNOWLEDGE_ENABLED)." />
        )}
        {page === "estate-map" && (
          features.knowledge ? <EstateMapPage onAskFlux={() => setIntelligenceOpen(true)} /> : <EmptyState title="The estate map is not enabled" description="The knowledge service is switched off on this server (FLUX_KNOWLEDGE_ENABLED)." />
        )}
        {page === "changes" && <ChangesPage />}
        {page === "cost-analysis" && <CostAnalysisPage />}
        {page === "avd" && <VirtualDesktopPage />}
        {page === "cost-anomalies" && (
          <CostAnomaliesPage canManage={session.permissions.canManageIntegrations} />
        )}
        {page === "reports" && (
          <ReportsPage canManage={session.permissions.canManageIntegrations} />
        )}
        {page === "opportunities" && (
          <OpportunitiesPage
            sourceFreshness={overview.data?.sourceFreshness ?? []}
            canManage={session.permissions.canManageIntegrations}
          />
        )}
        {page === "analytics" && <ExploreNativePage />}
        {page === "rightsizing" && (
          <RightsizingPlanPage
            canManage={session.permissions.canManageIntegrations}
            onAskFlux={(question) => {
              setIntelligenceOpen(true);
              // Right-sizing reviews carry real money and risk; they always
              // run in Deep analysis mode. The question is written by Flux,
              // not typed, so it counts as a suggested prompt that must be
              // answered rather than met with a clarifying question.
              void intelligence.ask(question, "benchmark", "suggested");
            }}
          />
        )}
        {page === "commitments" && (
          <CommitmentOptimizerPage canManage={session.permissions.canManageIntegrations} />
        )}
        {page === "intelligence" && (
          <IntelligenceWorkspace
            controller={intelligence}
            onMinimize={() => setIntelligenceOpen(true)}
            canManageReview={session.permissions.canManageIntegrations}
          />
        )}
        {page === "integrations" && session.permissions.canManageIntegrations && (
          <IntegrationsPage onChanged={() => { void refreshOverview(); }} />
        )}
        {page === "watch" && (
          <WatchPage onOpenInventory={() => navigate("inventory")} />
        )}
      </Suspense>
      </ErrorBoundary>
      <IntelligencePanel
        open={intelligenceOpen}
        onClose={() => setIntelligenceOpen(false)}
        onOpenWorkspace={() => {
          setIntelligenceOpen(false);
          navigate("intelligence");
        }}
        controller={intelligence}
      />
    </Shell>
    </FeaturesContext.Provider>
  );
}
