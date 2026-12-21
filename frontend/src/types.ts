export type Page =
  | "overview"
  | "inventory"
  | "changes"
  | "avd"
  | "analytics"
  | "cost-analysis"
  | "cost-anomalies"
  | "reports"
  | "opportunities"
  | "rightsizing"
  | "commitments"
  | "intelligence"
  | "integrations"
  | "knowledge"
  | "estate-map"
  | "watch";

export type PlanVm = {
  vmKey: string;
  name: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  sku: string;
  estimatedMonthlyCost: number | null;
  action: string;
  targetSku: string;
  cpuP95: number | null;
  coveragePercent: number | null;
  windowDays: number | null;
  estimatedMonthlySaving: number | null;
  reason: string;
  /** Right-sizing classification status; "" when the VM has no record yet. */
  rightsizingStatus?: string;
  telemetrySource: string;
  noData: boolean;
};

export type PlanBucket = {
  bucketKey: string;
  boardId: string;
  region: string;
  sku: string;
  strategy: string;
  source: string;
  refQuantity: number | null;
  refMonthlyPayg: number | null;
  refMonthlyRi1y: number | null;
  refRi1yUpfront: number | null;
  refMonthlySp1y: number | null;
  refMonthlySavings: number | null;
  refReservationCheck: string;
  note: string;
  createdBy: string;
  createdAt: string | null;
  updatedAt: string | null;
};

export type RightsizingBoard = {
  id: string;
  name: string;
  description: string;
  isPrimary: boolean;
  createdBy: string;
  createdAt: string | null;
  updatedAt: string | null;
  bucketCount: number;
  assignedCount: number;
};

export type RightsizingProposalStatus = {
  board: RightsizingBoard | null;
  lastRefreshedAt: string | null;
  nextRefreshAt: string;
  due: boolean;
  cadenceDays: number;
};

export type RightsizingProposalRefresh = {
  status: "current" | "refreshed";
  boardId?: string;
  lastRefreshedAt: string | null;
  nextRefreshAt: string;
  cadenceDays: number;
  bucketCount?: number;
  placed?: number;
  review?: number;
  savingsPlan?: number;
  noData?: number;
  provisional?: number;
  waste?: number;
  modeledReservationBuckets?: number;
  modeledSavingsPlanCandidates?: number;
  modeledMonthlySavings?: number;
};

export type PlanAssignment = {
  bucketKey: string;
  decision: string;
  note: string;
  refMonthlyPayg: number | null;
  refMonthlyCommitment: number | null;
  refMonthlySavings: number | null;
  economicsStatus: string;
  updatedBy: string;
  updatedAt: string | null;
};

export type PlanLogEntry = {
  ts: string | null;
  actor: string;
  vmKey: string;
  vmName: string;
  fromLabel: string;
  toLabel: string;
  decision: string;
  note: string;
};

export type RightsizingPlanBoard = {
  boardId: string;
  boardName: string;
  boardDescription: string;
  vms: PlanVm[];
  buckets: PlanBucket[];
  assignments: Record<string, PlanAssignment>;
  importedUnmatched: (PlanAssignment & { vmKey: string; vmName: string })[];
  summary: {
    totalVms: number;
    assigned: number;
    noData: number;
    bucketCount: number;
    plannedMonthlySavings: number;
    commitmentMonthlySavings: number;
    reservationMonthlySavings: number;
    savingsPlanMonthlySavings: number;
    decommissionMonthlySavings: number;
    reservationBucketCount: number;
    savingsPlanBucketCount: number;
    modeledSavingsPlanBuckets: number;
    unmatchedMonthlySavings: number;
    modeledReservationBuckets: number;
    savingsPlanCandidates: number;
    modeledSavingsPlanCandidates: number;
  };
};

export type SemanticModelInfo = {
  name: string;
  displayName: string;
  description: string;
  grain: string;
  timeColumn: string | null;
  completenessLagDays: number;
  defaultFilters: Record<string, string[]>;
  available: boolean;
  /** Latest date the view's time column carries (YYYY-MM-DD); null when the
   *  model has no time column, is unavailable, or is empty. */
  dataThrough?: string | null;
  dimensions: { name: string; description: string }[];
  measures: {
    name: string;
    description: string;
    format: "number" | "currency" | "percent";
    higherIs: "good" | "bad" | "neutral";
  }[];
};

export type SemanticCatalog = {
  contract: string;
  models: SemanticModelInfo[];
};

export type SemanticQueryRequest = {
  model: string;
  measures: string[];
  dimensions?: string[];
  filters?: Record<string, string[]>;
  grain?: "day" | "week" | "month" | null;
  start?: string | null;
  end?: string | null;
  limit?: number;
};

export type SemanticQueryResult = {
  columns: { name: string; kind: "time" | "dimension" | "measure"; format: string }[];
  rows: (string | number | null)[][];
  sql: string;
  rowCount: number;
  appliedDefaults?: Record<string, string[]>;
};

/** POST /api/semantic/sql — user-written SQL, validated (read-only, governed
 *  semantic views only) and executed with a row cap. `types` are DuckDB SQL
 *  type names (DATE, DOUBLE, VARCHAR, …) for chart inference. */
export type SemanticSqlResult = {
  sql: string;
  columns: string[];
  types: string[];
  rows: (string | number | boolean | null)[][];
  truncated: boolean;
  rowLimit: number;
  durationMs: number;
};

export type RightsizingImportReport = {
  dryRun: false;
  boardId: string;
  bucketsImported: number;
  bucketsSkipped: number;
  assignmentsImported: number;
  matched: number;
  unmatched: number;
  logImported: number;
  unmatchedSamples: string[];
  inventorySample: string[];
  inventoryVmCount: number;
};

export type RightsizingBucketFieldDiff = {
  field: string;
  before: string | number | null;
  after: string | number | null;
};

export type RightsizingBucketDiffEntry = {
  label: string;
  region: string;
  sku: string;
  fields?: RightsizingBucketFieldDiff[];
};

export type RightsizingAssignmentDiffSide = {
  bucketKey: string;
  bucketLabel: string;
  decision: string;
  note: string;
};

export type RightsizingAssignmentAdded = {
  vmKey: string;
  vmName: string;
  bucketKey: string;
  bucketLabel: string;
  decision: string;
  note: string;
  resolved: boolean;
};

export type RightsizingAssignmentChanged = {
  vmKey: string;
  vmName: string;
  before: RightsizingAssignmentDiffSide;
  after: RightsizingAssignmentDiffSide;
};

export type RightsizingImportPreview = {
  dryRun: true;
  boardId: string | null;
  newBoardName: string | null;
  buckets: {
    added: RightsizingBucketDiffEntry[];
    changed: RightsizingBucketDiffEntry[];
    unchanged: number;
    skipped: number;
  };
  assignments: {
    added: RightsizingAssignmentAdded[];
    changed: RightsizingAssignmentChanged[];
    unchanged: number;
  };
  logEntriesReplaced: number;
  logEntriesIncoming: number;
  matched: number;
  unmatched: number;
  unmatchedSamples: string[];
  inventorySample: string[];
  inventoryVmCount: number;
};

export type IntelligenceStatus = {
  enabled: boolean;
  configured: boolean;
  authorizationRole: string;
  dataBoundary: string;
  conversationRetention: string;
  transcriptRetentionDays: number;
  usageRetentionDays: number;
  budgetUsd: number;
  stopAtUsd: number;
  remainingBeforeStopUsd: number;
  limitations: string[];
  usage: {
    requestCount: number;
    estimatedCostUsd: number;
    promptTokens: number;
    completionTokens: number;
    lastRequestAt: string | null;
    averageLatencyMs: number;
    p95LatencyMs: number;
    successfulRequestCount: number;
    failedRequestCount: number;
    averageClientEndToEndMs: number;
    p95ClientEndToEndMs: number;
    averageModelLatencyMs: number;
    averageGovernedToolLatencyMs: number;
    averageDatabaseLatencyMs: number;
    averageTransportIngressMs: number;
    averageRenderMs: number;
    retentionDays: number;
  };
  quality: IntelligenceQualityStatus;
};

export type IntelligenceQualityStatus = {
  status: "healthy" | "degraded" | "warming_up";
  retentionDays: number;
  slowRequestThresholdMs: number;
  requestCount: number;
  slowRequestCount: number;
  flaggedForReviewCount: number;
  structuredContractFailureCount: number;
  assessedCount: number;
  averageScore: number | null;
  regressionFailureCount: number;
  qualityFlags: { flag: string; count: number }[];
  helpfulCount: number;
  notHelpfulCount: number;
  unratedCount: number;
  helpfulPercent: number | null;
  responseModes: { mode: string; count: number }[];
  bottlenecks: { stage: string; count: number }[];
  openItem: string;
};

/** Where an Ask Flux message came from. Suggested questions and follow-up
 *  chips are offered by Flux itself, so they must be answered directly. */
export type IntelligencePromptSource = "typed" | "suggested" | "follow-up";

export type IntelligenceChartBlock = {
  type: "chart";
  title: string;
  chartType: "bar" | "line" | "area";
  xKey: string;
  yKeys: string[];
  data: Record<string, string | number>[];
};

export type IntelligenceResponse = {
  requestId: string;
  toolsUsed: string[];
  performance: {
    durationMs: number;
    modelMs: number;
    governedToolMs: number;
    databaseMs: number;
    validationMs: number;
    applicationMs: number;
    promptTokens: number;
    completionTokens: number;
    toolCallCount: number;
    toolCacheHits: number;
    modelCallCount: number;
    toolDurations: {
      name: string;
      durationMs: number;
      dataPath: string;
      cacheHit?: boolean;
    }[];
    clientRoundTripMs?: number;
    clientRenderMs?: number;
    clientEndToEndMs?: number;
    transportAndIngressMs?: number;
    responseMode?: string;
    /** The model asked the user to confirm, choose, or define something
     *  instead of answering, so Flux retried once with stated defaults. */
    answerFirstRetry?: boolean;
    /** The governed tool-call budget ran out, so Flux forced a final answer
     *  from the evidence gathered instead of discarding the analysis. */
    toolBudgetExhausted?: boolean;
    rillInPath: false;
  };
  summary: string;
  blocks: (
    | { type: "markdown"; content: string }
    | { type: "mermaid"; title: string; content: string }
    | IntelligenceChartBlock
  )[];
  facts: string[];
  interpretations: string[];
  limitations: string[];
  sources: { tool: string; description: string }[];
  followUps: string[];
  actions?: { label: string; href: string; description: string }[];
  quality?: {
    score: number;
    status: "pass" | "review";
    flags: string[];
    coverageGaps: string[];
    checks: Record<string, boolean>;
  };
};

