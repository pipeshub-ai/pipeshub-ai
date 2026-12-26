import { describe, expect, it } from 'vitest';
import { createInstance } from 'i18next';
import { validatePassword } from '../validators';
import en from '@/lib/i18n/locales/en-US.json';
import de from '@/lib/i18n/locales/de-DE.json';

describe('password validation', () => {
  it.each([
    ['Ab1!abc', 'minLength'],
    ['ABCDEFG1!', 'lowercase'],
    ['abcdefg1!', 'uppercase'],
    ['Abcdefgh!', 'number'],
    ['Abcdefg1', 'symbol'],
    ['Abcdef1 ', 'symbol'],
    // 73 bytes, and 72 characters that are more bytes than that.
    ['Aa1!' + 'x'.repeat(69), 'tooLong'],
    ['Aa1!' + 'x'.repeat(67) + 'ä', 'tooLong'],
  ])('returns a stable code for %s', (password, code) => {
    expect(validatePassword(password)).toBe(code);
  });

  it('accepts eight characters, 72 bytes, and any character but a letter A-Z, a digit or a space as the symbol', () => {
    expect(validatePassword('Abcdef1!')).toBeNull();
    expect(validatePassword('Aa1!' + 'x'.repeat(68))).toBeNull();
    expect(validatePassword('Abcdef1ä')).toBeNull();
  });

  it('renders validation errors in the selected language without changing validation', async () => {
    const i18n = createInstance();
    await i18n.init({ lng: 'de-DE', fallbackLng: 'en-US', resources: {
      'en-US': { translation: en }, 'de-DE': { translation: de },
    } });
    const code = validatePassword('short');
    expect(i18n.t(`validation.password.${code}`)).toBe('Das Passwort muss mindestens 8 Zeichen lang sein.');
    await i18n.changeLanguage('en-US');
    expect(i18n.t(`validation.password.${code}`)).toBe('Password must be at least 8 characters.');
  });
});
