import { getStoredSettingsErrorKind } from '@/lib/api/stored-settings-error';
import { apiClient } from '@/lib/api';
import { REVEAL_PARAMS } from '@/lib/hooks/use-secret-reveal-available';
import type { SmtpConfig } from './types';

// ============================================================
// Base URL
// ============================================================

const SMTP_URL = '/api/v1/configurationManager/smtpConfig';
/** Boolean-only status — unlike `SMTP_URL`, not admin-gated (see cm_routes.ts). */
const SMTP_STATUS_URL = '/api/v1/configurationManager/smtpConfig/status';

// ============================================================
// SMTP API
// ============================================================

export const SmtpApi = {
  /**
   * GET /api/v1/configurationManager/smtpConfig
   * Returns the current SMTP configuration, or an empty object if not yet set.
   */
  async getSmtpConfig(): Promise<SmtpConfig | null> {
    try {
      const { data } = await apiClient.get<SmtpConfig>(SMTP_URL);
      if (!data || (!data.host && !data.inherited)) return null;
      return data;
    } catch (error) {
      // "Cannot be read" is not "not configured": the page must say so and must not offer a save over it.
      if (getStoredSettingsErrorKind(error)) throw error;
      return null;
    }
  },

  /** Stored SMTP config with real values instead of placeholders. Only where the deployment allows it. */
  async revealSmtpConfig(): Promise<SmtpConfig | null> {
    const { data } = await apiClient.get<SmtpConfig>(SMTP_URL, { params: REVEAL_PARAMS });
    return data?.host ? data : null;
  },

  /**
   * POST /api/v1/configurationManager/smtpConfig
   * Creates or updates the SMTP configuration. `replaceUnreadable` is the explicit recovery from stored settings that
   * cannot be read: the server accepts it only from an admin session with every secret field supplied fresh.
   */
  async saveSmtpConfig(payload: SmtpConfig, options: { replaceUnreadable?: boolean } = {}): Promise<void> {
    await apiClient.post(SMTP_URL, options.replaceUnreadable ? { ...payload, replaceUnreadable: true } : payload);
  },

  /** DELETE /api/v1/configurationManager/smtpConfig — admin only. */
  async deleteSmtpConfig(): Promise<void> {
    await apiClient.delete(SMTP_URL);
  },

  /** PUT /api/v1/configurationManager/smtpConfig/enabled — turns sending off or on, keeping the settings. */
  async setSmtpEnabled(enabled: boolean): Promise<void> {
    await apiClient.put(`${SMTP_URL}/enabled`, { enabled });
  },

  /**
   * GET /api/v1/configurationManager/smtpConfig/status
   * Convenience: returns true if SMTP is configured. Unlike `getSmtpConfig`,
   * this doesn't require admin — safe for any authenticated user (e.g. a
   * member deciding whether the Invite button should be enabled).
   */
  async isConfigured(onUnknown?: () => void, onLocked?: () => void): Promise<boolean> {
    try {
      const { data } = await apiClient.get<{ configured: boolean; locked?: boolean }>(
        SMTP_STATUS_URL,
        { suppressErrorToast: true }
      );
      if (data?.locked) onLocked?.();
      return !!data?.configured;
    } catch {
      onUnknown?.();
      return false;
    }
  },
};