export type IntelligenceConversationEntry = {
  id: string;
  role: "user" | "assistant";
  content: string;
  response?: IntelligenceResponse;
};

export type IntelligenceReview = {
  retentionDays: number;
  items: {
    requestId: string;
    occurredAt: string | null;
    userHashPrefix: string;
    status: string;
    performance: {
      serverMs: number;
      clientEndToEndMs: number | null;
      modelMs: number;
      governedToolMs: number;
      databaseMs: number;
      validationMs: number;
      applicationMs: number;
      transportAndIngressMs: number | null;
      renderMs: number | null;
      toolDurations: {
        name: string;
        durationMs: number;
        dataPath: string;
        cacheHit?: boolean;
      }[];
      rillInPath: false;
    };
    messages: { role: string; content: string }[];
    context: Record<string, unknown>;
    response: IntelligenceResponse | null;
    rawResponse: string;
    feedback: string;
  }[];
};

export type Session = {
  authenticated: boolean;
  authMode: string;
  /** Server feature flags; absent on older builds, so treat missing as off. */
  features?: { knowledge?: boolean };
  user: {
    id: string;
    displayName: string;
    email: string;
    tenantId: string;
    roles: string[];
    claimsSource: string;
  } | null;
  permissions: {
    canRead: boolean;
    canManageIntegrations: boolean;
    canSyncIntegrations: boolean;
  };
  authActions: {
    loginPath: string;
    logoutPath: string;
  };
  dataCurrency?: {
    mode: string;
    snapshotVersion?: number | null;
    latestVersion?: number | null;
    generatedAt?: string | null;
  };
  build?: {
    version: string;
    commit: string;
    env?: string;
  };
};

export type ChartDatum = {
  name: string;
  value: number;
  count?: number;
  /** Items left out of `count`/`value` because they are acknowledged
   *  (Overview opportunity signals). */
  acknowledged?: number;
};

export type CostBySubscriptionDatum = {
  name: string;
  actual: number;
  amortized: number;
  subscriptionId: string;
};

export type CostDatasetStatus = {
  source:
    | "ActualCost"
    | "AmortizedCost"
    | "DailyActualCost"
    | "DailyAmortizedCost"
    | "CommitmentCoverage"
    | "FocusCost";
  label: string;
  grain: string;
  configuredScopes: number;
  availableScopes: number;
  currentPeriodScopes: number;
  failedScopes: number;
  retainedScopes: number;
  complete: boolean;
  currentPeriodComplete: boolean;
  rowCount: number;
  amount: number;
  currency: string;
  periodStart: string | null;
  periodEnd: string | null;
  lastSuccessfulAt: string | null;
  scopes: {
    subscriptionId: string;
    subscriptionName: string;
    status: string;
    available: boolean;
    currentPeriod: boolean;
    retainedLastGood: boolean;
    rowCount: number;
    amount: number | null;
    currency: string;
    periodStart: string | null;
    periodEnd: string | null;
    lastSuccessfulAt: string | null;
    lastAttemptAt: string | null;
    statusCode: number | null;
    retryAfterSeconds: number | null;
    nextRetryAt: string | null;
    message: string;
  }[];
};

export type Overview = {
  summary: {
    resourceCount: number;
    subscriptionCount: number;
    regionCount: number;
    tagCoveragePercent: number;
    costCoverageCount: number;
    /** Actual cost, current calendar month to the latest finalized billed day. */
    estimatedM2DCost: number;
    /** @deprecated Alias of estimatedM2DCost (renamed 2026-09); removed next release. */
    estimatedMonthlyCost?: number;
    utilizationCoverageCount: number;
    averageUtilizationPercent: number | null;
    opportunityCount: number;
    /** Valued resources hidden from the open Opportunities view by an
     *  acknowledgement; not included in opportunityCount. */
    acknowledgedOpportunityCount: number;
    estimatedMonthlySavings: number;
    valuedOpportunityCount: number;
    monthlyGrossSavings: number;
    monthlyRiskAdjustedSavings: number;
    skuValuedOpportunityCount: number;
    costAnomalyCount: number;
    costAnomalyIncrease: number;
    costAnomalyCurrency: string;
    costAnomalyEvaluationDate: string | null;
  };
  periodComparison: {
    /** null when the window has no finalized cost rows: unknown, not $0. */
    mtdActual: number | null;
    priorMtdActual: number | null;
    deltaPercent: number | null;
    mtdStart: string;
    mtdEnd: string;
    priorStart: string;
    priorEnd: string;
  } | null;
  /** Only when periodComparison is null (the 1st and 2nd of a month): the
   * latest finalized month-to-date vs the same span before it. */
  finalizedMonthComparison?: Overview["periodComparison"];
  resourcesByType: ChartDatum[];
  resourcesByRegion: ChartDatum[];
  costByType: ChartDatum[];
  costBySubscription: CostBySubscriptionDatum[];
  commitmentCoverage: {
    status: "ready" | "not_connected" | "reference_data_unavailable";
    eligibleCost: number;
    coveredCost: number;
    eligibleOnDemandCost: number;
    coveragePercent: number | null;
    unknownEligibilityCost: number;
    currency: string;
    periodStart: string | null;
    periodEnd: string | null;
    method: string;
  };
  commitmentCostMix: ChartDatum[];
  utilizationDistribution: ChartDatum[];
  telemetryCoverage: ChartDatum[];
  opportunitiesBySource: ChartDatum[];
  opportunitiesByKind: ChartDatum[];
  inventoryHistory: { date: string; value: number }[];
  dailyCostTrend: { date: string; amount: number }[];
  latestSync: SyncRun | null;
  sourceFreshness: SourceFreshness[];
  costDataStatus: {
    asOf: string;
    configuredSubscriptions: number;
    datasets: CostDatasetStatus[];
    source: string;
    warning: string;
  };
};

export type CostAnomaly = {
  runId: string;
  evaluatedAt: string;
  evaluationDate: string;
  costType: "ActualCost" | "AmortizedCost";
  scopeType: "subscription" | "service" | "resource";
  scopeId: string;
  subscriptionId: string;
  resourceId: string;
  resourceName: string;
  resourceType: string;
  resourceGroup: string;
  serviceName: string;
  currentAmount: number;
  baselinePoints: number;
  baselineMedian: number | null;
  mad: number | null;
  kScore: number | null;
  previousWeekAmount: number | null;
  absoluteChange: number | null;
  percentChange: number | null;
  status: "anomalous" | "warming_up";
  severity: "high" | "medium" | "none";
  currency: string;
  reason: string;
  methodVersion: string;
  reviewStatus: "new" | "investigating" | "acknowledged" | "resolved";
  reviewNote: string;
  reviewedBy: string;
  reviewedAt: string | null;
  recentDailyAmounts: number[];
};

export type CostAnomalyContributor = {
  type: "service" | "resource";
  id: string;
  name: string;
  current: number;
  previous: number;
  change: number;
  currency: string;
  /** Usage-vs-rate split (present when FOCUS quantity evidence exists). */
  quantityCurrent?: number | null;
  quantityPrevious?: number | null;
  unitPriceCurrent?: number | null;
  unitPricePrevious?: number | null;
  usageVariance?: number | null;
  rateVariance?: number | null;
  driver?: "usage" | "rate" | "mixed" | "unknown";
  decompositionBasis?: string;
};

export type CostAnomalies = {
  items: CostAnomaly[];
  total: number;
  limit: number;
  offset: number;
  facets: {
    costTypes: string[];
    scopeTypes: string[];
    subscriptions: { id: string; name: string }[];
    services: string[];
    severities: string[];
  };
  summary: {
    anomalyCount: number;
    warmingCount: number;
    totalIncrease: number;
    currency: string;
    evaluatedCount: number;
    evaluationDate: string | null;
    evaluatedAt: string | null;
    methodVersion: string;
    message: string;
  };
  trend: { date: string; amount: number }[];
  trendLatencyDays?: number;
};

export type FiscalOutlookMonth = {
  month: string;
  status: "actual" | "inProgress" | "projected";
  amount: number;
  lower: number;
  upper: number;
  seasonalBasis: boolean;
};

export type CommitmentReservation = {
  reservationId: string;
  name: string;
  sku: string;
  resourceType: string;
  region: string;
  quantity: number;
  term: string;
  scopeType: string;
  expiryDate: string | null;
  daysToExpiry: number | null;
  utilization1d: number | null;
  utilization7d: number | null;
  utilization30d: number | null;
};

export type CommitmentInventory = {
  asOf: string;
  summary: {
    activeCount: number;
    totalQuantity: number;
    vmInstanceQuantity: number;
    fabricCapacityUnits: number;
    otherQuantity: number;
    historicalCount: number;
    expiringWithin120Days: number;
    expiringWithin30Days: number;
    averageUtilization30d: number | null;
  };
  reservations: CommitmentReservation[];
};

export type BudgetGroup = {
  id: string;
  name: string;
  annualAmount: number;
  currency: string;
  subscriptionIds: string[];
  virtualTagKey: string;
  virtualTagValue: string;
  updatedBy?: string;
  updatedAt?: string | null;
};

