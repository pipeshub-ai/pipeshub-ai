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
const toastApiFailure = vi.fn();
vi.mock('@/lib/api', () => ({
  apiClient: { get: (...a: unknown[]) => get(...a) },
  toastApiFailure: (...a: unknown[]) => toastApiFailure(...a),
}));

const addToast = vi.fn();
vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (sel: (s: { addToast: typeof addToast }) => unknown) => sel({ addToast }),
}));

import { SidebarVersionLine, WorkspaceVersionSection } from '../version-section';

const V = en.workspace.general.version;
const FULL = 'e95035cfd1513cfd25615ad3a6eaa0d9795f6ea3';
const NEXT = '7c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6a7b8c9d';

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
  toastApiFailure.mockReset();
});

describe('WorkspaceVersionSection', () => {
  it('shows an admin the edition, the version and the short commit', async () => {
    renderFresh(<WorkspaceVersionSection />);
    expect(await screen.findAllByText(V.title)).toHaveLength(2); // the section title and the row's label
    expect(screen.getByText(V.product.enterprise)).toBeTruthy();
    expect(screen.getByText('1.4.0')).toBeTruthy();
    expect(screen.getByText(FULL.slice(0, 10))).toBeTruthy();
    expect(screen.queryByText(FULL)).toBeNull();
    expect(get).toHaveBeenCalledWith('/api/v1/build-info', { suppressErrorToast: true });
  });

  it('shows a keyboard user the whole commit, selected, for when copying fails, and the short one again after', async () => {
    renderFresh(<WorkspaceVersionSection />);
    const commit = await screen.findByText(FULL.slice(0, 10));
    expect(commit.tabIndex).toBe(0);
    // A label would replace the hash as what a screen reader announces on focus.
    expect(commit.getAttribute('aria-label')).toBeNull();
    fireEvent.focus(commit);
    await waitFor(() => expect(commit.textContent).toBe(FULL));
    expect(window.getSelection()?.toString()).toBe(FULL);
    fireEvent.blur(commit);
    await waitFor(() => expect(commit.textContent).toBe(FULL.slice(0, 10)));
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

  it('copies the build the server answers for now, not the one this page read earlier', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    renderFresh(<WorkspaceVersionSection />);
    const button = await screen.findByRole('button', { name: V.copy });
    // The server is upgraded under the open page.
    get.mockResolvedValue({ data: { edition: 'enterprise', version: '1.5.0', commitId: NEXT } });
    fireEvent.click(button);
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${V.product.enterprise} 1.5.0 (${NEXT})`));
    expect(await screen.findByText(NEXT.slice(0, 10))).toBeTruthy(); // and the page shows it too
  });

  it('copies nothing when the build cannot be read again', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    renderFresh(<WorkspaceVersionSection />);
    const button = await screen.findByRole('button', { name: V.copy });
    const down = { statusCode: 503 };
    get.mockRejectedValue(down);
    fireEvent.click(button);
    await waitFor(() => expect(toastApiFailure).toHaveBeenCalledWith(down, V.readFailed));
    expect(writeText).not.toHaveBeenCalled();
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
  it('names Business while the community build runs on a Business key', async () => {
    get.mockImplementation((url: string) =>
      Promise.resolve({
        data: url.endsWith('/license')
          ? { status: 'active', license: { type: 'pro' } }
          : { edition: 'community', version: '2.0.0', commitId: FULL },
      }),
    );
    renderFresh(<SidebarVersionLine isAdmin />);
    expect(await screen.findByText(`${V.product.business} 2.0.0`)).toBeTruthy();
  });

  it('shows the edition, version and short commit in one muted line', async () => {
    renderFresh(<SidebarVersionLine isAdmin />);
    expect(await screen.findByText(`${V.product.enterprise} 1.4.0`)).toBeTruthy();
    expect(screen.getByText('e95035cfd1')).toBeTruthy();
  });

  it('reads the build again when the tab comes back after a while, so an upgrade under the open page shows', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(
        <SWRConfig value={{ provider: () => new Map(), focusThrottleInterval: 0 }}>
          <Theme>
            <SidebarVersionLine isAdmin />
          </Theme>
        </SWRConfig>,
      );
      expect(await screen.findByText('e95035cfd1')).toBeTruthy();
      get.mockResolvedValue({ data: { edition: 'enterprise', version: '1.5.0', commitId: NEXT } });
      vi.advanceTimersByTime(31_000); // past the 30 s a read is reused for
      window.dispatchEvent(new Event('focus'));
      expect(await screen.findByText(NEXT.slice(0, 10))).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps showing the build it read when a later read fails', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(
        <SWRConfig value={{ provider: () => new Map(), focusThrottleInterval: 0 }}>
          <Theme>
            <SidebarVersionLine isAdmin />
            <WorkspaceVersionSection />
          </Theme>
        </SWRConfig>,
      );
      expect(await screen.findAllByText('e95035cfd1')).toHaveLength(2);
      get.mockRejectedValue({ statusCode: 503 });
      vi.advanceTimersByTime(31_000);
      window.dispatchEvent(new Event('focus'));
      const builds = () => get.mock.calls.filter(([url]) => String(url).includes('/build-info'));
      await waitFor(() => expect(builds()).toHaveLength(2));
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(screen.getAllByText('e95035cfd1')).toHaveLength(2);
      expect(screen.getByTestId('workspace-version-section')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('asks nothing for someone the sidebar knows is not an admin', () => {
    const { container } = renderFresh(<SidebarVersionLine isAdmin={false} />);
    expect(container.textContent).toBe('');
    expect(get).not.toHaveBeenCalled();
  });
});
