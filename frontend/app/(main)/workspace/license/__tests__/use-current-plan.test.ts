import { describe, it, expect } from 'vitest';
import { isPro, planOf } from '../use-current-plan';
import type { LicenseStatus, LicenseStatusView, LicenseView } from '../types';

const view = (status: LicenseStatus, type?: string): LicenseStatusView => ({
  status,
  license: type ? ({ type } as LicenseView) : null,
  upcoming: null,
  permissionSync: null,
  ignored: 0,
  hadDevelopmentKey: false,
  hadPurchasedKey: false,
  upgradeGrace: null,
  seatLimit: null,
  installId: null,
});

describe('planOf', () => {
  it.each([
    ['active', 'pro', 'pro'],
    ['expiring', 'pro', 'pro'],
    ['grace', 'pro', 'pro'],
    ['active', 'trial', 'proTrial'],
    ['active', 'development', 'proDevelopment'],
  ] as const)('a %s %s key puts the install on %s', (status, type, plan) => {
    expect(planOf(view(status, type))).toBe(plan);
    expect(isPro(planOf(view(status, type)))).toBe(true);
  });

  it.each([
    ['none', undefined],
    ['expired', 'pro'],
    ['pending', 'pro'],
    ['active', 'someFutureType'],
  ] as const)('%s with %s is Community: no Pro key is in force', (status, type) => {
    expect(planOf(view(status, type))).toBe('community');
    expect(isPro('community')).toBe(false);
  });

  it('claims nothing while the plan is unknown', () => {
    expect(isPro(undefined)).toBe(false);
  });
});