export type FiscalOutlookGroup = {
  id: string;
  name: string;
  currency: string;
  annualBudget: number;
  actualToDate: number;
  fyTotal: number;
  fyLower: number;
  fyUpper: number;
  variance: number;
  varianceModelled: number;
  varianceCapped: boolean;
  status: string;
  historyMonths: number;
  memberCount: number;
  coveredMembers: number;
};

export type FiscalOutlookConfig = {
  fyStartMonth: number;
  costType: string;
  growthPercentMonthly: number;
  includePlannedSavings: boolean;
  savingsRampMonths: number;
  notes: string;
  updatedBy: string;
  updatedAt: string | null;
};

export type GeographyPricing = {
  effective: number;
  list: number;
  contracted: number;
  esr: number | null;
  pricedShare: number | null;
};

export type GeographyReport = {
  status: string;
  currency: string;
  months: string[];
  latestMonth: string | null;
  latestMonthComplete: boolean;
  shareMonth: string | null;
  geographies: { key: string; label: string; operating: string; business: string }[];
  domains: { key: string; label: string }[];
  trend: {
    month: string;
    byGeo: Record<string, number>;
    byDomain: Record<string, number>;
    total: number;
  }[];
  share: Record<string, number>;
  pricingByGeo: Record<string, GeographyPricing>;
  pricingByDomain: Record<string, GeographyPricing>;
  movers: { geo: string; current: number; previous: number; delta: number; deltaPercent: number | null }[];
  matrix: Record<string, Record<string, number>>;
  totals: GeographyPricing;
};

export type PlanningAssumption = {
  id: string;
  label: string;
  monthlyAmount: number;
  direction: "saving" | "cost";
  includeInReports: boolean;
  enabled: boolean;
  notes: string;
  updatedBy?: string;
  updatedAt?: string | null;
};

export type FiscalOutlook = {
  status: string;
  fiscalYear: string;
  fyStartMonth: number;
  fyStart: string;
  fyEnd: string;
  months: FiscalOutlookMonth[];
  actualToDate: number;
  projectedRemainder: { amount: number; lower: number; upper: number };
  fyTotal: number;
  fyLower: number;
  fyUpper: number;
  historyMonths: number;
  yoyFactor: number | null;
  backtestMape: number | null;
  assumptions: {
    growthPercentMonthly: number;
    plannedSavingsMonthly: number;
    savingsRampMonths: number;
  };
  methodVersion: string;
  seasonalComparison?: {
    methodVersion: string;
    fyTotal: number;
    fyLower: number;
    fyUpper: number;
    backtestMape: number | null;
    yoyFactor: number | null;
    reason: string;
  };
  reason: string;
  costType: string;
  currency: string;
  budgetMonthly: number | null;
  fyBudget: number | null;
  fyVarianceVsBudget: number | null;
  /** The projection's own variance, before the planning cap is applied. */
  fyVarianceVsBudgetModelled: number | null;
  fyVarianceCapped: boolean;
  fyVarianceCapPercent: number;
  plannedSavingsMonthly: number;
  manualAssumptions: {
    items: PlanningAssumption[];
    monthlyNet: number;
    applied: boolean;
  };
  /** The projection before any planned savings, for the scenario planner. */
  scenarioBase?: {
    months: { month: string; status: "actual" | "inProgress" | "projected"; amount: number }[];
    savingsRampMonths: number;
    levers: { id: string; label: string; monthlySaving: number; enabled: boolean; source: "board" | "assumption" }[];
  };
  subscriptionCoverage: {
    covered: number;
    configured: number;
    details?: {
      subscriptionId: string;
      label: string;
      status: string;
      historyMonths: number;
      firstMonth: string | null;
      lastMonth: string | null;
      lastIngestionStatus: string | null;
      lastIngestionRowCount: number;
      lastIngestionStatusCode: number | null;
      lastIngestionMessage: string;
      lastIngestionCompletedAt: string | null;
      retainedLastGood: boolean;
      coverageState: "covered" | "collection_failed" | "backfill_in_progress" | "awaiting_history";
      requiresAdminAction: boolean;
    }[];
    uncovered?: {
      subscriptionId: string;
      label: string;
      status: string;
      historyMonths: number;
      firstMonth: string | null;
      lastMonth: string | null;
      lastIngestionStatus: string | null;
      lastIngestionRowCount: number;
      lastIngestionStatusCode: number | null;
      lastIngestionMessage: string;
      lastIngestionCompletedAt: string | null;
      retainedLastGood: boolean;
      coverageState: "covered" | "collection_failed" | "backfill_in_progress" | "awaiting_history";
      requiresAdminAction: boolean;
    }[];
  };
  groups: FiscalOutlookGroup[];
  config: FiscalOutlookConfig;
  limitations: string[];
};

export type CostReport = {
  period: {
    availableStart: string | null;
    availableEnd: string | null;
    start: string | null;
    end: string | null;
    previousStart: string | null;
    note?: string | null;
    previousEnd: string | null;
  };
  summary: {
    costType: string;
    currency: string;
    currencyCount: number;
    totalCost: number;
    previousCost: number;
    changeAmount: number;
    changePercent: number | null;
    averageDailyCost: number | null;
    resourceCount: number;
    taggedResourceCount: number;
    untaggedCost: number;
  };
  costTypeComparison: {
    ActualCost?: number;
    AmortizedCost?: number;
  };
  topMovers: {
    subscriptions: CostMover[];
    services: CostMover[];
    resources: CostMover[];
  };
  groupedDaily?: { date: string; id: string; name: string; amount: number }[];
  daily: { date: string; amount: number; cumulative: number }[];
  bySubscription: { id: string; name: string; value: number }[];
  byService: ChartDatum[];
  byResourceGroup: ChartDatum[];
  byRegion: ChartDatum[];
  inventory: {
    resourceType: string;
    resourceCount: number;
    cost: number;
    costPerResource: number | null;
  }[];
  resources: {
    resourceId: string;
    resourceName: string;
    resourceType: string;
    resourceGroup: string;
    region: string;
    subscriptionId: string;
    cost: number;
  }[];
  forecast: {
    status: "ready" | "warming_up" | "not_connected";
    historyDays: number;
    points: {
      date: string;
      amount: number;
      lower: number;
      upper: number;
      baselinePoints: number;
    }[];
    forecastTotal: number | null;
    lowerTotal: number | null;
    upperTotal: number | null;
    backtestMape: number | null;
    backtestPoints: number;
    latencyDays: number;
    dataThrough: string | null;
    monthly: {
      month: string;
      amount: number;
      lower: number;
      upper: number;
    }[];
    trendFactor?: number;
    methodVersion: string;
    reason: string;
  };
  budgetVariance: {
    status: "blocked_missing_targets";
    variance: null;
    reason: string;
  };
  dataCoverage: {
    configuredScopes: number;
    availableScopes: number;
    completeScopes: number;
    complete: boolean;
    scopes: {
      id: string;
      name: string;
      available: boolean;
      complete: boolean;
      status: string;
      retainedLastGood: boolean;
      statusCode: number | null;
      message: string;
      availableStart: string | null;
      availableEnd: string | null;
      rowCount: number;
      observedAt: string | null;
    }[];
  };
  facets: {
    currencies: string[];
    subscriptions: { id: string; name: string }[];
    services: string[];
  };
  lineage: {
    source: string;
    grain: string;
    toolkitReference: string;
    limitations: string[];
  };
};

export type CostMover = {
  id: string;
  name: string;
  current: number;
  previous: number;
  change: number;
  changePercent: number | null;
};

export type WorkloadReport = {
  summary: Opportunities["summary"] & {
    telemetryReady: number;
    retirementCandidates: number;
    retirementRiskAdjustedValue: number;
    serviceRetirementCandidates: number;
    ownershipReady: number;
  };
  bySource: { name: string; count: number; riskAdjustedValue: number }[];
  byCategory: { name: string; count: number; riskAdjustedValue: number }[];
  byConfidence: { name: string; count: number; riskAdjustedValue: number }[];
  byAge: { name: string; count: number }[];
  coverageGaps: { status: string; count: number }[];
  savingsTrend: { date: string; currency: string; riskAdjustedValue: number }[];
  topOpportunities: Opportunity[];
  retirementCandidates: (Opportunity & {
    ownershipReady: boolean;
    ownershipTags: string[];
    costExposure: number | null;
    isServiceRetirement: boolean;
  })[];
  lineage: { sources: string[]; method: string };
};

export type OverviewSavingsMonth = {
  month: string;
  negotiatedDiscount: number | null;
  commitmentSavings: number | null;
  totalSavings: number | null;
  esrPercent: number | null;
  usageSpend: number | null;
  hasCharges: boolean;
  partial: boolean;
};

export type OverviewSavings = {
  trend:
    | { available: false }
    | { available: true; currency: string; currencyCount: number; months: OverviewSavingsMonth[] };
  pipeline: {
    acceptedMonthly: number;
    acceptedCount: number;
    implementedMonthly: number;
    implementedCount: number;
    realizedMonthly: number;
    measuredCount: number;
  };
};

export type SavingsReport = {
  summary: {
    acceptedCount: number;
    implementedCount: number;
    dismissedCount: number;
    estimatedAcceptedMonthly: number;
    estimatedImplementedMonthly: number;
    realizedMonthly: number;
    measuredCount: number;
  };
  items: {
    opportunityId: string;
    status: string;
    note: string;
    updatedBy: string;
    updatedAt: string | null;
    implementedAt: string | null;
    resourceId: string;
    estimatedMonthlySavings: number | null;
    baselineMonthlyCost: number | null;
    currentMonthlyCost: number | null;
    realizedMonthlySavings: number | null;
  }[];
};

export type CommitmentUtilizationMonth = {
  month: string;
  usedCost: number | null;
  unusedCost: number | null;
  utilizationPercent: number | null;
  committedEffectiveCost: number | null;
  onDemandEffectiveCost: number | null;
  coveragePercent: number | null;
  commitmentCount: number;
  hasCharges: boolean;
};

