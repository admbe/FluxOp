import { useThemeVariant } from "../theme";

export function Logo({
  compact = false,
  busy = false,
}: {
  compact?: boolean;
  busy?: boolean;
}) {
  const variant = useThemeVariant();

  // Slit-scan swaps in the bar cluster: the robot collapses at 16px (visor,
  // ears and antenna merge) where four bars survive. Every bar is
  // currentColor, the --primary set on .logo-lockup; the busy animation is
  // the fx-scan rule in styles.css.
  if (variant === "slit-scan") {
    return (
      <div className="logo-lockup" aria-label="Flux">
        <svg
          className={busy ? "logo-mark logo-mark--busy" : "logo-mark"}
          viewBox="0 0 24 24"
          fill="currentColor"
          aria-hidden="true"
        >
          <rect className="fx-bar-1" x="2" y="7" width="3" height="10" />
          <rect className="fx-bar-2" x="7" y="3" width="3" height="18" />
          <rect className="fx-bar-3" x="12" y="9" width="3" height="6" />
          <rect className="fx-bar-4" x="17" y="5" width="3" height="14" />
        </svg>
        {!compact && (
          <span className="logo-name">FLUX</span>
        )}
      </div>
    );
  }

  return (
    <div className="logo-lockup" aria-label="Flux">
      {/* Flux robot. Same geometry as the approved README banner and the
          marketing site's robot mark: solid head, dark visor panel, two lit
          eyes, ears, antenna.

          The visor MUST use the style property, not a fill= attribute —
          var() is not valid in SVG presentation attributes, so
          fill="rgb(var(--background))" silently inherits fill="none" from the
          root and the entire face disappears. currentColor IS valid as an
          attribute, which is why every other part uses fill="currentColor". */}
      <svg
        className={busy ? "logo-mark logo-mark--busy" : "logo-mark"}
        viewBox="0 0 200 200"
        fill="none"
        aria-hidden="true"
      >
        <circle
          className="fx-ring"
          cx="100"
          cy="20"
          fill="none"
          stroke="currentColor"
          strokeWidth="5"
        />
        <circle className="fx-dot" cx="100" cy="20" r="9" fill="currentColor" />
        <path d="M100 28 V48" stroke="currentColor" strokeWidth="9" strokeLinecap="round" />
        <rect x="18" y="84" width="16" height="38" rx="8" fill="currentColor" />
        <rect x="166" y="84" width="16" height="38" rx="8" fill="currentColor" />
        <rect x="38" y="46" width="124" height="108" rx="30" fill="currentColor" />
        <rect
          x="58"
          y="74"
          width="84"
          height="54"
          rx="24"
          style={{ fill: "rgb(var(--background))" }}
        />
        <circle className="fx-eye-l" cx="80" cy="101" r="9" fill="currentColor" />
        <circle className="fx-eye-r" cx="120" cy="101" r="9" fill="currentColor" />
      </svg>
      {!compact && (
        <span className="logo-name">FLUX</span>
      )}
    </div>
  );
}
