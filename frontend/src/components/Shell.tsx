import {
  Boxes,
  ChartNoAxesCombined,
  Compass,
  ChevronRight,
  CloudCog,
  Eye,
  GitCompareArrows,
  LayoutDashboard,
  Lightbulb,
  LogOut,
  Menu,
  Monitor,
  MonitorSmartphone,
  Moon,
  Network,
  Palette,
  PiggyBank,
  Scaling,
  Search,
  Sparkles,
  Sun,
  TrendingUp,
  UserRound,
  X,
} from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";

import { useFeatures } from "../features";
import { useDialogFocus } from "../hooks/useDialog";
import { REPORT_EXTENSIONS } from "../reportExtensions";
import { useTheme, themeVariants, type ThemePreference, type ThemeVariant } from "../theme";
import type { Page, Session, SourceFreshness } from "../types";
import { useBusy } from "../useBusy";
import { navigateWithParams } from "../viewState";

import { AlertBell } from "./AlertBell";
import { CommandPalette, type PaletteCommand } from "./CommandPalette";
import { DataFreshnessPanel } from "./DataFreshnessPanel";
import { Logo } from "./Logo";

type NavigationItem = { id: Page; label: string; icon: typeof Boxes };

// Report tabs the palette can open (ReportsPage's REPORT_TABS; kept here so
// the shell does not import the lazily loaded Reports page).
const REPORT_TAB_COMMANDS: [string, string][] = [
  ["cost", "Cost analysis"],
  ["optimization", "Optimization"],
  ["disk-tiering", "Disk tiering"],
  ["sql", "SQL"],
  ["storage-audit", "Dormant storage"],
  ["planning", "Financial planning"],
  ["geography", "Geography"],
  ["governance", "Governance & allocation"],
  ...REPORT_EXTENSIONS.map(({ id, label }): [string, string] => [id, label]),
];

const navigation: { label: string; items: NavigationItem[] }[] = [
  {
    label: "Workspace",
    items: [
      { id: "overview", label: "Overview", icon: LayoutDashboard },
      { id: "inventory", label: "Inventory", icon: Boxes },
      { id: "changes", label: "Changes", icon: GitCompareArrows },
      { id: "watch", label: "Watch", icon: Eye },
      { id: "avd", label: "Virtual Desktop", icon: MonitorSmartphone },
    ],
  },
  {
    label: "FinOps",
    items: [
      { id: "cost-analysis", label: "Cost analysis", icon: ChartNoAxesCombined },
      { id: "cost-anomalies", label: "Cost anomalies", icon: TrendingUp },
      { id: "reports", label: "Reports", icon: ChartNoAxesCombined },
      { id: "analytics", label: "Explore (Beta)", icon: Compass },
      { id: "opportunities", label: "Opportunities", icon: Lightbulb },
      { id: "rightsizing", label: "Right-sizing plan", icon: Scaling },
      { id: "commitments", label: "Commitment optimizer", icon: PiggyBank },
    ],
  },
  {
    // Shown only when the server reports features.knowledge.
    label: "Knowledge",
    items: [
      { id: "estate-map", label: "Estate map", icon: Network },
    ],
  },
  {
    label: "Intelligence",
    items: [
      { id: "intelligence", label: "Flux Intelligence", icon: Sparkles },
    ],
  },
  {
    label: "Administration",
    items: [
      { id: "integrations", label: "Administration", icon: CloudCog },
    ],
  },
];

