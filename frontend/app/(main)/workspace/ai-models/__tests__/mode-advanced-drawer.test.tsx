/** The Advanced drawer offers only settings something reads: a contract key marked `consumer: "planned"` is hidden. */
import { en } from '@/lib/__tests__/test-i18n';
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import contract from '@/lib/contracts/ai-mode/profiles.json';
import { AI_MODE_OVERRIDE_SPECS, overrideAppliesTo, parseOverrideSpecs } from '../ai-mode-contract';
import { ModeAdvancedDrawer } from '../components/ai-mode/mode-advanced-drawer';

const M = en.workspace.aiModels.aiMode;

function renderDrawer(specs = AI_MODE_OVERRIDE_SPECS, storedOverrides = {}) {
  render(
    <Theme>
      <ModeAdvancedDrawer
        open
        mode="cpu"
        specs={specs}
        storedOverrides={storedOverrides}
        custom={false}
        onClose={vi.fn()}
        onReview={vi.fn()}
      />
    </Theme>,
  );
}

beforeEach(() => {
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} } as never;
});
afterEach(cleanup);

describe('ModeAdvancedDrawer', () => {
  it('hides every override the contract marks as planned, from the contract field', () => {
    const planned = Object.entries(contract.overrides)
      .filter(([, spec]) => (spec as { consumer?: string }).consumer === 'planned')
      .map(([key]) => key);
    expect(planned.length).toBeGreaterThan(0);
    renderDrawer();

    for (const key of planned) expect(screen.queryByTestId(`ai-mode-override-${key}`), key).toBeNull();
    // Whatever the contract does not mark planned and applies to the mode is still offered.
    for (const spec of AI_MODE_OVERRIDE_SPECS.filter((s) => !s.planned && overrideAppliesTo(s, 'cpu'))) {
      expect(screen.getByTestId(`ai-mode-override-${spec.key}`), spec.key).toBeTruthy();
    }
  });

  it('reads the planned mark from the spec, whatever the key', () => {
    const specs = parseOverrideSpecs({
      overrides: {
        keepMax: { type: 'int', min: 1, max: 30, liveness: 'live', modes: '*', consumer: 'planned' },
        webSearch: { type: 'bool', liveness: 'live', modes: '*' },
      },
    });
    expect(specs.map((spec) => [spec.key, spec.planned])).toEqual([
      ['keepMax', true],
      ['webSearch', false],
    ]);
    renderDrawer(specs);
    expect(screen.queryByTestId('ai-mode-override-keepMax')).toBeNull();
    expect(screen.getByTestId('ai-mode-override-webSearch')).toBeTruthy();
  });

  it('shows a liveness this build does not know as unavailable with its raw id', () => {
    const specs = parseOverrideSpecs({ overrides: { webSearch: { type: 'bool', liveness: 'eventually', modes: '*' } } });
    renderDrawer(specs);
    const row = screen.getByTestId('ai-mode-override-webSearch');
    expect(row.textContent).toContain(M.unavailable);
    expect(screen.getByTestId('ai-mode-raw-id').textContent).toBe('eventually');
  });
});