export type CommitmentUtilizationTrend = {
  available: boolean;
  currency?: string;
  currencyCount?: number;
  months?: CommitmentUtilizationMonth[];
  partialLatestMonth?: boolean;
  method?: string;
  limitations?: string[];
};

export type FocusAnalyticsReport = {
  available: boolean;
  period?: { start: string | null; end: string | null; windowDays: number };
  currency?: string;
  commitment?: {
    committedEffectiveCost: number;
    onDemandEffectiveCost: number;
    coveragePercent: number | null;
    commitments: {
      id: string;
      name: string;
      type: string;
      usedCost: number;
      unusedCost: number;
      utilizationPercent: number | null;
    }[];
  };
  pricing?: {
    billedCost: number;
    effectiveCost: number;
    listCost: number;
    contractedCost: number;
    discountRealized: number;
    discountPercent: number | null;
    pricedSharePercent: number | null;
    otherServicesEffectiveCost?: number;
    byService: {
      serviceName: string;
      effectiveCost: number;
      listCost: number;
      billedCost: number;
      discountPercent: number | null;
    }[];
    byPricingCategory: { name: string; value: number }[];
  };
  method?: string;
  independentSource?: string;
  limitations?: string[];
};


export type FleetTelemetryItem = {
  resourceId: string;
  name: string;
  resourceType: string;
  sku: string;
  region: string;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  cpuAverage: number | null;
  cpuP95: number | null;
  cpuMaximum: number | null;
  memoryAverage: number | null;
  memoryP95: number | null;
  networkInP95Bytes: number | null;
  networkOutP95Bytes: number | null;
  coveragePercent: number | null;
  sampleCount: number;
  windowStart: string | null;
  windowEnd: string | null;
  telemetrySources: string[];
  /** Projected full month: month-to-date ActualCost x days in month / days observed. */
  actualMonthlyCostRunRate: number | null;
  actualMonthlyCostBasis?: string;
  /** Actual cost for the current calendar month to the latest finalized billed day. */
  actualM2DCost: number | null;
  /** Actual cost for the previous complete calendar month; null when not fully covered. */
  actualLastMonthCost: number | null;
  mtdPeriodStart?: string | null;
  mtdPeriodEnd?: string | null;
  /** @deprecated Alias of actualMonthlyCostRunRate (renamed 2026-09); removed next release. */
  actualMonthlyCost?: number | null;
  /** @deprecated Alias of actualM2DCost (renamed 2026-09); removed next release. */
  mtdActualCost?: number | null;
  costCurrency: string;
  costAvailable: boolean;
  costSource: string;
  telemetryStatus: string;
};

export type FleetTelemetry = {
  items: FleetTelemetryItem[];
  returned: number;
  matching: number;
  truncated: boolean;
  cpuEvidenceCount: number;
  filters: { subscriptionId: string; resourceType: string; region: string; search: string; limit: number };
  limitations: string[];
};
export type AllocationConfig = {
  costCenterTags: string[];
  sharedValues: string[];
  unitTag: string;
  unitLabel: string;
  updatedAt: string | null;
};

export type DatabaseHealth = {
  generatedAt: string;
  controlPlane: {
    engine: string;
    reachable: boolean;
    latencyMs: number | null;
    error?: string;
  };
  analytical: {
    engine: string;
    path: string;
    exists: boolean;
    sizeBytes: number;
    modifiedAt: string | null;
    ageSeconds: number | null;
    writerLeaseHeld: boolean | null;
    note: string;
    error?: string;
  };
};

export type AdminJob = {
  source: string;
  label: string;
  schedule: string;
  observedAt: string | null;
  rowCount: number;
  health?: string;
  stale: boolean;
  nextExpectedAt: string | null;
  lastAttemptStatus?: string;
  lastAttemptMessage?: string;
  triggerSource: string;
};

export type RetentionPolicy = {
  name: string;
  days: number | null;
  setting: string;
  note: string;
};

export type AuditEntry = {
  surface: string;
  scope: string;
  updatedBy: string;
  updatedAt: string | null;
};

export type AiIntelligenceConfig = {
  provider: "deepseek" | "openrouter" | "foundry";
  fastModel: string;
  deepModel: string;
  overrideActive: boolean;
  updatedBy: string;
  updatedAt: string | null;
  keys: {
    deepseek: { configured: boolean; masked: string };
    openrouter: { configured: boolean; masked: string };
    foundry: { configured: boolean; masked: string };
  };
};

export type BudgetReport = {
  configured: boolean;
  period?: {
    monthStart: string;
    finalizedThrough: string;
    daysInMonth: number;
    elapsedFinalizedDays: number;
  };
  targets: {
    scopeType: string;
    scopeId: string;
    monthlyAmount: number;
    currency: string;
    mtdActual?: number;
    projectedMonthly?: number;
    burnPercent?: number | null;
    projectedPercent?: number | null;
    status?: string;
  }[];
};

export type UnitEconomicsReport = {
  configured: boolean;
  config?: AllocationConfig;
  summary?: {
    dimensionLabel: string;
    unitCount: number;
    /** Actual cost, current calendar month to the latest finalized billed day. */
    totalM2DCost: number;
    /** Previous complete calendar month; null when any scope is not fully covered. */
    totalLastMonthCost: number | null;
    /** @deprecated Alias of totalM2DCost (renamed 2026-09); removed next release. */
    totalMonthlyCost?: number;
    unattributedCost: number;
    attributedPercent: number | null;
  };
  units?: {
    name: string;
    resourceCount: number;
    /** Actual cost, current calendar month to the latest finalized billed day. */
    m2dCost: number;
    /** Previous complete calendar month; null when any resource's scope is not fully covered. */
    lastMonthCost: number | null;
    /** @deprecated Alias of m2dCost (renamed 2026-09); removed next release. */
    monthlyCost?: number;
    percentOfTotal: number | null;
  }[];
};

export type ExecutiveSummary = {
  generatedAt: string;
  spend: Overview["periodComparison"];
  topServices: { name: string; mtdActual: number }[];
  serviceComposition: {
    periodStart: string;
    currency: string;
    billingServices: { name: string; amount: number }[];
    economicCategories: { name: string; amount: number }[];
    sources: { name: string; amount: number }[];
    mixedSourceClassification: boolean;
    note: string;
  };
  budgets: BudgetReport | null;
  anomalies: { count?: number; dailyIncrease?: number };
  savings: SavingsReport["summary"];
  allocation: { allocatedPercent: number | null; unallocatedCost: number } | null;
};

export type AllocationReport = {
  configured: boolean;
  config: AllocationConfig;
  summary?: {
    /** Actual cost, current calendar month to the latest finalized billed day. */
    totalM2DCost: number;
    /** @deprecated Alias of totalM2DCost (renamed 2026-09); removed next release. */
    totalMonthlyCost?: number;
    allocatedPercent: number | null;
    sharedPool: number;
    unallocatedCost: number;
    unallocatedResourceCount: number;
    centerCount: number;
  };
  centers?: {
    name: string;
    resourceCount: number;
    directCost: number;
    sharedAllocation: number;
    totalCost: number;
    percentOfTotal: number | null;
  }[];
};

export type TagHygieneReport = {
  summary: {
    resourceCount: number;
    excludedCount: number;
    taggedPercent: number | null;
    compliantPercent: number | null;
    /** Actual cost, current calendar month to the latest finalized billed day. */
    totalM2DCost: number;
    taggedCostPercent: number | null;
    untaggedM2DCost: number;
    /** @deprecated Alias of totalM2DCost (renamed 2026-09); removed next release. */
    totalMonthlyCost?: number;
    /** @deprecated Alias of untaggedM2DCost (renamed 2026-09); removed next release. */
    untaggedMonthlyCost?: number;
    requiredTags: string[];
  };
  missingByRequiredTag: { tag: string; missingCount: number }[];
  bySubscription: {
    subscriptionId: string;
    subscriptionName: string;
    resources: number;
    tagged: number;
    compliant: number;
    cost: number;
    untaggedCost: number;
    taggedPercent: number | null;
    compliantPercent: number | null;
  }[];
  topUntagged: {
    resourceId: string;
    name: string;
    resourceType: string;
    subscriptionId: string;
    /** Actual cost, current calendar month to the latest finalized billed day. */
    m2dCost: number;
    /** @deprecated Alias of m2dCost (renamed 2026-09); removed next release. */
    monthlyCost?: number;
  }[];
};

export type GovernanceReport = {
  summary: {
    evaluated: number;
    compliant: number;
    nonCompliant: number;
    exempt: number;
    unknown: number;
    assignmentCount: number;
    compliancePercent: number | null;
    observedAt: string | null;
  };
  bySubscription: {
    id: string;
    name: string;
    evaluated: number;
    compliant: number;
    nonCompliant: number;
    exempt: number;
    assignmentCount: number;
    compliancePercent: number | null;
  }[];
  assignments: {
    subscriptionId: string;
    subscriptionName: string;
    assignmentId: string;
    assignmentName: string;
    evaluated: number;
    compliant: number;
    nonCompliant: number;
    exempt: number;
    unknown: number;
    resourceCount: number;
    definitionCount: number;
  }[];
  resources: {
    subscriptionId: string;
    subscriptionName: string;
    assignmentId: string;
    assignmentName: string;
    definitionId: string;
    definitionName: string;
    complianceState: string;
    resourceId: string;
    resourceName: string;
    resourceType: string;
    region: string;
    exemptionId: string;
    evaluatedAt: string;
  }[];
  lineage: { source: string; scope: string; limitation: string };
};

export type SourceRun = {
  source: string;
  scopeId: string;
  startedAt: string;
  completedAt: string | null;
  status: string;
  attemptCount: number;
  rowCount: number;
  retainedLastGood: boolean;
  message: string;
  lastAttemptAt: string | null;
  statusCode: number | null;
  retryAfterSeconds: number | null;
  nextRetryAt: string | null;
};

