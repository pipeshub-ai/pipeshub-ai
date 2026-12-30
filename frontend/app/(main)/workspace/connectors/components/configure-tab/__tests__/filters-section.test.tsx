import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import type { ConnectorSchemaResponse, FilterOptionsResponse, FilterSchemaField } from '../../../types';

const getFilterFieldOptions = vi.fn<
  (connectorId: string, filterKey: string, params?: Record<string, unknown>) => Promise<FilterOptionsResponse>
>();

vi.mock('@/app/(main)/workspace/connectors/api', () => ({
  ConnectorsApi: {
    getFilterFieldOptions: (connectorId: string, filterKey: string, params?: Record<string, unknown>) =>
      getFilterFieldOptions(connectorId, filterKey, params),
  },
}));

// Icons render their ligature name as text, which would leak into accessible names.
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

// The real picker is a calendar; the filter row only cares about what it hands back on Apply / Clear.
vi.mock('@/app/components/ui/date-range-picker', () => ({
  DateRangePicker: (props: {
    label: string;
    dateType: string;
    startDate?: string;
    endDate?: string;
    onApply: (start: string, end: string | undefined, type: string) => void;
    onClear: () => void;
  }) => (
    <div>
      <span>{props.label}</span>
      <span data-testid="picker-range">{`${props.startDate ?? ''}|${props.endDate ?? ''}`}</span>
      <button type="button" onClick={() => props.onApply('2026-01-02T10:00', '2026-01-05T18:30', props.dateType)}>
        Apply dates
      </button>
      <button type="button" onClick={props.onClear}>
        Clear dates
      </button>
    </div>
  ),
}));

import '@/lib/__tests__/test-i18n';
import { FiltersSection } from '../filters-section';
import { useConnectorsStore } from '../../../store';

afterEach(() => cleanup());

class NoopResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', NoopResizeObserver);
  Element.prototype.scrollIntoView = () => {};
  getFilterFieldOptions.mockReset();
  useConnectorsStore.getState().reset();
});

function page(options: { id: string; label: string }[], extra: Partial<FilterOptionsResponse> = {}): FilterOptionsResponse {
  return { success: true, options, page: 1, limit: 20, hasMore: false, ...extra };
}

function setup({
  sync = [],
  indexing = [],
  syncValues = {},
  indexingValues = {},
  connectorId = 'conn-1',
  readOnly = false,
}: {
  sync?: FilterSchemaField[];
  indexing?: FilterSchemaField[];
  syncValues?: Record<string, unknown>;
  indexingValues?: Record<string, unknown>;
  connectorId?: string | null;
  readOnly?: boolean;
}) {
  const schema = {
    filters: {
      sync: { schema: { fields: sync } },
      indexing: { schema: { fields: indexing } },
    },
  } as unknown as ConnectorSchemaResponse['schema'];
  const base = useConnectorsStore.getState().formData;
  useConnectorsStore.setState({
    connectorSchema: schema,
    panelConnectorId: connectorId,
    formData: { ...base, filters: { sync: { ...syncValues }, indexing: { ...indexingValues } } },
  });
  return render(
    <Theme>
      <FiltersSection readOnly={readOnly} />
    </Theme>,
  );
}

const syncValue = (name: string) => useConnectorsStore.getState().formData.filters.sync[name];
const indexingValue = (name: string) => useConnectorsStore.getState().formData.filters.indexing[name];

const spaces: FilterSchemaField = {
  name: 'space_keys',
  displayName: 'Spaces',
  filterType: 'list',
  operators: ['in', 'not_in'],
  optionSourceType: 'static',
  options: [
    { id: 'ENG', label: 'Engineering' },
    { id: 'OPS', label: 'Operations' },
  ],
};

const modified: FilterSchemaField = {
  name: 'modified',
  displayName: 'Modified',
  filterType: 'datetime',
  operators: ['is_between', 'is_after', 'is_before', 'last_7_days'],
};

describe('FiltersSection — layout', () => {
  it('shows nothing when the connector has no filters at all', () => {
    const { container } = setup({});
    expect(container.textContent).toBe('');
  });

  it('shows a required sync filter from the start and keeps it off the "Add filter" menu', async () => {
    setup({ sync: [{ ...spaces, required: true }, modified] });

    expect(screen.getByText('Sync filters')).toBeTruthy();
    expect(screen.getByText('Finish operator and value for each filter below to see a summary here.')).toBeTruthy();
    // A required filter has no Clear button: the connector cannot run without it.
    expect(screen.queryByRole('button', { name: /clear/i })).toBeNull();

    fireEvent.keyDown(screen.getByRole('button', { name: /add filter/i }), { key: 'Enter' });
    const items = await screen.findAllByRole('menuitem');
    expect(items.map((i) => i.textContent)).toEqual(['Modified']);
  });

  it('asks the user to add a filter when no sync filter is set yet', () => {
    setup({ sync: [spaces] });
    expect(screen.getByText('No filters yet. Use "Add filter" to choose one of the supported filters.')).toBeTruthy();
  });

  it('seeds a required sync filter again after it was cleared', () => {
    setup({
      sync: [{ ...spaces, required: true, defaultOperator: 'in' }],
      syncValues: { space_keys: null },
    });
    expect(syncValue('space_keys')).toEqual({ operator: 'in', value: [], type: 'list' });
  });

  it('keeps a cleared optional sync filter cleared', () => {
    setup({ sync: [{ ...spaces, defaultOperator: 'in' }], syncValues: { space_keys: null } });
    expect(syncValue('space_keys')).toBeNull();
    expect(screen.queryByText('Spaces')).toBeNull();
  });

  it('disables every control and hides "Add filter" when read-only', () => {
    const { container } = setup({ sync: [spaces], readOnly: true });
    expect(container.querySelector('fieldset')?.disabled).toBe(true);
    expect(screen.queryByRole('button', { name: /add filter/i })).toBeNull();
  });
});

