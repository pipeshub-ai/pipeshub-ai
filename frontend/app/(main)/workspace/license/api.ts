import { isAxiosError } from 'axios';
import { apiClient } from '@/lib/api';
import type { ProcessedError } from '@/lib/api';
import type { CheckoutClaim, InstallResult, LicenseStatusView, Quote } from './types';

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

  /** POST /api/v1/license/trial/start — the procurement site emails a 6-digit code. */
  async startTrial(email: string): Promise<{ requestId: string; expiresAt: string }> {
    const { data } = await apiClient.post<{ requestId: string; expiresAt: string }>(
      `${LICENSE_URL}/trial/start`,
      { email },
      { suppressErrorToast: true },
    );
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

  /** POST /api/v1/license/quote — the list price for a number of users. */
  async quote(seats: number): Promise<Quote> {
    const { data } = await apiClient.post<Quote>(`${LICENSE_URL}/quote`, { seats }, { suppressErrorToast: true });
    return data;
  },

  /** POST /api/v1/license/checkout — the Stripe checkout address to send the browser to. */
  async checkout(email: string, seats: number): Promise<{ checkoutUrl: string }> {
    const { data } = await apiClient.post<{ checkoutUrl: string }>(
      `${LICENSE_URL}/checkout`,
      { email, seats },
      { suppressErrorToast: true },
    );
    return data;
  },

  /** POST /api/v1/license/checkout/claim — installs the purchased key once Stripe has confirmed payment. */
  async claim(sessionId: string): Promise<CheckoutClaim> {
    const { data } = await apiClient.post<CheckoutClaim>(
      `${LICENSE_URL}/checkout/claim`,
      { sessionId },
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

/** Why the procurement site (or the install, on its way there) refused: `wrong_code`, `domain_used` and so on, or null. */
export function procurementReason(error: unknown): string | null {
  const original = (error as ProcessedError | null)?.originalError;
  if (!isAxiosError(original)) return null;
  const reason = (original.response?.data as { error?: { reasonCode?: unknown } } | undefined)?.error?.reasonCode;
  return typeof reason === 'string' ? reason : null;
}