export type SyncRun = {
  id: string;
  provider: string;
  startedAt: string;
  completedAt: string | null;
  status: "queued" | "running" | "succeeded" | "failed";
  resourceCount: number;
  message: string;
  trigger: string;
  stage: string;
  stageMessage: string;
  claimedAt: string | null;
  requestedSources: string[];
  sourceRuns: SourceRun[];
};

export type InAppAlert = {
  id: string;
  kind: "anomaly" | "stale-source" | "budget";
  severity: "high" | "medium" | "low";
  title: string;
  detail: string;
  href: string;
  observedAt: string | null;
};

export type InAppAlerts = {
  generatedAt: string;
  alerts: InAppAlert[];
  errors: string[];
};

export type SourceFreshness = {
  source: string;
  label: string;
  observedAt: string | null;
  rowCount: number;
  stale: boolean;
  ageHours: number | null;
  staleAfterHours: number;
  health: "healthy" | "stale" | "degraded";
  schedule: string;
  nextExpectedAt?: string | null;
  lastAttemptAt?: string;
  lastAttemptStatus?: string;
  lastAttemptMessage?: string;
  scopeTotal?: number;
  scopeSucceeded?: number;
  retainedLastGood?: boolean;
};

export type PowerState =
  | "running"
  | "stopped"
  | "deallocated"
  | "starting"
  | "stopping"
  | "deallocating"
  | "unknown";

export type Resource = {
  resourceId: string;
  name: string;
  resourceType: string;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  kind: string;
  sku: string;
  provisioningState: string;
  managedBy: string;
  /** Normalized VM power state; null for resources that are not VMs. */
  powerState?: PowerState | null;
  /** Raw Resource Graph code, e.g. "PowerState/deallocated". */
  powerStateCode?: string;
  planPublisher?: string;
  tags: Record<string, string>;
  /** Actual cost, current calendar month to the latest finalized billed day. */
  estimatedM2DCost: number | null;
  /** Actual cost for the previous complete calendar month; null when not fully covered. */
  estimatedLastMonthCost: number | null;
  /** Amortized cost, current calendar month to the latest finalized billed day. */
  amortizedM2DCost: number | null;
  /** Amortized cost for the previous complete calendar month; null when not fully covered. */
  amortizedLastMonthCost: number | null;
  /** @deprecated Alias of estimatedM2DCost (renamed 2026-09); removed next release. */
  estimatedMonthlyCost?: number | null;
  /** @deprecated Alias of amortizedM2DCost (renamed 2026-09); removed next release. */
  amortizedMonthlyCost?: number | null;
  costCurrency: string;
  costSource: string | null;
  utilizationPercent: number | null;
  utilizationSource: string | null;
  opportunityKind: string | null;
  opportunityReason: string | null;
  estimatedMonthlySavings: number | null;
  observedAt: string;
  effectiveVirtualTags?: Record<string, { value: string; source: string; ruleName?: string }>;
};

export type InventoryChange = {
  snapshotId: string;
  previousSnapshotId: string;
  computedAt: string;
  resourceId: string;
  resourceName: string;
  resourceType: string;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  changeType: string;
  details: Record<string, { from: unknown; to: unknown }>;
  methodVersion: string;
  /** When the inventory snapshot that recorded this change was observed. */
  observedAt?: string;
};

export type InventoryChanges = {
  items: InventoryChange[];
  total: number;
  limit: number;
  offset: number;
  facets: {
    changeTypes: string[];
    subscriptions: { id: string; name: string }[];
    resourceGroups: string[];
  };
  summary: {
    total: number;
    created: number;
    deleted: number;
    configuration: number;
  };
  historicalTotal?: number;
};

export type ChangeAnomalies = {
  items: {
    snapshotId: string;
    computedAt: string;
    scopeType: string;
    scopeId: string;
    subscriptionId: string;
    resourceGroup: string;
    changeType: string;
    changeCount: number;
    baselinePoints: number;
    baselineMedian: number | null;
    mad: number | null;
    kScore: number | null;
    thresholdK: number;
    status: "warming_up" | "normal" | "anomalous";
    methodVersion: string;
  }[];
  anomalyCount: number;
  warmingUp: boolean;
};

export type Opportunity = {
  id: string;
  lifecycleStatus: "open" | "accepted" | "implemented" | "dismissed";
  source: "inventory_rule" | "azure_advisor" | "flux_intelligence";
  kind: string;
  category: string;
  impact: string;
  confidence: string;
  title: string;
  reason: string;
  resourceId: string;
  relatedResourceId: string;
  resourceName: string;
  resourceType: string;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  estimatedMonthlySavings: number | null;
  annualSavingsAmount: number | null;
  savingsCurrency: string;
  /** Projected full month: month-to-date ActualCost x days in month / days observed. */
  actualMonthlyCostRunRate: number | null;
  actualMonthlyCostBasis?: string;
  /** Actual cost for the current calendar month to the latest finalized billed day. */
  actualM2DCost: number | null;
  /** Actual cost for the previous complete calendar month; null when not fully covered. */
  actualLastMonthCost: number | null;
  mtdPeriodStart?: string | null;
  mtdPeriodEnd?: string | null;
  /** @deprecated Alias of actualMonthlyCostRunRate (renamed 2026-09); removed next release. */
  actualMonthlyCost?: number | null;
  /** @deprecated Alias of actualM2DCost (renamed 2026-09); removed next release. */
  mtdActualCost?: number | null;
  currentSku: string;
  recommendedSku: string;
  lastUpdated: string | null;
  learnMoreLink: string;
  observedAt: string;
  isCorroborated: boolean;
  corroboratedSources: string[];
  family: string;
  confidenceScore: number | null;
  firstSeen: string | null;
  lastSeen: string | null;
  ageDays: number | null;
  consecutiveCount: number | null;
  reappearedAfterRemediation: boolean;
  confidenceFactors: {
    factors: Record<string, number>;
    weights: Record<string, number>;
    contributions: Record<string, number>;
    telemetryApplicable: boolean;
    telemetryStatus: string;
    sourceCount: number;
    ageDays: number;
    evidenceFreshnessAt: string;
    methodVersion: string;
  } | null;
  confidenceMethodVersion: string;
  valuationStatus: string;
  monthlyGrossSavings: number | null;
  monthlyRiskAdjustedSavings: number | null;
  valuationCurrency: string;
  valuationSource: string;
  valuationBasis: string;
  /** False for Advisor commitment alternatives (other terms or lookbacks,
   *  or the losing side of reservations versus a savings plan) that are
   *  listed but excluded from savings totals. */
  savingsCounted?: boolean;
  savingsOverlapNote?: string;
  valuationCostSnapshotId: string;
  valuationCostType: string;
  valuationPeriodStart: string | null;
  valuationPeriodEnd: string | null;
  valuationMethodVersion: string;
  valuationComputedAt: string | null;
  currentMonthlyCostRunRate: number | null;
  targetMonthlyRetailCost: number | null;
  currentCostBasis: string;
  targetPriceBasis: string;
  targetPriceSnapshotId: string;
  targetPriceStatus: string;
  targetHourlyPrice: number | null;
  targetHoursPerMonth: number | null;
  targetMeterId: string;
  targetMeterName: string;
  targetProductName: string;
  targetPriceEffectiveStart: string | null;
  priceOperatingSystem: string;
  priceLicenseModel: string;
  actionability:
    | "actionable_now"
    | "portfolio_review"
    | "evidence_needed"
    | "governance_review";
  actionabilityReason: string;
  recommendationStatus: "candidate" | "evidence_needed" | "validated" | "financially_qualified" | "dismissed" | "suppressed";
  executionStatus: "not_requested" | "owner_approval_needed" | "prechecks_needed" | "change_approval_needed" | "execution_ready" | "executed" | "verified" | "rolled_back" | "suppressed";
  executionBlockers: string[];
  acknowledgement: OpportunityAcknowledgement | null;
  /** Where the right-sizing plan places this VM: the linked board, else the current plan board. */
  planPlacement: OpportunityPlanPlacement | null;
};

export type OpportunityAcknowledgementStatus = "none" | "planned" | "accepted_risk" | "snoozed";

export type OpportunityAcknowledgementFilter =
  | "open"
  | "acknowledged"
  | "planned"
  | "accepted_risk"
  | "snoozed"
  | "in_plan"
  | "all";

export type OpportunityAcknowledgement = {
  /** Status in force now; an ended snooze reads "none" with snoozeExpired set. */
  status: OpportunityAcknowledgementStatus;
  snoozeDays: 30 | 60 | null;
  snoozeUntil: string | null;
  snoozeExpired: boolean;
  note: string;
  planBoardId: string;
  planBoardName: string;
  planBoardMissing: boolean;
  /** Hidden from the default open view. */
  hidden: boolean;
  matchedBy: "id" | "resource_family";
  recordedOpportunityId: string;
  updatedBy: string;
  updatedAt: string | null;
};

export type OpportunityPlanPlacement = {
  boardId: string;
  boardName: string;
  bucketKey: string;
  label: string;
  decision: string;
};

export type OpportunityAcknowledgementCounts = {
  open: number;
  acknowledged: number;
  planned: number;
  acceptedRisk: number;
  snoozed: number;
  inPlan: number;
  expiredSnoozes: number;
};

export type OpportunityCurrentPlan = { boardId: string; boardName: string; isPrimary: boolean };

export type OpportunityAcknowledgementContext = {
  filter: OpportunityAcknowledgementFilter;
  currentPlan: OpportunityCurrentPlan | null;
  counts: OpportunityAcknowledgementCounts | null;
};

/** Omitted status or note keeps the current value. */
export type OpportunityAcknowledgementChange = {
  status?: OpportunityAcknowledgementStatus;
  snoozeDays?: 30 | 60 | null;
  note?: string;
  planAction?: "keep" | "associate" | "remove";
  boardId?: string;
};

export type OpportunityAcknowledgementResult = {
  opportunityId: string;
  changed: boolean;
  acknowledgement: OpportunityAcknowledgement | null;
  planPlacement: OpportunityPlanPlacement | null;
};

