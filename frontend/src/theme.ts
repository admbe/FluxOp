import { useEffect, useState } from "react";

export type ThemePreference = "light" | "dark";
export type ThemeVariant = "slit-scan" | "graphite-deep";

/** Slit-scan is the default variant (2026-09-12). Vibe code is retired; a
 *  browser that still stores it gets the default. */
export const DEFAULT_VARIANT: ThemeVariant = "slit-scan";

// useTheme writes its state on every visit, so before this marker every
// browser stored graphite-deep whether or not anyone chose it. Bump the version
// whenever the default changes, so browsers holding only the old default move
// to the new one once. The boot script in index.html reads the same keys.
const THEME_VERSION_KEY = "flux-theme-version";
const THEME_VERSION = "2";

export const themeVariants: { id: ThemeVariant; label: string }[] = [
  { id: "slit-scan", label: "Slit-scan" },
  { id: "graphite-deep", label: "Graphite deep" },
];

type ThemeChangeDetail = {
  preference: ThemePreference;
  resolved: ThemePreference;
  variant: ThemeVariant;
};

function initialTheme(): ThemePreference {
  const saved = window.localStorage.getItem("flux-theme");
  // Light is Flux's default. Treat the retired "system" preference as light
  // so existing users are returned to the white theme on their next visit.
  return saved === "dark" ? "dark" : "light";
}

function initialVariant(): ThemeVariant {
  // Graphite deep is the one alternative, kept only when it was saved since
  // THEME_VERSION; anything else (unset, the old implicit default, the retired Vibe code)
  // is the default. Keep in step with the boot script in index.html.
  const migrated = window.localStorage.getItem(THEME_VERSION_KEY) === THEME_VERSION;
  const saved = window.localStorage.getItem("flux-theme-variant");
  return migrated && saved === "graphite-deep" ? "graphite-deep" : DEFAULT_VARIANT;
}

function applyTheme(preference: ThemePreference, variant: ThemeVariant): void {
  const resolved = preference;
  const root = document.documentElement;
  root.classList.toggle("dark", resolved === "dark");
  root.dataset.themePreference = preference;
  root.dataset.theme = resolved;
  // Graphite deep is the plain .dark block, so it needs no attribute — and
  // leaving it off keeps the DOM honest about which themes are overrides.
  if (variant === "graphite-deep") {
    delete root.dataset.variant;
  } else {
    root.dataset.variant = variant;
  }
  root.style.colorScheme = resolved;
  // Kept in step with the boot script in index.html, or the mobile browser
  // chrome keeps whichever colour the page loaded with.
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta instanceof HTMLMetaElement) {
    meta.content = resolved === "dark"
      ? "#08090c"
      : "#fcfdfc";
  }
  // useChartColors listens for this and re-reads the --chart-* tokens, which
  // matters here: the variants ship different chart series.
  window.dispatchEvent(new CustomEvent<ThemeChangeDetail>("flux-theme-change", {
    detail: { preference, resolved, variant },
  }));
}

export function useTheme() {
  const [theme, setTheme] = useState<ThemePreference>(initialTheme);
  const [variant, setVariant] = useState<ThemeVariant>(initialVariant);

  useEffect(() => {
    window.localStorage.setItem("flux-theme", theme);
    window.localStorage.setItem("flux-theme-variant", variant);
    window.localStorage.setItem(THEME_VERSION_KEY, THEME_VERSION);
    applyTheme(theme, variant);
  }, [theme, variant]);

  // The header selectors and Administration > Appearance each hold their own
  // copy of this state. Follow whichever copy applied last, or the other one
  // keeps showing the old choice and re-applies it on its next change. The
  // follower re-applies the same values once; adopting an unchanged value
  // runs no effects, so that echo stops there.
  useEffect(() => {
    const follow = (event: Event) => {
      const { preference, variant: applied } = (event as CustomEvent<ThemeChangeDetail>).detail;
      setTheme(preference);
      setVariant(applied);
    };
    window.addEventListener("flux-theme-change", follow);
    return () => window.removeEventListener("flux-theme-change", follow);
  }, []);

  return { theme, setTheme, variant, setVariant };
}

/** The applied variant, for markup that differs per variant rather than only
 *  its tokens (the Logo's bar cluster). Starts from the attribute the boot
 *  script set and follows flux-theme-change, so it updates whichever selector
 *  made the change. */
export function useThemeVariant(): ThemeVariant {
  const [variant, setVariant] = useState<ThemeVariant>(
    () => (document.documentElement.dataset.variant as ThemeVariant | undefined) ?? "graphite-deep",
  );
  useEffect(() => {
    const update = (event: Event) =>
      setVariant((event as CustomEvent<ThemeChangeDetail>).detail.variant);
    window.addEventListener("flux-theme-change", update);
    return () => window.removeEventListener("flux-theme-change", update);
  }, []);
  return variant;
}

function resolvedColor(token: string): string {
  const channels = getComputedStyle(document.documentElement)
    .getPropertyValue(token)
    .trim();
  return channels ? `rgb(${channels})` : "currentColor";
}

export type FluxChartColors = ReturnType<typeof chartColors>;

export function chartColors() {
  const series = Array.from(
    { length: 8 },
    (_, index) => resolvedColor(`--chart-${index + 1}`),
  );
  return {
    primary: resolvedColor("--primary"),
    info: resolvedColor("--info"),
    warning: resolvedColor("--warning"),
    danger: resolvedColor("--danger"),
    purple: resolvedColor("--purple"),
    background: resolvedColor("--background"),
    surface: resolvedColor("--surface-raised"),
    border: resolvedColor("--border-bright"),
    // One step off the surface — gridlines carry no data and must stay
    // recessive; --border-bright above is for card edges.
    gridline: resolvedColor("--border"),
    text: resolvedColor("--text"),
    muted: resolvedColor("--text-muted"),
    series,
    // Tail bucket: series past slot 8 fold into one grey rather than a
    // generated ninth hue indistinguishable under CVD.
    other: resolvedColor("--chart-other"),
  };
}

export function useChartColors(): FluxChartColors {
  // Re-resolve the CSS custom properties whenever the theme changes; each
  // update stores a fresh object so memoized consumers see the new palette.
  const [colors, setColors] = useState(chartColors);
  useEffect(() => {
    const update = () => setColors(chartColors());
    window.addEventListener("flux-theme-change", update);
    return () => window.removeEventListener("flux-theme-change", update);
  }, []);
  return colors;
}
