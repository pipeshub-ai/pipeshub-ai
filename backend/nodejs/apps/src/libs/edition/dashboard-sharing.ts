/**
 * Whether dashboards can be shared here. Something outside the dashboards decides it, such as a licence key. Supplied by the
 * edition boot (`EditionBoot.dashboardSharing`); app.ts installs it at start-up.
 */
export interface DashboardSharing {
  /**
   * Asked for each decision. While it says no, nobody is given a dashboard and nobody opens one that is not their own; who it
   * was shared with is kept. Never throws: one that cannot tell says no.
   */
  available(): Promise<boolean>;
}

/** What this code does when no edition supplies one: everybody has their own dashboards only. */
export const noDashboardSharing: DashboardSharing = {
  available: () => Promise.resolve(false),
};

let sharing: DashboardSharing = noDashboardSharing;

/** app.ts installs the edition's at start-up; no argument puts the default back (tests). */
export const setDashboardSharing = (
  replacement: DashboardSharing = noDashboardSharing,
): void => {
  sharing = replacement;
};

export const getDashboardSharing = (): DashboardSharing => sharing;