export type OpportunityAcknowledgementHistoryEntry = {
  opportunityId: string;
  changes: string[];
  status: OpportunityAcknowledgementStatus;
  snoozeDays: number | null;
  snoozeUntil: string | null;
  note: string;
  planBoardId: string;
  actor: string;
  occurredAt: string | null;
};

export type OpportunityAcknowledgementDetail = {
  opportunityId: string;
  acknowledgement: OpportunityAcknowledgement | null;
  planPlacement: OpportunityPlanPlacement | null;
  currentPlan: OpportunityCurrentPlan | null;
  history: OpportunityAcknowledgementHistoryEntry[];
};

export type Opportunities = {
  items: Opportunity[];
  total: number;
  limit: number;
  offset: number;
  acknowledgements?: OpportunityAcknowledgementContext;
  facets: {
    resourceTypes: string[];
    subscriptions: { id: string; name: string }[];
    regions: string[];
    sources: string[];
    categories: string[];
    confidences: string[];
    actionabilities: string[];
  };
  summary: {
    total: number;
    highImpact: number;
    highConfidenceFlux: number;
    estimatedMonthlySavings: number;
    annualSavings: number;
    corroborated: number;
    distinctResources: number;
    subscriptionScoped: number;
    costExposure: number;
    valuedCount: number;
    monthlyGrossValue: number;
    monthlyRiskAdjustedValue: number;
    skuValuedCount: number;
    skuCurrentMonthlyCost: number;
    skuTargetMonthlyCost: number;
    portfolio: {
      detected: number;
      actionableNow: number;
      portfolioReview: number;
      evidenceNeeded: number;
      governanceReview: number;
      valued: number;
      corroborated: number;
      telemetryReady: number;
      actionableBySource: {
        source: string;
        count: number;
      }[];
    };
  };
  diagnostics: {
    sourceRows: {
      source: string;
      rawRows: number;
      uniqueIds: number;
      duplicates: number;
    }[];
    visibleActions: number;
    distinctResources: number;
    subscriptionScoped: number;
  };
};

export type Inventory = {
  items: Resource[];
  total: number;
  limit: number;
  offset: number;
  facets: {
    resourceTypes: string[];
    subscriptions: { id: string; name: string }[];
    regions: string[];
    powerStates: PowerState[];
    virtualTagDimensions: VirtualTagDimension[];
  };
};

export type TelemetryMetric = {
  source: string;
  metric: string;
  unit: string;
  windowStart: string;
  windowEnd: string;
  sampleCount: number;
  coveragePercent: number;
  average: number | null;
  p95: number | null;
  maximum: number | null;
  lastValue: number | null;
  lastObservedAt: string | null;
  aggregationMethod: string;
  lineage: Record<string, unknown>;
};

export type ExpertExplorerResult = {
  question: string;
  sql: string;
  columns: string[];
  /** Absent from responses produced before the types field shipped. */
  types?: string[];
  rows: unknown[][];
  truncated: boolean;
  rowLimit: number;
  durationMs: number;
  chartType: string;
  xKey: string;
  yKeys: string[];
  seriesKey: string | null;
  explanation: string;
  assumptions: string[];
};

export type ResourceTelemetry = {
  resourceId: string;
  costDaily: {
    date: string;
    actual: number | null;
    amortized: number | null;
    currency: string;
  }[];
  sampleSeries: {
    source: string;
    metric: string;
    unit: string;
    points: { t: string; value: number }[];
  }[];
  metrics: TelemetryMetric[];
  azureMonitorAttempt: {
    status: "covered" | "no_data" | "error";
    metricCount: number;
    message: string;
    observedAt: string;
  } | null;
  logicMonitorAttempt: {
    status: "covered" | "no_data" | "error";
    metricCount: number;
    message: string;
    observedAt: string;
  } | null;
  matches: {
    source: string;
    sourceResourceId: string;
    sourceName: string;
    status: string;
    method: string;
    confidence: string;
    observedAt: string;
  }[];
  rightsizingAssessment: {
    computedAt: string;
    kind: string;
    status: string;
    currentSku: string;
    targetSku: string;
    evidenceWindowDays: number;
    coverageFlag: string;
    telemetrySource: string;
    cpuP95: number | null;
    cpuMaximum: number | null;
    memoryP95: number | null;
    networkInP95: number | null;
    networkOutP95: number | null;
    metricCoveragePercent: number | null;
    estimatedMonthlySaving: number | null;
    currency: string;
    valueSource: string;
    reason: string;
    evidence: Record<string, unknown>;
    methodVersion: string;
  } | null;
};

export type RightsizingRecommendations = {
  items: {
    runId: string;
    computedAt: string;
    resourceId: string;
    resourceName: string;
    subscriptionId: string;
    subscriptionName: string;
    resourceGroup: string;
    region: string;
    kind: string;
    status: string;
    currentSku: string;
    targetSku: string;
    evidenceWindowDays: number;
    coverageFlag: string;
    telemetrySource: string;
    cpuP95: number | null;
    cpuMaximum: number | null;
    memoryP95: number | null;
    networkInP95: number | null;
    networkOutP95: number | null;
    metricCoveragePercent: number | null;
    estimatedMonthlySaving: number | null;
    currency: string;
    valueSource: string;
    reason: string;
    evidence: {
      logicMonitorMatched?: boolean;
      logicMonitorMetricsUsed?: boolean;
    };
    methodVersion: string;
  }[];
  total: number;
  limit: number;
  offset: number;
  summary: {
    virtualMachines: number;
    candidates: number;
    warmingUp: number;
    needsReview: number;
    insufficient: number;
    covered: number;
    estimatedMonthlySaving: number;
  };
};

export type TelemetryStatus = {
  virtualMachineCount: number;
  azureMonitorCovered: number;
  azureMonitorAttempted: number;
  azureMonitorNoData: number;
  azureMonitorErrors: number;
  logicMonitorMatched: number;
  logicMonitorAmbiguous: number;
  logicMonitorUnmatched: number;
  logicMonitorMetricCovered: number;
  logicMonitorCheckpointed: number;
  logicMonitorOldestCheckpoint: string | null;
  logicMonitorNewestCheckpoint: string | null;
  logAnalyticsMetricCovered?: number;
  logAnalyticsCollectedThrough?: string | null;
  bySubscription: {
    subscriptionId: string;
    subscriptionName: string;
    virtualMachines: number;
    azureMonitorAttempted: number;
    azureMonitorCovered: number;
    azureMonitorNoData: number;
    azureMonitorErrors: number;
    logicMonitorMatched: number;
    logicMonitorCovered: number;
    candidates: number;
    warmingUp: number;
    insufficient: number;
    logAnalyticsCovered?: number;
  }[];
  runs: {
    source: string;
    id: string;
    trigger: string;
    startedAt: string;
    completedAt: string | null;
    status: string;
    processedCount: number;
    message: string;
  }[];
};

export type FinOpsToolkitStatus = {
  datasets: {
    dataset: string;
    toolkitVersion: string;
    upstreamCommit: string;
    sourceUrl: string;
    sha256: string;
    importedAt: string;
    rowCount: number;
    license: string;
  }[];
};

export type CostHistoryStatus = {
  latestRun: {
    runId: string;
    startedAt: string;
    completedAt: string | null;
    status: "running" | "succeeded" | "partial" | "failed";
    expectedScopes: number;
    completedScopes: number;
    failedScopes: number;
    rowCount: number;
    message: string;
  } | null;
  scopes: {
    runId: string;
    subscriptionId: string;
    subscriptionName: string;
    costType: "ActualCost" | "AmortizedCost";
    startedAt: string;
    completedAt: string | null;
    status: "running" | "succeeded" | "failed";
    queryStart: string;
    queryEnd: string;
    rowCount: number;
    retainedLastGood: boolean;
    statusCode: number | null;
    message: string;
    attemptCount: number;
    retryCount: number;
    lastAttemptAt: string | null;
    nextRetryAt: string | null;
    retryAfterSeconds: number | null;
  }[];
  backfill: {
    completedPeriods: number;
    failedPeriods: number;
    runningPeriods: number;
    periods: {
      subscriptionId: string;
      subscriptionName: string;
      costType: "ActualCost" | "AmortizedCost";
      periodStart: string;
      periodEnd: string;
      status: "running" | "succeeded" | "failed" | "unsupported";
      attemptCount: number;
      rowCount: number;
      firstAttemptAt: string | null;
      lastAttemptAt: string | null;
      completedAt: string | null;
      nextRetryAt: string | null;
      statusCode: number | null;
      message: string;
      source: string;
    }[];
  };
};

export type CostCoverage = {
  windowStart: string;
  windowEnd: string;
  scopeCount: number;
  reportingScopeCount: number;
  completeScopes: number;
  blockedScopes: number;
  expectedScopeDays: number;
  ingestedScopeDays: number;
  verifiedEmptyScopeDays: number;
  accountedScopeDays: number;
  missingScopeDays: number;
  /** Accounted (ingested plus verified-empty) share of expected days. */
  coveragePercent: number | null;
  /** Days carrying actual rows, excluding verified-empty days. */
  ingestedPercent: number | null;
  scopes: {
    subscriptionId: string;
    subscriptionName: string;
    costType: "ActualCost" | "AmortizedCost";
    windowStart: string;
    windowEnd: string;
    expectedDays: number;
    ingestedDays: number;
    verifiedEmptyDays: number;
    accountedDays: number;
    missingDays: number;
    blocked: boolean;
    blockedReason: string;
    coveragePercent: number | null;
    ingestedPercent: number | null;
    firstIngestedDay: string | null;
    missingRanges: { start: string; end: string }[];
    missingRangesTruncated: boolean;
  }[];
};

