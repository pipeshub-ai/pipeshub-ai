import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({ authenticate: vi.fn() }));
vi.mock('../../api', () => ({ McpServersApi: api }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { McpAuthDialog } from '../mcp-auth-dialog';
import { useToastStore } from '@/lib/store/toast-store';
import { refusal } from '../../../__tests__/refusal';
import type { McpMyServerEntry } from '../../types';

const instance = { _id: 'inst-1', authMode: 'api_token', requiredEnv: [], optionalEnv: [] } as unknown as McpMyServerEntry;

function errorToasts() {
  return useToastStore
    .getState()
    .toasts.filter((toast) => !toast.isExiting)
    .map((toast) => [toast.variant, toast.title, toast.description]);
}

async function submit() {
  render(
    <Theme>
      <McpAuthDialog instance={instance} open onOpenChange={vi.fn()} onAuthenticated={vi.fn()} />
    </Theme>,
  );
  fireEvent.change(document.querySelector('input') as HTMLInputElement, { target: { value: 'tok' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));
}

afterEach(() => {
  cleanup();
  useToastStore.getState().clearAll();
  vi.clearAllMocks();
});

describe('MCP sign-in dialog: a refused token', () => {
  it("keeps the dialog's title over the server's reason and reference", async () => {
    api.authenticate.mockRejectedValue(refusal(400, 'The server refused this token'));
    await submit();
    await waitFor(() =>
      expect(errorToasts()).toEqual([['error', 'Failed to authenticate', 'The server refused this token. Reference: req-e9e']]),
    );
  });

  it('never shows technical text as the reason', async () => {
    api.authenticate.mockRejectedValue(refusal(500, 'Traceback (most recent call last): KeyError'));
    await submit();
    await waitFor(() => expect(errorToasts()).toHaveLength(1));
    expect(errorToasts()[0][2]).not.toContain('Traceback');
    expect(errorToasts()[0][2]).toContain('Reference: req-e9e');
  });
});
