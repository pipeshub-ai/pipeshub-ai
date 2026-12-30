import { afterEach, describe, expect, it } from 'vitest';
import { getSignupSource, rememberSignupSource } from '../signup-source';

function visit(url: string, referrer: string) {
  window.history.replaceState(null, '', url);
  Object.defineProperty(document, 'referrer', { value: referrer, configurable: true });
}

describe('signup source', () => {
  afterEach(() => sessionStorage.clear());

  it('keeps the ref tag and the referring domain, never the full referrer', () => {
    visit('/login?ref=docs', 'https://docs.example.com/guide?secret=1');
    rememberSignupSource();
    expect(getSignupSource()).toEqual({ ref: 'docs', referrerDomain: 'docs.example.com' });
    expect(sessionStorage.getItem('signupSource')).not.toContain('secret');
  });

  it('falls back to utm_source and ignores a same-site referrer', () => {
    visit('/?utm_source=newsletter', `${window.location.origin}/login`);
    rememberSignupSource();
    expect(getSignupSource()).toEqual({ ref: 'newsletter' });
  });

  it('skips a malformed ref for a valid utm_source', () => {
    visit('/?ref=Not%20A%20Tag&utm_source=newsletter', '');
    rememberSignupSource();
    expect(getSignupSource()).toEqual({ ref: 'newsletter' });
  });

  // AI assistants tag their outbound links with their own domain and often send no referrer.
  it.each([
    ['utm_source=chatgpt.com', 'chatgpt.com'],
    ['utm_source=Claude.ai', 'claude.ai'],
    ['ref=perplexity.ai', 'perplexity.ai'],
  ])('keeps a tag that is a domain as the referring domain: %s', (query, domain) => {
    visit(`/?${query}`, '');
    rememberSignupSource();
    expect(getSignupSource()).toEqual({ referrerDomain: domain });
  });

  it('believes a domain tag over the page that carried it', () => {
    visit('/?utm_source=chatgpt.com', 'https://www.example.com/pricing');
    rememberSignupSource();
    expect(getSignupSource()).toEqual({ referrerDomain: 'chatgpt.com' });
  });

  it('keeps a channel tag together with a domain tag', () => {
    visit('/?ref=docs&utm_source=chatgpt.com', 'https://docs.example.com/');
    rememberSignupSource();
    expect(getSignupSource()).toEqual({ ref: 'docs', referrerDomain: 'chatgpt.com' });
  });

  it('drops a tag that is neither a channel nor a domain', () => {
    visit('/?utm_source=https%3A%2F%2Fchatgpt.com%2Fc%2Fprivate', '');
    rememberSignupSource();
    expect(getSignupSource()).toEqual({});
  });

  it('keeps the first page the tab saw', () => {
    visit('/?ref=claude-code-plugin', '');
    rememberSignupSource();
    visit('/sign-up', '');
    rememberSignupSource();
    expect(getSignupSource()).toEqual({ ref: 'claude-code-plugin' });
  });

  it('returns nothing when nothing was stored', () => {
    expect(getSignupSource()).toEqual({});
  });
});