export type TelemetryCoverage = {
  totalVms: number;
  coveredVms: number;
  coveredPercent: number | null;
  lowCoverageVms: number;
  lowCoverageThresholdPercent: number;
  /** Actual cost, current calendar month to the latest finalized billed day. */
  totalM2DCost: number;
  uncoveredM2DCost: number;
  coveredM2DCost: number;
  /** @deprecated Aliases of the *M2DCost fields (renamed 2026-09); removed next release. */
  totalMonthlyCost?: number;
  uncoveredMonthlyCost?: number;
  coveredMonthlyCost?: number;
  bySource: {
    source: string;
    vmCount: number;
    averageCoveragePercent: number;
  }[];
  uncovered: {
    resourceId: string;
    name: string;
    subscriptionName: string;
    /** Actual cost, current calendar month to the latest finalized billed day. */
    estimatedM2DCost: number;
    /** @deprecated Alias of estimatedM2DCost (renamed 2026-09); removed next release. */
    estimatedMonthlyCost?: number;
  }[];
  uncoveredTruncated: boolean;
};

export type SloReport = {
  generatedAt: string;
  worstState: "ok" | "unknown" | "warn" | "breach";
  objectives: {
    key: string;
    label: string;
    description: string;
    unit: string;
    direction: "above" | "below";
    warn: number;
    breach: number;
    runbook: string;
    value: number | null;
    state: "ok" | "unknown" | "warn" | "breach";
    tracked: {
      state: string;
      since: string | null;
      lastNotified: string | null;
    } | null;
  }[];
};

export type RecommendationQuality = {
  status: "healthy" | "review" | "failed";
  asOf: string;
  storedActive: number;
  uniqueIds: number;
  semanticActions: number;
  duplicateIds: number;
  semanticDuplicates: number;
  subscriptionScoped: number;
  resolvedResources: number;
  unresolvedResources: number;
  estateResources: number;
  recommendationsPerResource: number;
  portfolio: {
    detected: number;
    actionableNow: number;
    portfolioReview: number;
    evidenceNeeded: number;
    governanceReview: number;
    valued: number;
    corroborated: number;
    telemetryReady: number;
    actionableBySource: { source: string; count: number }[];
  };
  checks: {
    name: string;
    status: "passed" | "review" | "failed";
    value: number;
    message: string;
  }[];
  method: string;
};

export type OperationalHealth = {
  status: "healthy" | "degraded" | "critical";
  asOf: string;
  summary: {
    healthySources: number;
    staleSources: number;
    degradedSources: number;
    incompleteCostDatasets: number;
    queuedRuns: number;
    runningRuns: number;
  };
  worker: {
    status: "ready" | "busy" | "stalled";
    queuedRuns: number;
    runningRuns: number;
    oldestActiveAt: string | null;
    activeAgeMinutes: number | null;
    latestRun: SyncRun | null;
  };
  sources: SourceFreshness[];
  costDatasets: CostDatasetStatus[];
  recommendations: RecommendationQuality;
};

export type AzureIntegration = {
  name: string;
  tenantId: string;
  enabled: boolean;
  authMode: "local_powershell" | "managed_identity";
  subscriptions: { subscriptionId: string; label: string }[];
  lastSyncAt: string | null;
  lastSyncStatus: string;
  lastSyncMessage: string;
  updatedAt: string | null;
  latestSync?: SyncRun | null;
  sourceFreshness?: SourceFreshness[];
};

export type VirtualTagDimension = {
  key: string;
  name: string;
  description: string;
  status: "active" | "inactive";
  version: number;
  updatedBy: string;
  updatedAt: string | null;
  implicit: boolean;
  /** Display order; 0 = unordered (sorted by name after ordered dimensions). */
  position?: number;
  /** Closed value list; null = open vocabulary (any value allowed). */
  allowedValues?: string[] | null;
};

export type VirtualTagCondition = {
  field: string;
  operator: string;
  key?: string;
  value?: string;
  values?: string[];
};

export type VirtualTagRule = {
  ruleId: string;
  name: string;
  tagKey: string;
  tagValue: string;
  priority: number;
  effect: "include" | "exclude";
  conditions: { combinator?: "and" | "or"; conditions?: VirtualTagCondition[]; groups?: unknown[]; [key: string]: unknown };
  status: "active" | "inactive";
  effectiveFrom: string | null;
  effectiveTo: string | null;
  version: number;
  updatedBy: string;
  updatedAt: string | null;
};

export type VirtualTagPreview = {
  matchedCount: number;
  totalResources: number;
  matchedMonthlyCost: number;
  sample: { resourceId: string; name: string; resourceGroup: string; region: string; monthlyCost: number }[];
};

export type VirtualTagReport = {
  dimension: string;
  dimensions: VirtualTagDimension[];
  costType: string;
  currency: string;
  summary: { totalCost: number; classifiedCost: number; classifiedPercent: number | null; valueCount: number; resourceCount: number };
  values: { value: string; cost: number; resourceCount: number; percentOfTotal: number | null; sources: Record<string, number> }[];
  monthly: { month: string; value: string; cost: number }[];
  resources: { resourceId: string; name: string; subscriptionName: string; resourceGroup: string; resourceType: string; value: string; source: string; cost: number }[];
  resourcesTruncated: boolean;
  lineage: { costSource: string; tagEvaluation: string; precedence: string; limitation: string };
};

export type CommitmentOptimizerStatus = {
  enabled: boolean;
  algorithmVersion: string;
  /** The newest run of any status: it may have failed or still be running. */
  latestRun: CommitmentOptimizerRun | null;
  /** The newest completed run, which the page opens by default. */
  latestCompletedRun: CommitmentOptimizerRun | null;
  readinessLevels: string[];
  riskProfiles: string[];
};

export type CommitmentOptimizerRun = {
  runId: string;
  requestedBy: string;
  startedAt: string | null;
  completedAt: string | null;
  status: string;
  riskProfile: string;
  term: string;
  lookbackDays: number;
  algorithmVersion: string;
  readiness: string;
  currency: string;
  recommendedPortfolio: string;
  error?: string;
};

export type CommitmentOptimizerGate = {
  name: string;
  passed: boolean;
  severity: string;
  detail: string;
};

export type CommitmentPortfolioSummary = {
  hours: number;
  totalCost: number;
  paygEquivCost: number;
  listEquivCost: number;
  savings: number;
  contractedEsr: number;
  listEsr: number;
  coverage: number;
  riUtilization: number;
  spUtilization: number;
  waste: number;
  wastePercent: number;
  downsideSavings: number;
  annualizedCost: number;
  annualizedSavings: number;
};

export type CommitmentRecommendation = {
  recommendationId: string;
  scenarioId: string;
  action: string;
  commitmentType: string;
  sku: string;
  region: string;
  flexibilityGroup: string;
  quantity: number;
  normalizedQuantity: number;
  hourlyCommitment: number;
  term: string;
  scope: string;
  expectedCost: number;
  expectedSavings: number;
  utilization: number;
  waste: number;
  coverage: number;
  confidence: string;
  rationale: string;
  evidence: Record<string, unknown>;
  status: string;
  decisionBy: string | null;
  decisionAt: string | null;
  decisionNote: string | null;
};

export type CommitmentScenario = {
  scenarioId: string;
  name: string;
  portfolio: string;
  term: string;
  scope: string;
  demandFactor: number;
  totalCost: number;
  paygEquivCost: number;
  savings: number;
  contractedEsr: number;
  listEsr: number;
  coverage: number;
  riUtilization: number;
  spUtilization: number;
  waste: number;
  overage: number;
  downsideSavings: number;
  metrics: Record<string, number>;
};

export type CommitmentOptimizerBacktest = {
  inSampleSavings: number;
  holdoutSavings: number;
  holdoutRiUtilization: number;
  holdoutSpUtilization: number;
  holdoutWaste: number;
  inSampleSpUtilization: number;
  trainHours: number;
  holdoutHours: number;
  stable: boolean;
};

export type CommitmentOptimizerReviewEvent = {
  type: string;
  detail: string;
  commitmentType?: string;
  commitmentId?: string;
  expiryDate?: string;
};

export type CommitmentOptimizerRunDetail = {
  run: CommitmentOptimizerRun & {
    gates: CommitmentOptimizerGate[];
    summary: {
      windowStart?: string;
      windowEnd?: string;
      lookbackDays?: number;
      // periodHours is the wall-clock length of one charge period, which is
      // the grain the run was actually simulated at: 1 for an hourly FOCUS
      // export, 24 for a daily one.
      grain?: {
        grainMinutes: number;
        hourly: boolean;
        periodHours?: number;
        observedHours: number;
        duplicateGroups: number;
      };
      currency?: string;
      priceSheetCurrency?: string;
      priceSheetAvailable?: boolean;
      directionalPricing?: boolean;
      usageStats?: Record<string, number>;
      existingCommitments?: { reservations: number; savingsPlans: number };
      portfolios?: Record<string, CommitmentPortfolioSummary>;
      recommendedPortfolio?: string;
      riskProfile?: string;
      frontier?: string[];
      reconciliation?: { tolerancePercent: number; overall: string; checks: Record<string, { flux: number | null; azure: number | null; status: string; variancePercent: number | null }> };
      backtest?: CommitmentOptimizerBacktest | null;
      reviewEvents?: CommitmentOptimizerReviewEvent[];
      algorithmVersion?: string;
      error?: string;
      [key: string]: unknown;
    };
    error: string;
  };
  scenarios: CommitmentScenario[];
  recommendations: CommitmentRecommendation[];
};

export type CommitmentRunComparisonProjection = {
  runId: string;
  startedAt: string | null;
  readiness: string;
  riskProfile: string;
  term: string;
  lookbackDays: number;
  algorithmVersion: string;
  recommendedPortfolio: string;
  annualizedCost: number;
  annualizedSavings: number;
  contractedEsr: number;
  coverage: number;
  purchaseLines: number;
  currency: string;
};

export type CommitmentRunComparison = {
  base: CommitmentRunComparisonProjection;
  compare: CommitmentRunComparisonProjection;
  deltas: {
    annualizedCost: number;
    annualizedSavings: number;
    contractedEsr: number;
    coverage: number;
    purchaseLines: number;
  };
  recommendationChanged: boolean;
  savingsDriftPercent: number;
  materialityThresholdPercent: number;
  materialChange: boolean;
};

