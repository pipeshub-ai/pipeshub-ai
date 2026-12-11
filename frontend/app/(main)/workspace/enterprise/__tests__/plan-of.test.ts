import { describe, expect, it } from 'vitest';
import { ENTERPRISE_OVERVIEW_ITEMS, planOf } from '../enterprise-overview';

describe('planOf: the plan a lock names comes from the plans table', () => {
  it('names Business for what a Business key turns on, Enterprise for the rest', () => {
    expect(planOf('samlSso')).toBe('business');
    expect(planOf('permissionSync')).toBe('business');
    expect(planOf('oidc')).toBe('enterprise');
    // A Business key lifts the limit on personal connectors, so it says Business.
    expect(planOf('personalConnectors')).toBe('business');
    // Locked as Enterprise elsewhere (Labs, chat filters, client credentials), so listed here too.
    for (const key of ['semanticCache', 'quickFilters', 'serviceAccountScopes']) expect(planOf(key)).toBe('enterprise');
    for (const item of ENTERPRISE_OVERVIEW_ITEMS) expect(planOf(item.key)).toBe(item.inPro ? 'business' : 'enterprise');
  });

  it('refuses a name the table does not have, rather than guessing Enterprise', () => {
    expect(() => planOf('saml')).toThrow(/saml/);
  });
});
