import { describe, expect, it } from 'vitest';
import testI18n from '@/lib/__tests__/test-i18n';
import { locales } from '@/lib/i18n/locales';
import { procurementErrorMessage } from '../license-text';

/**
 * Every refusal reason the procurement site's install API sends (its spec, and the codes it raises besides),
 * and the three this install adds on its way there.
 */
const REASONS = [
  'domain_used',
  'email_used',
  'install_used',
  'install_licensed',
  'wrong_code',
  'expired',
  'too_many_tries',
  'disposable_email',
  'local_address',
  'invalid_email',
  'return_url_mismatch',
  'other_install',
  'not_self_serve',
  'checkout_closed',
  'unreachable',
  'no_address',
  'no_checkout',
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