export type CommitmentOptimizerHour = {
  hour: string;
  demandNormalized: number;
  riCapacity: number;
  riUsed: number;
  riUnused: number;
  riCoveredCost: number;
  spCommitment: number;
  spUsed: number;
  spWaste: number;
  spCoveredCost: number;
  paygCost: number;
  overageCost: number;
  totalCost: number;
};

// --- Knowledge service (api/knowledge_routes.py) -------------------------------

export type KnowledgeEntity = {
  entityId: string;
  entityType: string;
  displayName: string;
  canonicalId: string;
  provider: string;
  subscriptionId: string;
  resourceGroup: string;
  region: string;
  status: string;
  properties: Record<string, unknown>;
  unresolved?: boolean;
};

/**
 * An entity reference as the knowledge service returns it at an edge or
 * member endpoint: a full entity, or a stub carrying only ``entityId`` (plus
 * ``unresolved: true`` for a target the store could not resolve). Stubs have
 * no displayName, canonicalId, entityType or properties.
 */
export type KnowledgeEntityRef = KnowledgeEntity | ({ entityId: string; unresolved?: boolean } & Partial<Omit<KnowledgeEntity, "entityId" | "unresolved">>);

export type KnowledgeEvidence = {
  evidenceId: string;
  sourceSystem: string;
  locator: string;
  sourceVersion: string;
  capturedAt: string | null;
  checksum: string;
  status: string;
  summary: Record<string, unknown>;
};

export type KnowledgeAssertion = {
  assertionId: string;
  version: number;
  subjectId: string;
  predicate: string;
  label: string;
  objectId: string | null;
  value: string | null;
  sourceSystem: string;
  sourceRecord: string;
  sourceVersion: string;
  sourceTimestamp: string | null;
  assertionKind: string;
  methodVersion: string;
  confidenceLevel: string;
  confidenceReasons: string[];
  evidenceRefs: string[];
  assertedBy: string;
  reviewStatus: string;
  validFrom: string | null;
  validTo: string | null;
  recordedFrom: string | null;
  recordedTo: string | null;
  firstObservedAt: string | null;
  lastObservedAt: string | null;
  evidence?: KnowledgeEvidence[];
};

export type KnowledgeEdge = KnowledgeAssertion & {
  direction: "in" | "out";
  other: KnowledgeEntityRef | null;
  readable: string;
};

export type KnowledgeContext = {
  schemaVersion: string;
  generation: string | null;
  generationCreatedAt: string | null;
  publication: string | null;
  /** Set after a rollback: every read is pinned to what Flux knew at this instant. */
  pinnedKnownAt?: string | null;
};

export type KnowledgeReview = {
  reviewId: string;
  subjectId: string;
  assertionId: string;
  dimension: string;
  proposedValue: string;
  decision: "confirmed" | "rejected";
  rationale: string;
  actor: string;
  createdAt: string;
  expectedVersion: number;
  applied: string;
  expiresAt: string | null;
};

export type KnowledgeEntityView = KnowledgeContext & {
  entity: KnowledgeEntity;
  classifications: (KnowledgeAssertion & { review?: KnowledgeReview | null })[];
  reviews?: KnowledgeReview[];
  relationshipCounts: { outgoing: number; incoming: number };
  pinnedKnownAt?: string | null;
};

export type KnowledgeNeighbors = KnowledgeContext & {
  root: KnowledgeEntity;
  edges: KnowledgeEdge[];
  total: number;
  returned: number;
  offset: number;
  limit: number;
  truncated: boolean;
  hiddenByScope: number;
  coverage: Record<string, string>;
};

export type KnowledgeExplanation = KnowledgeContext & {
  assertion: KnowledgeAssertion;
  subject: KnowledgeEntityRef;
  object: KnowledgeEntityRef | null;
  readable: string;
  history: KnowledgeAssertion[];
  evidence: KnowledgeEvidence[];
};

export type KnowledgeCost = KnowledgeContext & {
  entity: KnowledgeEntity;
  window?: { start: string | null; endInclusive: string | null; days?: number; basis?: string };
  cost:
    | null
    | {
        currency?: string;
        amortized?: number | null;
        actual?: number | null;
        storage?: number | null;
        monthlyEstimate?: number | null;
        basisNote?: string;
        byType?: { costType: string; currency: string; amount: number }[];
        mixedCurrency?: boolean;
      };
  members?: { registered: number; priced: number; items: { entity: KnowledgeEntityRef; assertionId: string; confidenceLevel: string }[] };
  profileStorage?: { entity: KnowledgeEntityRef; assertionId: string; confidenceLevel: string; reasons: string[] }[];
  included?: { entity: KnowledgeEntityRef; assertionId: string; confidenceLevel: string; amounts: Record<string, number> }[];
  self?: { amounts: Record<string, number> };
  coverage: Record<string, unknown>;
  hiddenByScope?: number;
  warnings: string[];
};

export type KnowledgeSearch = KnowledgeContext & { items: KnowledgeEntity[]; truncated: boolean };

export type KnowledgeGraphSpec = {
  schemaVersion?: string;
  roots: string[];
  mode: "neighborhood" | "dependencies" | "ownership" | "cost";
  predicates?: string[];
  direction?: "in" | "out" | "both";
  depth: number;
  limit?: { nodes: number; edges: number };
  filters?: { entityTypes?: string[] };
  time?: { knownAt?: string | null; asOf?: string | null };
  explanation?: string;
};

export type KnowledgeGraphNode = KnowledgeEntity & {
  depth: number;
  classifications: { assertionId: string; value: string; confidenceLevel: string; reviewStatus: string }[];
};

export type KnowledgeGraphEdge = KnowledgeAssertion & { source: string; target: string; readable?: string };

export type KnowledgeGraphView = KnowledgeContext & {
  spec: KnowledgeGraphSpec;
  viewHash: string;
  roots: string[];
  nodes: KnowledgeGraphNode[];
  edges: KnowledgeGraphEdge[];
  groups: { entityType: string; count: number; sample: string[] }[];
  counts: { nodes: number; edges: number; visited: number; hiddenByScope: number; grouped: number };
  truncated: boolean;
  truncatedBy: string[];
  complete: boolean;
  elapsedMs: number;
  coverage: Record<string, string>;
  legend: Record<string, string>;
};

export type KnowledgeSavedView = {
  viewId: string;
  owner: string;
  name: string;
  spec: KnowledgeGraphSpec;
  notes: string;
  shared: boolean;
  createdAt: string;
  updatedAt: string;
  version: number;
};

export type KnowledgeRecommendationContext = KnowledgeContext & {
  recommendation?: KnowledgeEntity;
  entity?: KnowledgeEntity;
  recommendations?: (KnowledgeEntity & { assertionId: string })[];
  targets?: { entity: KnowledgeEntity; assertionId: string; confidenceLevel: string; reasons: string[] }[];
  decisions?: { entity: KnowledgeEntity; assertionId: string; confidenceLevel: string; reasons: string[] }[];
  requires?: { entity: KnowledgeEntity; assertionId: string; confidenceLevel: string; reasons: string[] }[];
  requiredBy?: { entity: KnowledgeEntity; assertionId: string; confidenceLevel: string; reasons: string[] }[];
  execution?: Record<string, unknown>;
  axes?: { decision: string; execution: string };
};

export type KnowledgeUnattributed = KnowledgeContext & {
  window?: { start?: string; end?: string; days?: number } | null;
  currency?: string;
  /** Absent when the estate service could not be read: the response is then only {coverage, warnings, items: []}. */
  summary?: { shared: number | null; pools: number | null; total: number | null; sharedResources: number; listed: number; hiddenByScope: number; hostsUnregistered?: number };
  byBucket?: { bucket: string; count: number; cost: number }[];
  items: { resourceId: string; name: string; resourceType: string; resourceGroup: string; bucket: string; cost: number; monthlyCost: number; entityId: string | null; inKnowledgeStore: boolean; reason: string; remedy: string }[];
  coverage: Record<string, string>;
  warnings: string[];
};

/* Estate map (docs/ESTATE-MAP.md §2): GET /api/knowledge/estate-map. */
export type EstateMapKind = "vm" | "host_pool" | "storage_account" | "sql_vm_registration" | "log_workspace" | "external";

export type EstateMapNode = {
  id: string;
  label: string;
  kind: EstateMapKind | string;
  canonicalId: string;
  subscriptionId: string;
  subscriptionName: string;
  resourceGroup: string;
  region: string;
  env: string;
  workload: string;
  hostPool: string | null;
  monthlyCost: number | null;
  attached?: { disks: number; nics: number } | null;
  recommendations?: { open: number; monthlySavings: number } | null;
  status: "live" | "dormant" | "suspect" | "" | string;
  flags: string[];
  traffic?: { flows: number; peers: number } | null;
};

export type EstateMapEdge = {
  id: string;
  source: string;
  target: string;
  kind: "member_of" | "uses" | "talks_to" | string;
  flows: number | null;
  bytes: number | null;
  ports: string[];
  lastSeen: string | null;
};

export type EstateMapFacet = { id: string; name?: string; count: number };

export type EstateMap = {
  generationId: string | null;
  publicationId: string | null;
  builtAt: string | null;
  window: { flowDays: number; costDays: number };
  nodes: EstateMapNode[];
  edges: EstateMapEdge[];
  facets: {
    subscriptions: EstateMapFacet[];
    resourceGroups: EstateMapFacet[];
    regions: EstateMapFacet[];
    envs: EstateMapFacet[];
    kinds: EstateMapFacet[];
    workloads: EstateMapFacet[];
  };
  totals: { nodes: number; edges: number; hiddenByScope: number };
  truncated: { nodes: boolean; edges: boolean; droppedEdges: number; minFlowsApplied: number };
  limits: { maxNodes: number; maxEdges: number };
  warnings: string[];
};
