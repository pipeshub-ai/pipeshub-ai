/**
 * `withErrorDetail`: an error answer's words with the provider's own reason after them, worded in every language
 * and shown as plain text.
 */
import { afterAll, describe, expect, it } from 'vitest';
import { i18n } from '@/lib/i18n';
import { SUPPORTED_LNG_KEYS } from '@/lib/i18n/supported-languages';
import { withErrorDetail } from '../error-detail';

describe("an error answer with the provider's reason", () => {
  const start = i18n.language;
  afterAll(async () => {
    await i18n.changeLanguage(start);
  });

  it('puts the reason after the words, worded in every language', async () => {
    for (const locale of SUPPORTED_LNG_KEYS) {
      await i18n.changeLanguage(locale);
      const [words, line] = withErrorDetail('Words.', 'Incorrect API key provided').split('\n\n');
      expect(words, locale).toBe('Words.');
      expect(line, locale).toContain('Incorrect API key provided');
      expect(line, locale).not.toContain('chatStream.');
    }
  });

  it("shows Markdown's own characters as the provider wrote them", async () => {
    await i18n.changeLanguage('en-US');
    expect(withErrorDetail('Words.', 'The model `gpt_9` does not exist <b>')).toBe(
      'Words.\n\nThe provider said: The model \\`gpt\\_9\\` does not exist \\<b\\>',
    );
  });

  it('is the words alone without a reason, and the reason alone without words', async () => {
    await i18n.changeLanguage('en-US');
    for (const none of [undefined, null, '', '   ', 42]) expect(withErrorDetail('Words.', none)).toBe('Words.');
    expect(withErrorDetail('', ' Budget has been exceeded! ')).toBe('The provider said: Budget has been exceeded!');
  });
});
