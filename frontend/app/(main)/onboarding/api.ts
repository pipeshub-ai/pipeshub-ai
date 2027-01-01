import { mutate } from 'swr';
import { apiClient } from '@/lib/api';
import { ORG_KEYS } from '@/app/(main)/workspace/general/api';
import type {
  OrgProfileFormData,
  SmtpFormData,
  OnboardingStatus,
  OnboardingStatusResponse,
  SmtpConfigResponse,
  OrgDetailsResponse,
  UserBackgroundSurveyResponse,
} from './types';

// ===============================
// Onboarding Status Gate
// ===============================

/**
 * GET /api/v1/org/onboarding-status
 * Returns { status: 'notConfigured' | 'configured' | 'skipped' }
 */
export async function getOnboardingStatus(): Promise<OnboardingStatusResponse> {
  const { data } = await apiClient.get<OnboardingStatusResponse>(
    '/api/v1/org/onboarding-status'
  );
  return data;
}

/**
 * PUT /api/v1/org/onboarding-status
 * Call with { status: 'configured' } on finish or { status: 'skipped' } on dismiss.
 */
export async function updateOnboardingStatus(
  status: Exclude<OnboardingStatus, 'notConfigured'>
): Promise<void> {
  // The onboarding page shows its own error with a retry, so skip the generic toast.
  await apiClient.put('/api/v1/org/onboarding-status', { status }, { suppressErrorToast: true });
}

// ===============================
// Step 0 — Org Profile
// ===============================

/**
 * GET /api/v1/org
 * Fetch existing org details to pre-populate the org-profile form.
 */
export async function getOrgDetails(): Promise<OrgDetailsResponse> {
  const { data } = await apiClient.get<OrgDetailsResponse>('/api/v1/org');
  return data;
}

/**
 * PUT /api/v1/org
 * Update org name / address for an existing org (created at sign-up).
 */
export async function updateOrgProfile(data: OrgProfileFormData): Promise<void> {
  await apiClient.put('/api/v1/org', {
    registeredName: data.organizationName,
    shortName: data.displayName,
    permanentAddress: {
      addressLine1: data.streetAddress,
      city: data.city,
      state: data.state,
      postCode: data.zipCode,
      country: data.country,
    },
  });
  void mutate(ORG_KEYS.details);
}

// ===============================
// Step 4 — SMTP — OPTIONAL
// ===============================

/**
 * GET /api/v1/configurationManager/smtpConfig
 */
export async function getSmtpConfig(): Promise<SmtpConfigResponse> {
  const { data } = await apiClient.get<SmtpConfigResponse>(
    '/api/v1/configurationManager/smtpConfig'
  );
  return data;
}

/**
 * POST /api/v1/configurationManager/smtpConfig
 */
export async function saveSmtpConfig(form: SmtpFormData): Promise<void> {
  await apiClient.post('/api/v1/configurationManager/smtpConfig', {
    host: form.host,
    port: form.port,
    fromEmail: form.fromEmail,
    ...(form.username ? { username: form.username } : {}),
    ...(form.password ? { password: form.password } : {}),
    allowUnencrypted: form.allowUnencrypted === true,
  });
}

// ===============================
// User Background Survey
// ===============================

/**
 * Submit the user background survey role selection.
 */
export async function submitUserBackgroundSurvey(
  role: string
): Promise<UserBackgroundSurveyResponse> {
  try {
    const { data } = await apiClient.post<UserBackgroundSurveyResponse>(
      '/api/v1/onboarding/user-background',
      { role }
    );
    return data;
  } catch {
    // Non-critical — dismiss silently, but report failure accurately
    return { success: false };
  }
}