describe('FiltersSection — adding and clearing a sync filter', () => {
  it('adds a filter with its first operator, then clears it as an explicit removal', async () => {
    setup({ sync: [spaces] });

    fireEvent.keyDown(screen.getByRole('button', { name: /add filter/i }), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Spaces' }));

    expect(syncValue('space_keys')).toEqual({ operator: 'in', value: [], type: 'list' });
    expect(screen.getByRole('button', { name: 'Select Spaces' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /clear/i }));

    expect(syncValue('space_keys')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Select Spaces' })).toBeNull();
  });

  it('saves the picked static values with their labels and summarises them', async () => {
    setup({ sync: [{ ...spaces, required: true }], syncValues: { space_keys: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Spaces' }));
    fireEvent.click(await screen.findByText('Engineering'));

    expect(syncValue('space_keys')).toEqual({
      operator: 'in',
      value: [{ id: 'ENG', label: 'Engineering' }],
      type: 'list',
    });
    expect(screen.getByText('Spaces · In')).toBeTruthy();
    expect(screen.getAllByText('Engineering').length).toBeGreaterThan(0);
  });

  it('keeps an operator saved by the API even when the schema does not list it', () => {
    setup({
      sync: [{ name: 'title', displayName: 'Title', filterType: 'string', operators: ['is', 'is_not'] }],
      syncValues: { title: { operator: 'equals', value: 'Roadmap' } },
    });
    expect(screen.getByText('Title: Equals · Roadmap')).toBeTruthy();
    expect(screen.getByRole('combobox').textContent).toBe('Equals');
  });
});

describe('FiltersSection — a sync filter with a fallback when it is not set', () => {
  // Shaped like Slack's "Sync Messages From": when it is not set the connector still
  // syncs only the last 30 days, which the schema states as `fallbackOperator`.
  const syncWindow: FilterSchemaField = {
    name: 'sync_window',
    displayName: 'Sync Messages From',
    description: 'If this filter is not set, only the last 30 days are synced.',
    filterType: 'datetime',
    operators: ['is_after', 'is_before', 'is_between', 'last_30_days'],
    defaultOperator: 'last_30_days',
    fallbackOperator: 'last_30_days',
  };
  const fallbackLine = 'Sync Messages From: Last 30 days (default)';

  it('keeps the window and its help text on screen after the filter is cleared', () => {
    setup({ sync: [syncWindow] });
    // Seeded from the schema default, so the filter's own card shows the window.
    expect(screen.getByText('Sync Messages From: Last 30 days')).toBeTruthy();
    expect(screen.queryByText(fallbackLine)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /clear/i }));

    expect(syncValue('sync_window')).toBeNull();
    expect(screen.getByText(fallbackLine)).toBeTruthy();
    expect(screen.getByText('If this filter is not set, only the last 30 days are synced.')).toBeTruthy();
    // "No filters yet" would read as "no limit", the misreading the fallback line fixes.
    expect(screen.queryByText(/No filters yet/)).toBeNull();
  });

  it('shows the window when the filter was already cleared before the panel opened', () => {
    setup({ sync: [syncWindow], syncValues: { sync_window: null } });
    expect(screen.getByText(fallbackLine)).toBeTruthy();
    expect(screen.queryByText(/No filters yet/)).toBeNull();
  });

  it('drops the fallback line once the admin sets the filter again', async () => {
    setup({ sync: [syncWindow], syncValues: { sync_window: null } });

    fireEvent.keyDown(screen.getByRole('button', { name: /add filter/i }), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Sync Messages From' }));

    expect(screen.queryByText(fallbackLine)).toBeNull();
  });

  it('says nothing extra for a cleared filter that has no fallback', () => {
    setup({ sync: [{ ...spaces, defaultOperator: 'in' }], syncValues: { space_keys: null } });
    expect(screen.queryByText(/\(default\)/)).toBeNull();
    expect(screen.getByText(/No filters yet/)).toBeTruthy();
  });
});

describe('FiltersSection — dynamic options', () => {
  const repos: FilterSchemaField = {
    name: 'repo_ids',
    displayName: 'Repositories',
    filterType: 'list',
    operators: ['in'],
    optionSourceType: 'dynamic',
    required: true,
  };

  it('loads the first page of options when the list opens and saves a pick', async () => {
    getFilterFieldOptions.mockResolvedValue(page([{ id: 'r1', label: 'acme/api' }]));
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));
    fireEvent.click(await screen.findByText('acme/api'));

    expect(getFilterFieldOptions).toHaveBeenCalledWith('conn-1', 'repo_ids', { limit: 20, page: 1 });
    expect(syncValue('repo_ids')).toEqual({
      operator: 'in',
      value: [{ id: 'r1', label: 'acme/api' }],
      type: 'list',
    });
  });

  it('follows the cursor past pages that come back empty, instead of saying "No results found"', async () => {
    getFilterFieldOptions
      .mockResolvedValueOnce(page([], { hasMore: true, cursor: 'c1' }))
      .mockResolvedValueOnce(page([], { hasMore: true, cursor: 'c2' }))
      .mockResolvedValueOnce(page([{ id: 'r9', label: 'acme/far-away' }], { hasMore: false }));
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));

    expect(await screen.findByText('acme/far-away')).toBeTruthy();
    expect(getFilterFieldOptions.mock.calls.map((c) => c[2])).toEqual([
      { limit: 20, page: 1 },
      { limit: 20, cursor: 'c1' },
      { limit: 20, cursor: 'c2' },
    ]);
  });

  it('stops following a cursor that does not move', async () => {
    getFilterFieldOptions.mockResolvedValue(page([], { hasMore: true, cursor: 'stuck', message: 'Nothing here.' }));
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));

    expect(await screen.findByText('Nothing here.')).toBeTruthy();
    expect(getFilterFieldOptions).toHaveBeenCalledTimes(2);
  });

  it('offers "Load more" when every page it followed was empty but more remain, and loads them on click', async () => {
    let calls = 0;
    getFilterFieldOptions.mockImplementation(async () => {
      calls += 1;
      return calls <= 60
        ? page([], { hasMore: true, cursor: `c${calls}` })
        : page([{ id: 'far', label: 'acme/far-away' }], { hasMore: false });
    });
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));

    const more = await screen.findByRole('button', { name: 'Load more' });
    expect(more.classList.contains('touch-hit')).toBe(true);
    expect(screen.getByText('No matches so far. There is more to look through.')).toBeTruthy();
    expect(getFilterFieldOptions).toHaveBeenCalledTimes(51);
    fireEvent.click(more);
    expect(await screen.findByText('acme/far-away')).toBeTruthy();
    expect(getFilterFieldOptions.mock.calls[51][2]).toEqual({ limit: 20, cursor: 'c51' });
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });

  it('offers "Load more" in the single-choice picker too', async () => {
    const project: FilterSchemaField = {
      name: 'project_id', displayName: 'Project', filterType: 'select', optionSourceType: 'dynamic', required: true,
    };
    let calls = 0;
    getFilterFieldOptions.mockImplementation(async () => {
      calls += 1;
      return calls <= 51
        ? page([], { hasMore: true, cursor: `p${calls}` })
        : page([{ id: 'p9', label: 'Apollo' }], { hasMore: false });
    });
    setup({ sync: [project], syncValues: { project_id: { operator: 'is', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select project' }));
    const more = await screen.findByRole('button', { name: 'Load more' });
    expect(more.classList.contains('touch-hit')).toBe(true);
    fireEvent.click(more);

    expect(await screen.findByRole('option', { name: 'Apollo' })).toBeTruthy();
  });

  it('keeps "Load more" after a short page that still has more, until the last page', async () => {
    let calls = 0;
    getFilterFieldOptions.mockImplementation(async () => {
      calls += 1;
      if (calls <= 60) return page([], { hasMore: true, cursor: `c${calls}` });
      if (calls === 61) return page([{ id: 'near', label: 'acme/near' }], { hasMore: true, cursor: 'm2' });
      return page([{ id: 'far', label: 'acme/far-away' }], { hasMore: false });
    });
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByText('acme/near')).toBeTruthy();

    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByText('acme/far-away')).toBeTruthy();
    expect(getFilterFieldOptions.mock.calls.at(-1)?.[2]).toEqual({ limit: 20, cursor: 'm2' });
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });

  it('keeps "Load more" in the single-choice picker after a short page that still has more', async () => {
    const project: FilterSchemaField = {
      name: 'project_id', displayName: 'Project', filterType: 'select', optionSourceType: 'dynamic', required: true,
    };
    let calls = 0;
    getFilterFieldOptions.mockImplementation(async () => {
      calls += 1;
      if (calls <= 51) return page([], { hasMore: true, cursor: `p${calls}` });
      if (calls === 52) return page([{ id: 'p1', label: 'Apollo' }], { hasMore: true, cursor: 'm2' });
      return page([{ id: 'p2', label: 'Gemini' }], { hasMore: false });
    });
    setup({ sync: [project], syncValues: { project_id: { operator: 'is', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select project' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('option', { name: 'Apollo' })).toBeTruthy();

    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('option', { name: 'Gemini' })).toBeTruthy();
    expect(getFilterFieldOptions.mock.calls.at(-1)?.[2]).toEqual({ limit: 20, cursor: 'm2' });
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });

  it("shows the server's message when there are no options", async () => {
    getFilterFieldOptions.mockResolvedValue(page([], { message: 'This account has no repositories yet.' }));
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));

    expect(await screen.findByText('This account has no repositories yet.')).toBeTruthy();
  });

  it('says the options could not be loaded, instead of "No results found", when the request fails', async () => {
    getFilterFieldOptions.mockRejectedValue(new Error('Network Error'));
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));

    expect(
      await screen.findByText("We couldn't load the options for this filter. Close this list and open it again to retry."),
    ).toBeTruthy();
    expect(screen.queryByText('No results found')).toBeNull();
  });

  it('only offers repositories under the organisations picked in the sync filters', async () => {
    getFilterFieldOptions.mockResolvedValue(page([]));
    setup({
      sync: [
        { name: 'org_ids', displayName: 'Organisations', filterType: 'list', operators: ['in', 'not_in'], optionSourceType: 'dynamic' },
        repos,
      ],
      syncValues: {
        org_ids: { operator: 'not_in', value: ['legacy-org'] },
        repo_ids: { operator: 'in', value: [] },
      },
    });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));

    await waitFor(() =>
      expect(getFilterFieldOptions).toHaveBeenCalledWith('conn-1', 'repo_ids', {
        limit: 20,
        page: 1,
        excludeContextGroupPath: ['legacy-org'],
      }),
    );
  });

  it('searches on the server and ignores a slower, older answer', async () => {
    let resolveFirst: (v: FilterOptionsResponse) => void = () => {};
    getFilterFieldOptions
      .mockImplementationOnce(() => new Promise((r) => { resolveFirst = r; }))
      .mockResolvedValueOnce(page([{ id: 'r2', label: 'acme/web' }]));
    setup({ sync: [repos], syncValues: { repo_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Repositories' }));
    vi.useFakeTimers();
    try {
      fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'web' } });
      await act(async () => {
        vi.advanceTimersByTime(300);
      });
    } finally {
      vi.useRealTimers();
    }
    await act(async () => {
      resolveFirst(page([{ id: 'r1', label: 'acme/api' }]));
    });

    expect(getFilterFieldOptions).toHaveBeenLastCalledWith('conn-1', 'repo_ids', { limit: 20, search: 'web', page: 1 });
    expect(await screen.findByText('acme/web')).toBeTruthy();
    expect(screen.queryByText('acme/api')).toBeNull();
  });
});

