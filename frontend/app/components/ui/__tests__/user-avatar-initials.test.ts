import { describe, expect, it } from 'vitest';
import { getInitials } from '../user-avatar';

describe('getInitials', () => {
  it('uses the email local part when no name is set', () => {
    expect(getInitials({ email: 'sofia.rossi@example.com' })).toBe('SR');
  });

  it('treats an email passed as the name like an email, never using ".com"', () => {
    expect(getInitials({ fullName: 'sofia.rossi@example.com' })).toBe('SR');
    expect(getInitials({ fullName: 'ethan@example.com' })).toBe('ET');
  });

  it('splits the email local part on any non-letter', () => {
    expect(getInitials({ email: 'ethan+brown2@example.com' })).toBe('EB');
  });

  it('takes initials from words that start with a letter, in one direction, a whole character each', () => {
    // An emoji is no initial (round 3, L3 P10: "L👩").
    expect(getInitials({ fullName: 'L3 José Ñúñez 李小龙 Ångström 👩🏽‍💻' })).toBe('LÅ');
    // An Arabic name ending in a Latin word keeps to Arabic ("مL").
    expect(getInitials({ fullName: 'مريم عبد الرحمن الهاشمي L3' })).toBe('ما');
    // A letter with a combining accent stays whole.
    expect(getInitials({ fullName: 'e\u0301mile Zola' })).toBe('E\u0301Z');
    expect(getInitials({ fullName: '👩🏽‍💻' })).toBe('?');
  });

  it('keeps real names as they are', () => {
    expect(getInitials({ fullName: 'Acme Corporation' })).toBe('AC');
  });
});