const pageSections: Record<Page, { label: string; selector: string }[]> = {
  "cost-analysis": [
    { label: "Scope and views", selector: ".ca-controls" },
    { label: "Cost trend", selector: ".ca-trend" },
    { label: "Breakdowns", selector: ".ca-breakdowns" },
  ],
  overview: [
    { label: "Estate summary", selector: ".metrics-grid" },
    { label: "Operational health", selector: ".operations-health-card" },
    { label: "Trends and distribution", selector: ".dashboard-grid" },
    { label: "Data freshness", selector: ".freshness-bar" },
  ],
  inventory: [
    { label: "Inventory filters", selector: ".filters" },
    { label: "Azure resources", selector: ".table-wrap" },
  ],
  changes: [
    { label: "Change summary", selector: ".change-summary-grid" },
    { label: "Recent changes", selector: ".change-list" },
  ],
  // Virtual Desktop navigates by tab; the rail links the always-present parts.
  avd: [
    { label: "Filters", selector: ".avd-filter-card" },
    { label: "Sections", selector: ".avd-tabs" },
    { label: "Summary", selector: ".avd-metrics" },
  ],
  "cost-anomalies": [
    { label: "Anomaly summary", selector: ".cost-anomaly-summary-grid" },
    { label: "Spend trend", selector: ".cost-anomaly-trend-card" },
    { label: "Anomaly findings", selector: ".cost-anomaly-list" },
  ],
  reports: [
    { label: "Report sections", selector: ".admin-tabs" },
    { label: "Summary", selector: ".report-metrics-grid" },
    { label: "Charts", selector: ".report-grid" },
  ],
  opportunities: [
    { label: "Opportunity summary", selector: ".opportunity-summary-grid" },
    { label: "Right-sizing", selector: ".rightsizing-panel" },
    { label: "Findings", selector: ".findings-grid" },
  ],
  analytics: [
    { label: "Catalog", selector: ".explore-toolbar" },
    { label: "Grid", selector: ".explore-grid" },
    { label: "Dashboard", selector: ".explore-dashboard" },
  ],
  rightsizing: [
    { label: "Plan summary", selector: ".rz-summary" },
    { label: "Board", selector: ".rz-board" },
    { label: "Decision log", selector: ".rz-log" },
  ],
  watch: [
    { label: "Pinned charts", selector: ".report-grid" },
  ],
  commitments: [
    { label: "Optimizer status", selector: ".co-status" },
    { label: "Portfolio comparison", selector: ".co-portfolios" },
    { label: "Recommendations", selector: ".co-recommendations" },
    { label: "Hourly evidence", selector: ".co-hourly" },
    { label: "Data-quality gates", selector: ".co-gates" },
  ],
  intelligence: [
    { label: "Access and performance", selector: ".intelligence-status-strip" },
    { label: "Conversation", selector: ".intelligence-workspace-surface" },
  ],
  // Administration navigates by tab, not by scrolling to anchors, so the
  // rail stays empty rather than linking to sections that may be on a tab
  // the user is not currently viewing.
  integrations: [],
  knowledge: [],
  "estate-map": [
    { label: "Map controls", selector: ".estate-map__controls" },
    { label: "Map", selector: ".estate-map__main" },
    { label: "Details", selector: ".estate-map__panel" },
  ],
};

const pageLabels = Object.fromEntries(
  navigation.flatMap((group) => group.items.map((item) => [item.id, item.label])),
) as Record<Page, string>;

function ThemeIcon({ theme }: { theme: ThemePreference }) {
  if (theme === "light") return <Sun size={15} />;
  if (theme === "dark") return <Moon size={15} />;
  return <Monitor size={15} />;
}

