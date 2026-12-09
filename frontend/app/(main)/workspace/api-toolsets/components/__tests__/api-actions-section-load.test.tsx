import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({ listInstances: vi.fn(), deleteInstance: vi.fn() }));
vi.mock('../../api', () => ({ ApiToolsetsApi: api }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { ApiActionsSection } from '../api-actions-section';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useToastStore } from '@/lib/store/toast-store';
import { refusal } from '../../../__tests__/refusal';

afterEach(() => {
  cleanup();
  useToastStore.getState().clearAll();
  vi.clearAllMocks();
});

describe('API actions section: a list that cannot load', () => {
  it("says what failed over the server's reason and reference", async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_API_TOOLSETS: true } } as never);
    api.listInstances.mockRejectedValue(refusal(403, 'Only an admin can list API actions'));
    render(
      <Theme>
        <ApiActionsSection manage={false} searchQuery="" filter={() => true} />
      </Theme>,
    );

    await waitFor(() =>
      expect(
        useToastStore
          .getState()
          .toasts.filter((toast) => !toast.isExiting)
          .map((toast) => [toast.variant, toast.title, toast.description]),
      ).toEqual([['error', "Couldn't load API actions", 'Only an admin can list API actions. Reference: req-e9e']]),
    );
  });
});
