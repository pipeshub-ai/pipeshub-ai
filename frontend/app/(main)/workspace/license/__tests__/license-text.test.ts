import { describe, expect, it } from 'vitest';
import testI18n from '@/lib/__tests__/test-i18n';
import { locales } from '@/lib/i18n/locales';
import { procurementErrorMessage } from '../license-text';

/**
 * Every refusal reason the billing service sends that the page words (its error codes in lower case, a used trial
 * named by its limit), and the ones this install adds on its way there.
 */
const REASONS = [
  'domain_used',
  'email_used',
  'install_used',
  'install_licensed',
  'already_licensed',
  'development_used',
  'wrong_code',
  'code_expired',
  'too_many_tries',
  'not_found',
  'disposable_email',
  'email_not_verified',
  'seats_in_use',
  'payment_failed',
  'subscription_not_active',
  'subscription_cancelled',
  'license_expired',
  'license_revoked',
  'rate_limited',
  'too_many_checkouts',
  'unreachable',
  'no_address',
  'no_checkout',
  'no_subscription',
];

const errorsIn = (resources: unknown): Record<string, unknown> =>
  (resources as { workspace: { license: { procurement: { errors: Record<string, unknown> } } } }).workspace.license
    .procurement.errors;

describe('procurement refusals', () => {
  it.each(REASONS)('%s is worded by the page, not left to the site', (reason) => {
    const words = procurementErrorMessage(testI18n.t, reason, 'SITE WORDS');
    expect(words).not.toBe('SITE WORDS');
    expect(words).not.toContain('workspace.license');
  });

  it.each(Object.keys(locales))('%s words every reason', (language) => {
    const errors = errorsIn(locales[language as keyof typeof locales]);
    for (const reason of REASONS) {
      expect(typeof errors[reason] === 'string' && (errors[reason] as string).trim() !== '', reason).toBe(true);
    }
  });

  it("keeps the site's sentence for a reason it does not know, and a generic one without", () => {
    expect(procurementErrorMessage(testI18n.t, 'something_new', 'SITE WORDS')).toBe('SITE WORDS');
    expect(procurementErrorMessage(testI18n.t, null, '')).toBe('Something went wrong. Try again.');
  });
});