describe('FiltersSection — branch picker', () => {
  const selectField = (name: string, displayName: string, required = false): FilterSchemaField => ({
    name,
    displayName,
    filterType: 'select',
    operators: ['in'],
    optionSourceType: 'dynamic',
    required,
  });
  const branch = selectField('branch', 'Branch');

  it.each([
    ['GitHub', 'repo_ids', 'acme/api'],
    ['GitLab', 'project_ids', 'acme/platform/api'],
  ])('asks %s for the branches of the selected repository', async (_name, parent, repoId) => {
    getFilterFieldOptions.mockResolvedValue(page([{ id: 'main', label: 'main (default)' }]));
    setup({
      sync: [selectField(parent, 'Repository', true), branch],
      syncValues: {
        [parent]: { operator: 'in', value: [{ id: repoId, label: repoId }] },
      },
    });
    fireEvent.keyDown(screen.getByRole('button', { name: /add filter/i }), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Branch' }));

    fireEvent.click(screen.getByRole('button', { name: 'Select branch' }));

    await waitFor(() =>
      expect(getFilterFieldOptions).toHaveBeenCalledWith('conn-1', 'branch', {
        limit: 20,
        page: 1,
        contextGroupPath: [repoId],
      }),
    );
  });

  it.each([
    [2, true],
    [20, true],
    [21, false], // too many for a request's address: the saved sites are used
  ])('asks for the folders of the %i sites chosen in the form', async (count, sent) => {
    getFilterFieldOptions.mockResolvedValue(page([{ id: 'd1:f1', label: 'Contracts (Documents · Finance)' }]));
    const sites = Array.from({ length: count }, (_, n) => `contoso.sharepoint.com,${n},${n}`);
    setup({
      sync: [
        { name: 'site_ids', displayName: 'Sites', filterType: 'multiselect', category: 'sync', operators: ['in', 'not_in'], optionSourceType: 'dynamic', required: true },
        { name: 'folder_ids', displayName: 'Folders', filterType: 'multiselect', category: 'sync', operators: ['in', 'not_in'], optionSourceType: 'dynamic', required: true },
      ],
      syncValues: {
        site_ids: { operator: 'in', value: sites.map((id) => ({ id, label: id })) },
        folder_ids: { operator: 'in', value: [] },
      },
    });

    fireEvent.click(screen.getByRole('button', { name: /select folders/i }));

    await waitFor(() =>
      expect(getFilterFieldOptions).toHaveBeenCalledWith('conn-1', 'folder_ids', {
        limit: 20,
        page: 1,
        ...(sent ? { contextGroupPath: sites } : {}),
      }),
    );
  });

  it('clears the branch when another repository is picked', async () => {
    getFilterFieldOptions.mockImplementation(async (_id, key) =>
      key === 'repo_ids'
        ? page([
            { id: 'acme/api', label: 'acme/api' },
            { id: 'acme/web', label: 'acme/web' },
          ])
        : page([]),
    );
    setup({
      sync: [selectField('repo_ids', 'Repository', true), branch],
      syncValues: {
        repo_ids: { operator: 'in', value: [{ id: 'acme/api', label: 'acme/api' }] },
        branch: { operator: 'in', value: [{ id: 'release/1.x', label: 'release/1.x' }] },
      },
    });
    expect(screen.getByRole('button', { name: 'release/1.x' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'acme/api' }));
    fireEvent.click(await screen.findByRole('option', { name: 'acme/web' }));

    expect(syncValue('repo_ids')).toMatchObject({ value: [{ id: 'acme/web', label: 'acme/web' }] });
    expect(syncValue('branch')).toBeNull();
    expect(screen.queryByRole('button', { name: 'release/1.x' })).toBeNull();
  });

  it('keeps the branch when the same repository is picked again', async () => {
    getFilterFieldOptions.mockImplementation(async (_id, key) =>
      key === 'repo_ids' ? page([{ id: 'acme/api', label: 'acme/api' }]) : page([]),
    );
    setup({
      sync: [selectField('repo_ids', 'Repository', true), branch],
      syncValues: {
        repo_ids: { operator: 'in', value: [{ id: 'acme/api', label: 'acme/api' }] },
        branch: { operator: 'in', value: [{ id: 'release/1.x', label: 'release/1.x' }] },
      },
    });

    fireEvent.click(screen.getByRole('button', { name: 'acme/api' }));
    fireEvent.click(await screen.findByRole('option', { name: 'acme/api' }));

    expect(syncValue('branch')).toMatchObject({ value: [{ id: 'release/1.x', label: 'release/1.x' }] });
  });
});

describe('FiltersSection — single choice, free text, booleans, numbers', () => {
  const project: FilterSchemaField = {
    name: 'project',
    displayName: 'Project',
    filterType: 'select',
    optionSourceType: 'static',
    required: true,
    options: [
      { id: 'p1', label: 'Apollo' },
      { id: 'p2', label: 'Gemini' },
    ],
  };

  it('picks one project from a searchable list and shows it on the button', async () => {
    setup({ sync: [project], syncValues: { project: { operator: 'is', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select project' }));
    fireEvent.change(await screen.findByPlaceholderText('Search…'), { target: { value: 'gem' } });
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['Gemini']);
    fireEvent.click(screen.getByRole('option', { name: 'Gemini' }));

    expect(syncValue('project')).toEqual({ operator: 'is', value: [{ id: 'p2', label: 'Gemini' }], type: 'select' });
    expect(screen.getByRole('button', { name: 'Gemini' })).toBeTruthy();
    expect(screen.getByText('Project: Gemini')).toBeTruthy();
  });

  it('shows "No results found" when the search matches nothing', async () => {
    setup({ sync: [project], syncValues: { project: { operator: 'is', value: [] } } });
    fireEvent.click(screen.getByRole('button', { name: 'Select project' }));
    fireEvent.change(await screen.findByPlaceholderText('Search…'), { target: { value: 'zzz' } });
    expect(screen.getByText('No results found')).toBeTruthy();
  });

  it('lets the user type free-form values when the filter has no option list', () => {
    setup({
      sync: [{ name: 'folder_ids', displayName: 'Folder IDs', filterType: 'list', operators: ['in'], optionSourceType: 'manual', required: true }],
      syncValues: { folder_ids: { operator: 'in', value: ['f-1'] } },
    });

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'f-2' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(syncValue('folder_ids')).toEqual({ operator: 'in', value: ['f-1', 'f-2'], type: 'list' });
  });

  const folderPaths: FilterSchemaField = {
    name: 'folder_paths',
    displayName: 'Folders',
    filterType: 'list',
    operators: ['in', 'not_in'],
    optionSourceType: 'manual',
    required: true,
  };

  it('keeps spaces and commas inside a typed folder path', () => {
    setup({ sync: [folderPaths], syncValues: { folder_paths: { operator: 'in', value: [] } } });

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: 'Finance' } });
    fireEvent.keyDown(input, { key: ' ' });
    fireEvent.change(input, { target: { value: 'Finance Reports/Smith' } });
    fireEvent.keyDown(input, { key: ',' });
    fireEvent.change(input, { target: { value: 'Finance Reports/Smith, John' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(syncValue('folder_paths')).toEqual({ operator: 'in', value: ['Finance Reports/Smith, John'], type: 'list' });
  });

  it('does not save a folder on the Enter that confirms an IME candidate', () => {
    setup({ sync: [folderPaths], syncValues: { folder_paths: { operator: 'in', value: [] } } });

    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value: '財務' } });
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true });
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 229 });
    expect((syncValue('folder_paths') as { value: string[] }).value).toEqual([]);

    fireEvent.change(input, { target: { value: '財務 報告' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(syncValue('folder_paths')).toEqual({ operator: 'in', value: ['財務 報告'], type: 'list' });
  });

  it('splits pasted folder paths on new lines only, keeping paths that differ by case', () => {
    setup({ sync: [folderPaths], syncValues: { folder_paths: { operator: 'in', value: ['Reports'] } } });

    fireEvent.paste(screen.getByRole('textbox'), {
      clipboardData: { getData: () => 'Finance Reports/2026\r\nreports\nHR Docs' },
    });

    expect(syncValue('folder_paths')).toEqual({
      operator: 'in',
      value: ['Reports', 'Finance Reports/2026', 'reports', 'HR Docs'],
      type: 'list',
    });
  });

  it('still splits other free-form values on spaces', () => {
    setup({
      sync: [{ name: 'folder_ids', displayName: 'Folder IDs', filterType: 'list', operators: ['in'], optionSourceType: 'manual', required: true }],
      syncValues: { folder_ids: { operator: 'in', value: [] } },
    });

    fireEvent.paste(screen.getByRole('textbox'), { clipboardData: { getData: () => 'f-1 f-2' } });

    expect(syncValue('folder_ids')).toEqual({ operator: 'in', value: ['f-1', 'f-2'], type: 'list' });
  });

  it('shows a sync boolean with a real default as set, and saves the untick', () => {
    setup({
      sync: [{ name: 'include_archived', displayName: 'Include archived', filterType: 'boolean', defaultValue: true }],
    });

    const box = screen.getByRole('checkbox');
    expect(box.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('Include archived: Is · Yes')).toBeTruthy();

    fireEvent.click(box);
    expect(syncValue('include_archived')).toEqual({ operator: 'is', value: false, type: 'boolean' });
  });

  it('does not pretend a sync boolean without a default was chosen', () => {
    setup({ sync: [{ name: 'include_archived', displayName: 'Include archived', filterType: 'boolean' }] });
    expect(syncValue('include_archived')).toBeUndefined();
    expect(screen.queryByRole('checkbox')).toBeNull();
  });

  it('saves a typed number, and an emptied box as no value', () => {
    setup({
      sync: [{ name: 'max_size', displayName: 'Max size', filterType: 'number', operators: ['less_than'], required: true }],
      syncValues: { max_size: { operator: 'less_than', value: '' } },
    });

    const input = screen.getByRole('spinbutton');
    fireEvent.change(input, { target: { value: '25' } });
    expect(syncValue('max_size')).toEqual({ operator: 'less_than', value: 25, type: 'number' });

    fireEvent.change(input, { target: { value: '' } });
    expect(syncValue('max_size')).toEqual({ operator: 'less_than', value: null, type: 'number' });
  });

  it('saves typed text and summarises it', () => {
    setup({
      sync: [{ name: 'title', displayName: 'Title', filterType: 'string', operators: ['contains'], required: true }],
      syncValues: { title: { operator: 'contains', value: '' } },
    });

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Q3 plan' } });

    expect(syncValue('title')).toEqual({ operator: 'contains', value: 'Q3 plan', type: 'string' });
    expect(screen.getByText('Title: Contains · Q3 plan')).toBeTruthy();
  });

  it('lets the user type an operator when the schema offers none', () => {
    setup({
      sync: [{ name: 'label', displayName: 'Label', filterType: 'string', required: true, noImplicitOperatorDefault: true }],
      syncValues: { label: { operator: '', value: 'x' } },
    });

    const operatorBox = screen.getByPlaceholderText('Operator');
    fireEvent.change(operatorBox, { target: { value: 'starts_with' } });
    expect(syncValue('label')).toEqual({ operator: 'starts_with', value: 'x', type: 'string' });
  });
});

