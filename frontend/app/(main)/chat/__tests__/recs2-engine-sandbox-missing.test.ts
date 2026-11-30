/**
 * recs2 item 5: where coding engines have no sandbox (Helm today), a refusal that names it says setup is not
 * finished and who finishes it (ENGINE-SETUP: the admin's checklist holds the cause and the fix), in every gated
 * language; never "try again" or a generic failure.
 */
import { beforeAll, describe, expect, it } from 'vitest';
import { i18n } from '@/lib/i18n';
import { admissionRefusalText } from '../harness-errors';

const LOCALES = ['en-US', 'en-IN', 'de-DE', 'es-ES', 'hi-IN', 'ko-KR', 'zh-CN', 'zh-SG', 'zh-TW', 'cs-CZ'];

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

describe('recs2: the engine sandbox add-on is not installed', () => {
  it('an admission refused with ENGINE_SANDBOX_MISSING says setup is not finished and the admin finishes it', () => {
    const text = admissionRefusalText('HTTP_AGENT_HARNESS_ENGINE_SANDBOX_MISSING');
    expect(text).toBe("Coding engines aren't set up yet. Your admin can finish setup in AI settings.");
    expect(text).not.toBe(admissionRefusalText('HTTP_AGENT_HARNESS_SOMETHING_ELSE'));
  });

  it('every gated language has the three texts', () => {
    for (const lng of LOCALES) {
      for (const key of [
        'aiAccounts.codingEngine.setup.memberNotReady',
        'aiAccounts.reasons.engine_sandbox_missing',
        'aiAccounts.codingEngine.reasons.engine_sandbox_missing',
      ]) {
        expect(i18n.exists(key, { lng, fallbackLng: false }), `${lng}: ${key}`).toBe(true);
      }
    }
  });
});
