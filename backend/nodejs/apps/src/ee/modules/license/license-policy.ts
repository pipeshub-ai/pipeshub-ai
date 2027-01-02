// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

// Values a license is checked against. Constants, not env: anything the
// operator could set here would be a way around the license.

const DAY_MS = 24 * 60 * 60 * 1000;

/** The grace period of a license that does not name its own `graceDays`; 0 is honored as no grace. */
export const DEFAULT_GRACE_DAYS = 14;
/**
 * The most `graceDays` a file may name; a file with more is refused as malformed.
 * A site that cannot reach the issuer gets its renewal by hand, so a key may
 * carry up to a quarter of grace. A build only accepts what it was built with:
 * ship a release with a higher value before issuing a key that needs it.
 */
export const MAX_GRACE_DAYS = 90;

/** Admins are warned this long before the license ends. */
export const EXPIRY_WARNING_DAYS = 7;
export const EXPIRY_WARNING_MS = EXPIRY_WARNING_DAYS * DAY_MS;

/** Clock skew tolerated between the issuer and the install when checking `issuedAt`. */
export const ISSUED_AT_LEEWAY_MS = DAY_MS;

/** A clock further behind the last license check than this counts as set back: license time then counts on from that check. */
export const CLOCK_ROLLBACK_TOLERANCE_MS = 60 * 60 * 1000;

export const MAX_LICENSE_SEATS = 100_000;
/** The most seats a `development` license may hold. */
export const DEVELOPMENT_SEATS = 10;
/** The `seats` value of a license with no seat cap. */
export const UNLIMITED_SEATS = 'unlimited' as const;
/** A real license file is well under 1 KB. */
export const MAX_LICENSE_BYTES = 16 * 1024;

export const graceEndFor = (endDate: Date, graceDays: number): Date =>
  new Date(endDate.getTime() + graceDays * DAY_MS);

/** The paid feature that copies who can see what from a connector's source. */
export const PERMISSION_SYNC_FEATURE = 'permissionSync';

/** The paid feature that offers SAML single sign-on. */
export const SSO_FEATURE = 'sso';

/** The paid feature that lets a source tell this install about a change as it happens. */
export const LIVE_UPDATES_FEATURE = 'liveUpdates';

/** The paid feature that lets a person share a dashboard with others. */
export const DASHBOARD_SHARING_FEATURE = 'dashboardSharing';

/** Every paid feature this version knows. */
export const PAID_FEATURES: readonly string[] = [
  PERMISSION_SYNC_FEATURE,
  SSO_FEATURE,
  LIVE_UPDATES_FEATURE,
  DASHBOARD_SHARING_FEATURE,
];

/**
 * What each plan turns on. The product decides this, not the key: a feature
 * added to a plan reaches every key of that plan that names no features of its
 * own, with no key to reissue. Normal keys name none.
 */
export const PLAN_FEATURES: Readonly<Record<string, readonly string[]>> = {
  trial: PAID_FEATURES,
  pro: PAID_FEATURES,
  development: PAID_FEATURES,
};

/**
 * What a license turns on: its plan's features, or, for a key that names its own
 * (a special deal), exactly those.
 */
export const grantedFeatures = (payload: {
  type: string;
  features?: readonly string[];
}): string[] => [...(payload.features ?? PLAN_FEATURES[payload.type] ?? [])];

/** Whether the license turns on `feature`. */
export const licenseGrants = (
  payload: { type: string; features?: readonly string[] },
  feature: string,
): boolean => grantedFeatures(payload).includes(feature);

/** An install already using paid features when it first starts on a version that checks the license keeps them this long. */
export const UPGRADE_GRACE_DAYS = 21;
export const UPGRADE_GRACE_MS = UPGRADE_GRACE_DAYS * DAY_MS;

/** Over the seats this long: new users are refused and the paid features stop. Admins are warned until then. */
export const SEAT_WARNING_DAYS = 14;
export const SEAT_WARNING_MS = SEAT_WARNING_DAYS * DAY_MS;