describe('FiltersSection — single choice from a live list', () => {
  const space: FilterSchemaField = {
    name: 'space',
    displayName: 'Space',
    filterType: 'select',
    optionSourceType: 'dynamic',
    required: true,
  };

  it('loads the next page when the user scrolls to the end of the list', async () => {
    getFilterFieldOptions
      .mockResolvedValueOnce(page([{ id: 's1', label: 'Design' }], { hasMore: true, cursor: 'next-1' }))
      .mockResolvedValueOnce(page([{ id: 's2', label: 'Finance' }]));
    setup({ sync: [space], syncValues: { space: { operator: 'is', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select space' }));
    const list = await screen.findByRole('listbox');
    await screen.findByText('Design');
    Object.defineProperty(list, 'scrollHeight', { configurable: true, value: 500 });
    Object.defineProperty(list, 'clientHeight', { configurable: true, value: 240 });
    list.scrollTop = 250;
    fireEvent.scroll(list);

    expect(await screen.findByText('Finance')).toBeTruthy();
    expect(getFilterFieldOptions).toHaveBeenLastCalledWith('conn-1', 'space', { limit: 20, cursor: 'next-1' });
    fireEvent.click(screen.getByRole('option', { name: 'Finance' }));
    expect(syncValue('space')).toEqual({ operator: 'is', value: [{ id: 's2', label: 'Finance' }], type: 'select' });
  });

  it('keeps "Load more" when only its own row makes the list overflow', async () => {
    getFilterFieldOptions
      .mockResolvedValueOnce(page([{ id: 's1', label: 'Design' }], { hasMore: true, cursor: 'next-1' }))
      .mockResolvedValueOnce(page([{ id: 's2', label: 'Finance' }]));
    // The rows fit; the rows and the footer do not: a list measured this way overflows only by its footer.
    const tall = vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(260);
    const box = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(240);
    try {
      setup({ sync: [space], syncValues: { space: { operator: 'is', value: [] } } });

      fireEvent.click(screen.getByRole('button', { name: 'Select space' }));
      await screen.findByText('Design');

      fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
      expect(await screen.findByText('Finance')).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    } finally {
      tall.mockRestore();
      box.mockRestore();
    }
  });

  it('says the options could not be loaded when the request fails', async () => {
    getFilterFieldOptions.mockRejectedValue(new Error('timeout of 300000ms exceeded'));
    setup({ sync: [space], syncValues: { space: { operator: 'is', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select space' }));

    expect(
      await screen.findByText("We couldn't load the options for this filter. Close this list and open it again to retry."),
    ).toBeTruthy();
  });
});

describe('FiltersSection — labels of saved values', () => {
  const owners: FilterSchemaField = {
    name: 'owner_ids',
    displayName: 'Owners',
    filterType: 'list',
    operators: ['in', 'not_in'],
    optionSourceType: 'dynamic',
  };
  const lookupsOf = (key: string) =>
    getFilterFieldOptions.mock.calls.filter(([, k, params]) => k === key && params && 'ids' in params);

  it('looks saved values up once and shows their labels, marking one that names nothing any more', async () => {
    getFilterFieldOptions.mockResolvedValue(
      page([{ id: '7', label: 'Ann Lee (ann@acme.test)' }, { id: '101', label: 'Finance / 2026 — ann@acme.test' }], {
        missing: ['gone@acme.test'],
      }),
    );
    setup({
      sync: [owners],
      syncValues: {
        owner_ids: { operator: 'in', value: ['7', { id: '101', label: 'Finance' }, 'gone@acme.test'] },
      },
    });

    // Both the picker and the section's summary show them.
    await waitFor(() => expect(screen.getAllByText('Ann Lee (ann@acme.test)')).toHaveLength(2));
    expect(screen.getAllByText('Finance / 2026 — ann@acme.test')).toHaveLength(2);
    expect(screen.getAllByText('gone@acme.test (not found)')).toHaveLength(2);
    expect(screen.queryByText('Finance')).toBeNull();
    expect(lookupsOf('owner_ids')).toEqual([
      ['conn-1', 'owner_ids', { ids: ['7', '101', 'gone@acme.test'], limit: 20 }],
    ]);
    // Display only: what is saved is left as it was.
    expect(syncValue('owner_ids')).toEqual({
      operator: 'in',
      value: ['7', { id: '101', label: 'Finance' }, 'gone@acme.test'],
    });
  });

  it('keeps the saved labels when the connector cannot look its values up', async () => {
    getFilterFieldOptions.mockResolvedValue(page([]));
    setup({ sync: [owners], syncValues: { owner_ids: { operator: 'in', value: [{ id: '7', label: 'Ann' }] } } });

    await waitFor(() => expect(lookupsOf('owner_ids')).toHaveLength(1));
    await act(async () => {});
    expect(screen.getAllByText('Ann')).toHaveLength(2);
    expect(screen.queryByText(/not found/)).toBeNull();
  });

  it('keeps the saved labels when the lookup fails', async () => {
    getFilterFieldOptions.mockRejectedValue(new Error('Network Error'));
    setup({ sync: [owners], syncValues: { owner_ids: { operator: 'in', value: [{ id: '7', label: 'Ann' }] } } });

    await waitFor(() => expect(lookupsOf('owner_ids')).toHaveLength(1));
    await act(async () => {});
    expect(screen.getAllByText('Ann')).toHaveLength(2);
  });

  it('does not look up a value just picked from the list', async () => {
    getFilterFieldOptions.mockImplementation(async (_c, _k, params) =>
      params && 'ids' in params ? page([], { missing: [] }) : page([{ id: '8', label: 'Bo Kim (bo@acme.test)' }]),
    );
    setup({ sync: [{ ...owners, required: true }], syncValues: { owner_ids: { operator: 'in', value: [] } } });

    fireEvent.click(screen.getByRole('button', { name: 'Select Owners' }));
    fireEvent.click(await screen.findByText('Bo Kim (bo@acme.test)'));

    expect(syncValue('owner_ids')).toEqual({
      operator: 'in',
      value: [{ id: '8', label: 'Bo Kim (bo@acme.test)' }],
      type: 'list',
    });
    expect(lookupsOf('owner_ids')).toEqual([]);
  });

  it('shows the current label of a saved single choice', async () => {
    getFilterFieldOptions.mockResolvedValue(page([{ id: 's1', label: 'Design (renamed)' }], { missing: [] }));
    setup({
      sync: [{ name: 'space', displayName: 'Space', filterType: 'select', optionSourceType: 'dynamic', required: true }],
      syncValues: { space: { operator: 'is', value: [{ id: 's1', label: 'Design' }] } },
    });

    await waitFor(() => expect(screen.getAllByText(/Design \(renamed\)/).length).toBeGreaterThan(0));
    expect(screen.queryByText(/^Design$/)).toBeNull();
  });
});

describe('FiltersSection — dates', () => {
  it('explains that a rolling window has no dates to pick', () => {
    setup({ sync: [modified], syncValues: { modified: { operator: 'last_7_days', value: null } } });
    expect(screen.getByText(/The dates are worked out once, when you save the filter/)).toBeTruthy();
    expect(screen.getByText('Modified: Last 7 days')).toBeTruthy();
  });

  it('saves a picked date range as timestamps and shows it back', () => {
    setup({ sync: [{ ...modified, required: true }], syncValues: { modified: { operator: 'is_between', value: { start: null, end: null } } } });

    fireEvent.click(screen.getByText('Apply dates'));

    expect(syncValue('modified')).toEqual({
      operator: 'is_between',
      value: {
        start: new Date('2026-01-02T10:00').getTime(),
        end: new Date('2026-01-05T18:30').getTime(),
      },
      type: 'datetime',
    });
    expect(screen.getByTestId('picker-range').textContent).toBe('2026-01-02T10:00|2026-01-05T18:30');
    expect(screen.getByText('Modified: Is between · date range')).toBeTruthy();

    fireEvent.click(screen.getByText('Clear dates'));
    expect(syncValue('modified')).toEqual({ operator: 'is_between', value: { start: null, end: null }, type: 'datetime' });
  });

  it('keeps only the end date for "is before"', () => {
    const end = new Date('2026-03-01T09:15').getTime();
    setup({ sync: [{ ...modified, required: true }], syncValues: { modified: { operator: 'is_before', value: end } } });

    expect(screen.getByTestId('picker-range').textContent).toBe('|2026-03-01T09:15');
    fireEvent.click(screen.getByText('Apply dates'));
    expect(syncValue('modified')).toEqual({
      operator: 'is_before',
      value: { start: null, end: new Date('2026-01-05T18:30').getTime() },
      type: 'datetime',
    });
  });

  it('seeds a schema-provided date default', () => {
    const start = new Date('2025-06-01T00:00').getTime();
    setup({
      sync: [{ ...modified, defaultOperator: 'is_after', defaultValue: { operator: 'is_after', value: { start, end: null } } }],
    });
    expect(syncValue('modified')).toEqual({ operator: 'is_after', value: { start, end: null }, type: 'datetime' });
    expect(screen.getByTestId('picker-range').textContent).toBe('2025-06-01T00:00|');
  });
});

describe('FiltersSection — indexing filters and manual indexing', () => {
  const manual: FilterSchemaField = {
    name: 'enable_manual_sync',
    displayName: 'Manual indexing',
    description: 'Index only the records you pick.',
    filterType: 'boolean',
  };
  const pdfs: FilterSchemaField = {
    name: 'index_pdfs',
    displayName: 'Index PDFs',
    filterType: 'boolean',
    defaultValue: true,
  };

  it('shows manual indexing in its own card, off by default, and saves the switch', () => {
    setup({ indexing: [manual, pdfs] });

    expect(screen.getByText('Manual indexing')).toBeTruthy();
    expect(screen.getByText('Index only the records you pick.')).toBeTruthy();
    expect(indexingValue('enable_manual_sync')).toEqual({ operator: 'is', value: false, type: 'boolean' });

    const toggle = screen.getByRole('switch');
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    fireEvent.click(toggle);
    expect(indexingValue('enable_manual_sync')).toEqual({ operator: 'is', value: true, type: 'boolean' });
  });

  it('always shows indexing filters with their defaults, with no summary chips and no Clear', () => {
    setup({ indexing: [manual, pdfs] });

    expect(screen.getByText('Indexing filters')).toBeTruthy();
    expect(screen.getByText('Index PDFs')).toBeTruthy();
    expect(indexingValue('index_pdfs')).toEqual({ operator: 'is', value: true, type: 'boolean' });
    expect(screen.queryByText(/No filters yet/)).toBeNull();
    expect(screen.queryByRole('button', { name: /clear/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /add filter/i })).toBeNull();
  });

  it('locks the manual indexing switch when read-only', () => {
    setup({ indexing: [manual], readOnly: true });
    expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(true);
  });
});

describe('FiltersSection — folder patterns', () => {
  const shareFolders: FilterSchemaField = {
    name: 'folder_paths',
    displayName: 'Folders',
    filterType: 'list',
    operators: ['in', 'not_in'],
    optionSourceType: 'manual',
    required: true,
    pathStyle: 'windows',
    folderWildcards: true,
  };

  function type(value: string) {
    const input = screen.getByRole('textbox');
    fireEvent.change(input, { target: { value } });
    fireEvent.keyDown(input, { key: 'Enter' });
  }

  it('explains patterns, and that a share ignores case, on a field that takes them', () => {
    setup({ sync: [shareFolders], syncValues: { folder_paths: { operator: 'in', value: [] } } });

    expect(screen.getByTestId('folder-pattern-help')).toBeTruthy();
    expect(screen.getByText(/\*\* matches any number of folders/)).toBeTruthy();
    expect(screen.getByText('customer/*/quotes: the quotes folder of every customer')).toBeTruthy();
    expect(screen.getByText(/Names match whatever their case/)).toBeTruthy();
  });

  it('says names are case-sensitive on an object store', () => {
    setup({
      sync: [{ ...shareFolders, pathStyle: 'posix' }],
      syncValues: { folder_paths: { operator: 'in', value: [] } },
    });

    expect(screen.getByText(/Names are case-sensitive/)).toBeTruthy();
  });

  it('shows no pattern help on a field that takes none', () => {
    setup({
      sync: [{ ...shareFolders, folderWildcards: undefined }],
      syncValues: { folder_paths: { operator: 'in', value: [] } },
    });

    expect(screen.queryByTestId('folder-pattern-help')).toBeNull();
  });

  it('says why a new folder with an empty name in it cannot be saved', () => {
    setup({ sync: [shareFolders], syncValues: { folder_paths: { operator: 'in', value: [] } } });

    type('reports//2026');

    expect(screen.getByText('Folder "reports//2026" has an empty folder name between two slashes. Remove the extra "/".')).toBeTruthy();
  });

  it('says that excluding every folder leaves nothing to sync', () => {
    setup({ sync: [shareFolders], syncValues: { folder_paths: { operator: 'not_in', value: [] } } });

    type('**');

    expect(screen.getByText('Excluding "**" leaves nothing to sync. Remove it, or switch to Include.')).toBeTruthy();
  });

  it('leaves a folder saved before alone, whatever the newer checks say', () => {
    setup({ sync: [shareFolders], syncValues: { folder_paths: { operator: 'in', value: ['a//b'] } } });

    expect(screen.queryByText(/empty folder name/)).toBeNull();
    expect(screen.queryByText(/email/)).toBeNull();
  });

  it('points a file type typed as a folder to the extensions filter', () => {
    setup({ sync: [shareFolders], syncValues: { folder_paths: { operator: 'in', value: [] } } });

    type('reports/*.pdf');

    expect(screen.getByText(/Patterns pick folders, not files/)).toBeTruthy();
  });
});