export function Shell({
  page,
  onPageChange,
  children,
  session,
  onOpenIntelligence,
  sourceFreshness = [],
}: {
  page: Page;
  onPageChange: (page: Page) => void;
  children: ReactNode;
  session: Session;
  onOpenIntelligence: () => void;
  sourceFreshness?: SourceFreshness[];
}) {
  const [mobileOpen, setMobileOpen] = useState(false);
  const { theme, setTheme, variant, setVariant } = useTheme();
  const busy = useBusy();
  const features = useFeatures();
  // The off-canvas navigation behaves as a dialog while open on small
  // screens: Escape closes it and focus returns to the menu button.
  const sidebarRef = useDialogFocus<HTMLElement>(() => setMobileOpen(false), { active: mobileOpen });
  // The variant picker shows in both modes, like Administration > Appearance;
  // useTheme keeps the two selectors in step.

  useEffect(() => {
    window.scrollTo({ top: 0, behavior: "auto" });
  }, [page]);

  function navigate(nextPage: Page) {
    onPageChange(nextPage);
    setMobileOpen(false);
  }

  // Command palette (Ctrl/Cmd+K). Pages read their hash parameters when they
  // mount, so a command that targets the current page with new parameters
  // (another report tab, a new inventory search) reloads so they apply.
  const [paletteOpen, setPaletteOpen] = useState(false);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  function goWithParams(target: Page, params: Record<string, string>) {
    navigateWithParams(target, params);
    if (target === page) window.location.reload();
  }
  const visibleNavigation = navigation.map((group) => ({
    ...group,
    items: group.items.filter(
      (item) =>
        (item.id !== "integrations" || session.permissions.canManageIntegrations) &&
        (item.id !== "estate-map" || features.knowledge),
    ),
  }));
  const paletteCommands: PaletteCommand[] = [
    ...visibleNavigation.flatMap((group) => group.items.map((item) => ({
      id: `page-${item.id}`,
      label: item.label,
      group: group.label,
      keywords: `go to open ${item.id}`,
      run: () => navigate(item.id),
    }))),
    ...REPORT_TAB_COMMANDS.map(([tab, label]) => ({
      id: `report-${tab}`,
      label: `Reports › ${label}`,
      group: "Reports",
      keywords: "report tab",
      run: () => goWithParams("reports", { tab }),
    })),
    { id: "ask-flux", label: "Ask Flux", group: "Intelligence", keywords: "question ai assistant", run: onOpenIntelligence },
    {
      id: "theme",
      label: theme === "dark" ? "Switch to light theme" : "Switch to dark theme",
      group: "Appearance",
      keywords: "theme dark light mode",
      run: () => setTheme(theme === "dark" ? "light" : "dark"),
    },
  ];
  const inventorySearchCommand = (query: string): PaletteCommand => ({
    id: "inventory-search",
    label: `Search inventory for “${query}”`,
    group: "Inventory",
    run: () => goWithParams("inventory", { search: query }),
  });

  function scrollTo(selector: string) {
    const target = document.querySelector(selector);
    if (!target) return;
    target.scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  }

  function sectionPresent(selector: string): boolean {
    return document.querySelector(selector) !== null;
  }

  return (
    <div className="shell">
      <header className="app-header">
        <div className="app-header-brand">
          <button
            className="icon-button mobile-nav-trigger"
            onClick={() => setMobileOpen(true)}
            aria-label="Open navigation"
            aria-expanded={mobileOpen}
            aria-controls="primary-sidebar"
          >
            <Menu size={19} />
          </button>
          <Logo busy={busy} />
        </div>
        <div className="app-header-context">
          <span>Cloud operations</span>
          <ChevronRight size={13} />
          <strong>{pageLabels[page]}</strong>
          <DataFreshnessPanel
            dataCurrency={session.dataCurrency}
            sources={sourceFreshness}
            canManage={session.permissions.canManageIntegrations}
            onOpenPipeline={() => navigate("integrations")}
          />
          {session.build && (
            <>
              <span
                className="app-version-chip"
                title={`Flux ${session.build.version} · ${session.build.commit} — click to copy`}
                onClick={() => navigator.clipboard?.writeText(session.build!.commit).catch(() => {})}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    navigator.clipboard?.writeText(session.build!.commit).catch(() => {});
                  }
                }}
              >
                {session.build.commit}
              </span>
              {session.build.env && session.build.env !== "prod" && session.build.env !== "production" && (
                <span className="env-chip env-chip--dev" title={`Environment: ${session.build.env}`}>
                  {session.build.env.toUpperCase()}
                </span>
              )}
            </>
          )}
        </div>
        <div className="app-header-actions">
          <AlertBell />
          <button
            className="command-palette-button"
            onClick={() => setPaletteOpen(true)}
            aria-label="Open command palette"
            title="Go to a page or report, or search the inventory (Ctrl+K)"
          >
            <Search size={15} />
            <kbd>Ctrl K</kbd>
          </button>
          <button
            className="ask-flux-button"
            onClick={onOpenIntelligence}
            aria-label="Open Ask Flux"
          >
            <Sparkles size={16} />
            <span>Ask Flux</span>
          </button>
          <label className="theme-selector" title="Color theme">
            <ThemeIcon theme={theme} />
            <select
              value={theme}
              onChange={(event) => setTheme(event.target.value as ThemePreference)}
              aria-label="Color theme"
            >
              <option value="light">Light</option>
              <option value="dark">Dark</option>
            </select>
          </label>
          <label className="theme-selector" title="Theme variant">
            <Palette size={15} />
            <select
              value={variant}
              onChange={(event) => setVariant(event.target.value as ThemeVariant)}
              aria-label="Theme variant"
            >
              {themeVariants.map((option) => (
                <option key={option.id} value={option.id}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <div className="header-user">
            <span className="user-avatar"><UserRound size={14} /></span>
            <div>
              <strong>{session.user?.displayName || "Flux user"}</strong>
              <span>{session.user?.roles.join(" · ") || "No assigned role"}</span>
            </div>
          </div>
          {session.authMode !== "mock" && (
            <a className="logout-button" href={session.authActions.logoutPath} title="Sign out">
              <LogOut size={15} />
            </a>
          )}
        </div>
      </header>

      {mobileOpen && <button className="mobile-scrim" onClick={() => setMobileOpen(false)} aria-label="Close navigation" tabIndex={-1} />}
      <aside
        id="primary-sidebar"
        className={`sidebar ${mobileOpen ? "sidebar--open" : ""}`}
        ref={sidebarRef}
        role={mobileOpen ? "dialog" : undefined}
        aria-modal={mobileOpen ? "true" : undefined}
        aria-label={mobileOpen ? "Navigation" : undefined}
        tabIndex={-1}
      >
        <div className="sidebar-mobile-header">
          <Logo />
          <button className="icon-button" onClick={() => setMobileOpen(false)} aria-label="Close navigation">
            <X size={18} />
          </button>
        </div>
        <nav className="nav" aria-label="Primary navigation">
          {navigation.map((group) => {
            const items = group.items.filter(
              (item) =>
                (item.id !== "integrations" || session.permissions.canManageIntegrations) &&
                (item.id !== "estate-map" || features.knowledge),
            );
            if (!items.length) return null;
            return (
              <section className="nav-group" key={group.label}>
                <span className="nav-group-label">{group.label}</span>
                {items.map((item) => {
                  const Icon = item.icon;
                  return (
                    <button
                      key={item.id}
                      className={`nav-item ${page === item.id ? "nav-item--active" : ""}`}
                      onClick={() => navigate(item.id)}
                    >
                      <Icon size={17} strokeWidth={1.8} />
                      <span>{item.label}</span>
                    </button>
                  );
                })}
              </section>
            );
          })}
        </nav>
        <div className="sidebar-footer">
          <span className="status-dot" />
          <div>
            <strong>Flux services</strong>
            <span>Authenticated and read-only</span>
          </div>
        </div>
      </aside>

      <main className="content">
        <div className="page-content">{children}</div>
        <footer className="app-footer">
          <span>FluxFinOps</span>
          <span className="app-footer-meta">
            <span>Azure FinOps and CloudOps intelligence</span>
            {session.build && (
              <span
                className="app-footer-build"
                title={`v${session.build.version} · ${session.build.commit}${session.build.env && session.build.env !== "prod" && session.build.env !== "production" ? ` · ${session.build.env.toUpperCase()}` : ""} — click to copy`}
                onClick={() => {
                  const v = `${session.build!.version} ${session.build!.commit}${session.build!.env && session.build!.env !== "prod" && session.build!.env !== "production" ? ` ${session.build!.env!.toUpperCase()}` : ""}`;
                  navigator.clipboard?.writeText(v).catch(() => {});
                }}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    const v = `${session.build!.version} ${session.build!.commit}${session.build!.env && session.build!.env !== "prod" && session.build!.env !== "production" ? ` ${session.build!.env!.toUpperCase()}` : ""}`;
                    navigator.clipboard?.writeText(v).catch(() => {});
                  }
                }}
              >
                v{session.build.version} · {session.build.commit}
                {session.build.env && session.build.env !== "prod" && session.build.env !== "production" && ` · ${session.build.env.toUpperCase()}`}
              </span>
            )}
          </span>
        </footer>
      </main>

      <aside className="toc-rail" aria-label="On this page">
        <span className="toc-title">On this page</span>
        <button onClick={() => window.scrollTo({ top: 0, behavior: "smooth" })}>
          {pageLabels[page]}
        </button>
        {pageSections[page].map((section) => {
          const present = sectionPresent(section.selector);
          return (
            <button
              key={section.label}
              onClick={() => scrollTo(section.selector)}
              disabled={!present}
              title={present ? section.label : `${section.label} (not on screen)`}
              aria-disabled={!present}
            >
              {section.label}
            </button>
          );
        })}
        <div className="toc-assistant">
          <Sparkles size={15} />
          <strong>Need another angle?</strong>
          <span>Ask Flux using the context from this page.</span>
          <button onClick={onOpenIntelligence}>Ask a question</button>
        </div>
      </aside>
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        commands={paletteCommands}
        searchCommand={inventorySearchCommand}
      />
    </div>
  );
}
