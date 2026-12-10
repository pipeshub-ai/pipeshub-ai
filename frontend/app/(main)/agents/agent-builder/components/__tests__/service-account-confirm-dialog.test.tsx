import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '../../__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { ServiceAccountConfirmDialog } from '../service-account-confirm-dialog';

describe('ServiceAccountConfirmDialog hint', () => {
  beforeEach(() => installBrowserShims());
  afterEach(() => cleanup());

  it('names no count of boxes, so it is right with the org-access box hidden too (round 3, L2 #4)', () => {
    renderInTheme(
      <ServiceAccountConfirmDialog open agentName="Ops" creating={false} error={null} hideOrgAccess onClose={() => {}} onConfirm={() => {}} />,
    );
    expect(screen.getAllByRole('checkbox')).toHaveLength(2);
    expect(screen.getByText('Select every checkbox to create.')).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/three/i);
  });
});
