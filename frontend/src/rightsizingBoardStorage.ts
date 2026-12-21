/**
 * localStorage key for the right-sizing board the plan page opens. Writing it
 * before navigating to #/rightsizing opens that board, which is how other
 * pages deep-link to a plan board.
 *
 * Lives outside RightsizingPlanPage because that page is lazy-loaded: importing
 * a constant from it would pull the whole page into the importer's chunk.
 */
export const ACTIVE_BOARD_STORAGE_KEY = "flux-rightsizing-active-board";
