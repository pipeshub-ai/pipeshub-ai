import { isAxiosError } from 'axios';
import { apiClient } from '@/lib/api';
import type { ProcessedError } from '@/lib/api';
import type {
  CheckoutPoll,
  CodeSent,
  InstallResult,
  LicenseStatusView,
  Plan,
  SubscriptionAnswer,
  SubscriptionView,
} from './types';

const LICENSE_URL = '/api/v1/license';

/**
 * Where keys are issued. A build may point it elsewhere with NEXT_PUBLIC_PROCUREMENT_URL.
 * The procurement app is built separately; it reads the query parameters `procurementLink` sends.
 */
export const PROCUREMENT_BASE_URL =
  process.env.NEXT_PUBLIC_PROCUREMENT_URL || 'https://procurement.pipeshub.com';

export const PROCUREMENT_PATHS = {
  /** A 14-day trial key. */
  trial: '/trial',
  /** The one 14-day extension of the upgrade grace an install may ask for. */
  extension: '/extension',
} as const;

/**
 * A procurement link carrying what the install should send: `url`, the web address users open
 * (a key is issued for that address), and for an extension `graceEndsAt`, when the grace ends.
 */
export function procurementLink(
  path: (typeof PROCUREMENT_PATHS)[keyof typeof PROCUREMENT_PATHS],
  params: Record<string, string | null | undefined>,
): string {
  const link = new URL(path, PROCUREMENT_BASE_URL);
  for (const [key, value] of Object.entries(params)) {
    if (value) link.searchParams.set(key, value);
  }
  return link.toString();
}

export const LicenseApi = {
  /** GET /api/v1/license — admin only. */
  async getStatus(): Promise<LicenseStatusView> {
    const { data } = await apiClient.get<LicenseStatusView>(LICENSE_URL);
    return data;
  },

  /** POST /api/v1/license — installs a key file, given as its parsed JSON. */
  async install(license: unknown): Promise<InstallResult> {
    const { data } = await apiClient.post<InstallResult>(
      LICENSE_URL,
      { license },
      { suppressErrorToast: true },
    );
    return data;
  },

  /** POST /api/v1/license/trial/start — the billing service emails a 6-digit code. */
  async startTrial(email: string): Promise<CodeSent> {
    const { data } = await apiClient.post<CodeSent>(`${LICENSE_URL}/trial/start`, { email }, { suppressErrorToast: true });
    return data;
  },

  /** POST /api/v1/license/trial/verify — checks the code and installs the trial key. */
  async verifyTrial(requestId: string, code: string): Promise<InstallResult> {
    const { data } = await apiClient.post<InstallResult>(
      `${LICENSE_URL}/trial/verify`,
      { requestId, code },
      { suppressErrorToast: true },
    );
    return data;
  },

  /** POST /api/v1/license/email/start — emails a code to verify the admin's address. */
  async startEmailCheck(email: string): Promise<CodeSent> {
    const { data } = await apiClient.post<CodeSent>(`${LICENSE_URL}/email/start`, { email }, { suppressErrorToast: true });
    return data;
  },

  /** POST /api/v1/license/email/verify — the check holds for an hour, on the server. */
  async verifyEmail(requestId: string, code: string): Promise<void> {
    await apiClient.post(`${LICENSE_URL}/email/verify`, { requestId, code }, { suppressErrorToast: true });
  },

  /** POST /api/v1/license/development — gets or renews the development key and installs it. */
  async developmentKey(): Promise<InstallResult> {
    const { data } = await apiClient.post<InstallResult>(`${LICENSE_URL}/development`, {}, { suppressErrorToast: true });
    return data;
  },

  /** POST /api/v1/license/checkout — the address to send the browser to for payment. */
  async checkout(plan: Plan, seats: number): Promise<{ url: string; launchOffer: boolean }> {
    const { data } = await apiClient.post<{ url: string; launchOffer: boolean }>(
      `${LICENSE_URL}/checkout`,
      { plan, seats },
      { suppressErrorToast: true },
    );
    return data;
  },

  /** POST /api/v1/license/checkout/poll — the checkout's status; installs the key once paid. */
  async pollCheckout(checkoutId: string): Promise<CheckoutPoll> {
    const { data } = await apiClient.post<CheckoutPoll>(
      `${LICENSE_URL}/checkout/poll`,
      { checkoutId },
      { suppressErrorToast: true },
    );
    return data;
  },

  /** POST /api/v1/license/checkout/returned — the admin came back without paying. */
  async reportReturned(checkoutId: string): Promise<void> {
    await apiClient.post(`${LICENSE_URL}/checkout/returned`, { checkoutId }, { suppressErrorToast: true });
  },

  /** GET /api/v1/license/subscription — the purchased subscription; installs a newer key it brings. */
  async subscription(): Promise<SubscriptionAnswer> {
    const { data } = await apiClient.get<SubscriptionAnswer>(`${LICENSE_URL}/subscription`, {
      suppressErrorToast: true,
    });
    return data;
  },

  /** POST /api/v1/license/subscription/seats — changes the seats and installs the new key. */
  async changeSeats(seats: number): Promise<InstallResult & { subscription: SubscriptionView }> {
    const { data } = await apiClient.post<InstallResult & { subscription: SubscriptionView }>(
      `${LICENSE_URL}/subscription/seats`,
      { seats },
      { suppressErrorToast: true },
    );
    return data;
  },

  /** POST /api/v1/license/subscription/portal — a short-lived link to the billing portal. */
  async portal(): Promise<{ url: string }> {
    const { data } = await apiClient.post<{ url: string }>(
      `${LICENSE_URL}/subscription/portal`,
      {},
      { suppressErrorToast: true },
    );
    return data;
  },
};

/** The backend's reason for refusing a key (`LICENSE_BAD_SIGNATURE` and so on), or null. */
export function licenseErrorReason(error: unknown): string | null {
  const original = (error as ProcessedError | null)?.originalError;
  if (!isAxiosError(original)) return null;
  const code = (original.response?.data as { error?: { code?: unknown } } | undefined)?.error?.code;
  return typeof code === 'string' ? code.replace(/^HTTP_/, '') : null;
}

/** Why the billing service (or the install, on its way there) refused: `wrong_code`, `domain_used` and so on, or null. */
export function procurementReason(error: unknown): string | null {
  const original = (error as ProcessedError | null)?.originalError;
  if (!isAxiosError(original)) return null;
  const reason = (original.response?.data as { error?: { reasonCode?: unknown } } | undefined)?.error?.reasonCode;
  return typeof reason === 'string' ? reason : null;
}
