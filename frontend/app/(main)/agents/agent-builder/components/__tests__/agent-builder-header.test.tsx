import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims } from '../../__tests__/agent-builder-harness';

const viewport = vi.hoisted(() => ({ mobile: false, belowDesktop: false }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({
  useIsMobile: () => viewport.mobile,
  useIsBelowDesktop: () => viewport.belowDesktop,
}));
const router = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => router }));
vi.mock('@/config', async (importOriginal) => ({ ...(await importOriginal<typeof import('@/config')>()), PermissionLockIcon: () => <span>Locked</span> }));
vi.mock('@/app/(main)/workspace/users/api', () => ({ UsersApi: { getUsersByIds: vi.fn(async () => []) } }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { AgentBuilderHeader } from '../agent-builder-header';

function renderHeader(overrides: Partial<React.ComponentProps<typeof AgentBuilderHeader>> = {}) {
  return render(
    <Theme>
      <AgentBuilderHeader
        agentName="Support bot"
        onAgentNameChange={() => {}}
        saving={false}
        onSave={() => {}}
        shareWithOrg={false}
        onShareWithOrgChange={() => {}}
        isFlowStructureLocked={false}
        canPersist
        isServiceAccount={false}
        editing
        onEnableServiceAccount={() => {}}
        {...overrides}
      />
    </Theme>
  );
}

beforeEach(() => installBrowserShims());

afterEach(() => {
  cleanup();
  viewport.mobile = false;
  viewport.belowDesktop = false;
});

describe('the builder header back button', () => {
  it('goes to the Agents page when the builder gives it no back handler', () => {
    renderHeader();
    fireEvent.click(screen.getByRole('button', { name: 'Go back' }));
    expect(router.push).toHaveBeenCalledWith('/agents/');
  });
});

describe('AgentBuilderHeader', () => {
  it('on a tablet, keeps the service-agent action in the … menu so nothing covers the name field', async () => {
    viewport.belowDesktop = true;
    renderHeader();

    expect(screen.queryByRole('button', { name: /convert to service agent/i })).toBeNull();
    fireEvent.keyDown(screen.getByRole('button', { name: 'Agent menu' }), { key: 'Enter' });
    expect(await screen.findByRole('menuitem', { name: /convert to service agent/i })).toBeTruthy();
  });

  it('on a desktop, shows the service-agent action as a secondary button next to save', () => {
    renderHeader();

    const convert = screen.getByRole('button', { name: /convert to service agent/i });
    const save = screen.getByRole('button', { name: /save draft/i });
    expect(convert.className).toContain('rt-variant-soft');
    // In the right-hand action group (after the share control, before save), not under the name field.
    const share = screen.getByText('Share with everyone');
    expect(share.compareDocumentPosition(convert) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(save.compareDocumentPosition(convert) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
  });

  it('while the agent loads, offers the edit actions (Save draft, Publish) disabled, and the name field too', () => {
    renderHeader({ editing: true, loading: true, isDirty: true, agentName: '' });

    expect(screen.queryByText(/create agent/i)).toBeNull();
    expect((screen.getByRole('button', { name: /save draft/i }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: /publish$/i }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: /convert to service agent/i }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('textbox') as HTMLInputElement).disabled).toBe(true);
  });
});

describe('the name field on a phone', () => {
  const nameBox = () => screen.getByDisplayValue('Support bot').closest('div[style*="max-width: 100%"]:not(.rt-TextFieldRoot)') as HTMLElement;

  // Sharing its row with the version status left the field a few letters wide.
  it('takes a whole row, so the version status wraps below it', () => {
    viewport.mobile = true;
    viewport.belowDesktop = true;
    renderHeader();
    expect(nameBox().style.flex).toBe('1 0 100%');
  });

  it('keeps its own width on a desktop', () => {
    renderHeader();
    expect(nameBox().style.flex).toBe('');
  });
});
