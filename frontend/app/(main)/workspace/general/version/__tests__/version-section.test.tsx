import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { SWRConfig } from 'swr';

import en from '@/lib/i18n/locales/en-US.json';

vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({
    t: (key: string) => {
      let cur: unknown = en;
      for (const part of key.split('.')) {
        if (typeof cur !== 'object' || cur === null || !(part in cur)) return key;
        cur = (cur as Record<string, unknown>)[part];
      }
      return typeof cur === 'string' ? cur : key;
    },
  }),
}));

let isAdmin = true;
vi.mock('@/lib/hooks/use-enterprise-prompt', () => ({ useEnterprisePrompt: () => isAdmin }));

const get = vi.fn();
vi.mock('@/lib/api', () => ({ apiClient: { get: (...a: unknown[]) => get(...a) } }));

const addToast = vi.fn();
vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (sel: (s: { addToast: typeof addToast }) => unknown) => sel({ addToast }),
}));

import { SidebarVersionLine, WorkspaceVersionSection } from '../version-section';

const V = en.workspace.general.version;
const FULL = 'e95035cfd1513cfd25615ad3a6eaa0d9795f6ea3';

function renderFresh(node: React.ReactNode) {
  return render(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <Theme>{node}</Theme>
    </SWRConfig>,
  );
}

beforeEach(() => {
  get.mockResolvedValue({ data: { edition: 'enterprise', version: '1.4.0', commitId: FULL } });
});

afterEach(() => {
  cleanup();
  isAdmin = true;
  get.mockReset();
  addToast.mockReset();
});

describe('WorkspaceVersionSection', () => {
  it('shows an admin the edition, the version and the whole commit, as selectable text', async () => {
    renderFresh(<WorkspaceVersionSection />);
    expect(await screen.findAllByText(V.title)).toHaveLength(2); // the section title and the row's label
    expect(screen.getByText(V.product.enterprise)).toBeTruthy();
    expect(screen.getByText('1.4.0')).toBeTruthy();
    expect(screen.getByText(FULL)).toBeTruthy();
    expect(get).toHaveBeenCalledWith('/api/v1/build-info', { suppressErrorToast: true });
  });

  it('lets a keyboard user reach the whole commit and selects it, for when copying fails', async () => {
    renderFresh(<WorkspaceVersionSection />);
    const commit = await screen.findByText(FULL);
    expect(commit.tabIndex).toBe(0);
    // A label would replace the hash as what a screen reader announces on focus.
    expect(commit.getAttribute('aria-label')).toBeNull();
    fireEvent.focus(commit);
    expect(window.getSelection()?.toString()).toBe(FULL);
  });

  it('says "Not set" for a version the image was built without', async () => {
    get.mockResolvedValue({ data: { edition: 'community', version: null, commitId: FULL } });
    renderFresh(<WorkspaceVersionSection />);
    expect(await screen.findByText(V.notSet)).toBeTruthy();
    expect(screen.getByText(V.product.community)).toBeTruthy();
  });

  it('copies "edition version (full commit)"', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    renderFresh(<WorkspaceVersionSection />);
    fireEvent.click(await screen.findByRole('button', { name: V.copy }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${V.product.enterprise} 1.4.0 (${FULL})`));
    expect(addToast).toHaveBeenCalledWith({ variant: 'success', title: V.copied });
  });

  it('draws nothing and asks nothing for a member', () => {
    isAdmin = false;
    const { container } = renderFresh(<WorkspaceVersionSection />);
    expect(container.textContent).toBe('');
    expect(get).not.toHaveBeenCalled();
  });

  it('draws nothing where the build does not show its version (404)', async () => {
    get.mockRejectedValue({ statusCode: 404 });
    const { container } = renderFresh(<WorkspaceVersionSection />);
    await waitFor(() => expect(get).toHaveBeenCalled());
    expect(container.textContent).toBe('');
  });
});

describe('SidebarVersionLine', () => {
  it('shows the edition, version and short commit in one muted line', async () => {
    renderFresh(<SidebarVersionLine isAdmin />);
    expect(await screen.findByText(`${V.product.enterprise} 1.4.0`)).toBeTruthy();
    expect(screen.getByText('e95035cfd1')).toBeTruthy();
  });

  it('asks nothing for someone the sidebar knows is not an admin', () => {
    const { container } = renderFresh(<SidebarVersionLine isAdmin={false} />);
    expect(container.textContent).toBe('');
    expect(get).not.toHaveBeenCalled();
  });
});
