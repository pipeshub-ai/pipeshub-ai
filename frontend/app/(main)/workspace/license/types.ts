/** What GET /api/v1/license answers (backend `LicenseStatusView`, ee/modules/license/license.service.ts). */

export type LicenseStatus = 'none' | 'pending' | 'active' | 'expiring' | 'grace' | 'expired';

export interface LicenseView {
  licenseId: string;
  licensee: string;
  type: 'trial' | 'pro' | 'development' | string;
  seats: number | 'unlimited';
  features: string[];
  url: string | null;
  notForProduction: boolean;
  startDate: string;
  endDate: string;
  graceEndsAt: string;
}

export interface LicenseStatusView {
  status: LicenseStatus;
  license: LicenseView | null;
  upcoming: LicenseView | null;
  /** Null only until the first license check, moments after the first start. */
  permissionSync: { allowed: boolean; until: string | null } | null;
  ignored: number;
  /** Any installed key here, ended or upcoming included, is a development key: billing issues one only once. */
  hadDevelopmentKey: boolean;
  /** Any installed key here, ended included, was bought: billing gives a paid install no development key. */
  hadPurchasedKey: boolean;
  /** Null until the first check; `endsAt` null for an install that needs no grace. */
  upgradeGrace: { endsAt: string | null; affected: boolean | null } | null;
  /** People holding a seat of the key in force, and whether being over them turned the paid features off; null when nothing caps seats. */
  seatLimit: { used: number; refusing: boolean } | null;
  /** People who need a seat here, invited and deactivated ones included; null when they could not be counted. */
  people: number | null;
  /** What support needs to move a subscription here; null until this install first talked to the billing service. */
  installId: string | null;
}

export interface InstallResult {
  installed: boolean;
  alreadyInstalled: boolean;
  status: LicenseStatusView;
}

/** What the trial and email-check start routes answer. */
export interface CodeSent {
  requestId: string;
  expiresAt: string;
}

/** A checkout's status from POST /api/v1/license/checkout/poll; `paid` carries the install result. */
export type CheckoutPoll =
  | { checkout: 'open' | 'processing' | 'expired' | 'failed' | 'refunded'; emailedTo: string | null }
  | ({ checkout: 'paid'; emailedTo: string | null } & InstallResult);

export interface UnpaidSeats {
  seats: number;
  paymentUrl: string;
}

/** The purchased subscription as the billing service has it (backend `SubscriptionView`). */
export interface SubscriptionView {
  /** Stripe's status: `active`, `past_due`, `canceled`, ... */
  status: string;
  plan: 'business_monthly' | 'business_annual' | string;
  seats: number;
  currentPeriodEnd: string | null;
  cancelAtPeriodEnd: boolean;
  /** The lower seat count that starts at `currentPeriodEnd`; null while no decrease is waiting. */
  renewalSeats: number | null;
  /** More seats whose charge is not paid, with Stripe's page for it; null when none waits, absent when the billing service does not say. */
  unpaidSeats?: UnpaidSeats | null;
  licenseExpiresAt: string;
}

/** What a seat change answers: done, or Stripe's page where its charge still has to be confirmed or paid. */
export type SeatChange = (InstallResult & { subscription: SubscriptionView }) | { paymentUrl: string };

/** What GET /api/v1/license/subscription answers. */
export interface SubscriptionAnswer {
  subscription: SubscriptionView | null;
  revoked: boolean;
  /** A newer key was installed while reading it. */
  keyUpdated: boolean;
}

export type Plan = 'business_monthly' | 'business_annual';

/** Prices per seat in the currency's smallest unit, and the launch offer while it runs. */
export interface PlansView {
  plans: { id: Plan; unitAmount: number; currency: string }[];
  launchOffer: { percentOff: number; endsAt: string } | null;
}
