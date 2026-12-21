import { createContext, useContext } from "react";

import type { Session } from "./types";

/** Server feature flags from /api/session, so any component can gate an
 *  entry point (a button, a route) without threading props everywhere. */
export type Features = { knowledge: boolean };

export const DEFAULT_FEATURES: Features = { knowledge: false };

export const FeaturesContext = createContext<Features>(DEFAULT_FEATURES);

export function featuresOf(session: Session | null): Features {
  return { knowledge: Boolean(session?.features?.knowledge) };
}

export function useFeatures(): Features {
  return useContext(FeaturesContext);
}
