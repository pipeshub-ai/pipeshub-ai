import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { en } from '@/lib/__tests__/test-i18n';
import { KnowledgeHubApi } from '../api';
import { FilterBar } from '../components/filter-bar';
import { useKnowledgeBaseStore } from '../store';
import type { KnowledgeHubApiResponse } from '../types';
import { hubNode, hubResponse, installBrowserShims, renderInTheme } from './kb-page-harness';
import { useToastStore } from '@/lib/store/toast-store';

const nav = vi.hoisted(() => ({ search: new URLSearchParams() }));
vi.mock('next/navigation', () => ({ useSearchParams: () => nav.search }));

const STATUS_OPTIONS: KnowledgeHubApiResponse = hubResponse([], {
  filters: {
    applied: {
      q: null,
      nodeTypes: null,
      recordTypes: null,
      origins: null,
      connectorIds: null,
      kbIds: null,
      indexingStatus: null,
      createdAt: null,
      updatedAt: null,
      size: null,
      sortBy: 'name',
      sortOrder: 'asc',
    },
    available: {
      nodeTypes: [],
      recordTypes: [],
      origins: [],
      connectors: [],
      kbs: [],
      indexingStatus: [
        { id: 'QUEUED', label: 'Queued' },
        { id: 'IN_PROGRESS', label: 'In Progress' },
      ],
    },
  },
});

const ME_AND_PRIYA: { id: string; name: string; isCurrentUser: boolean; linked?: boolean }[] = [
  { id: 'u-me', name: 'Mei Lin', isCurrentUser: true },
  { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false },
];

/** The people lookup the Author filter asks, answering ``reply`` (by the typed query when a function). */
function lookup(reply: typeof ME_AND_PRIYA | ((q: string) => typeof ME_AND_PRIYA) = ME_AND_PRIYA) {
  return vi
    .spyOn(KnowledgeHubApi, 'searchAuthors')
    .mockImplementation(async ({ q }) => (typeof reply === 'function' ? reply(q) : reply));
}

const openAuthor = async () => {
  fireEvent.click(screen.getByRole('button', { name: /Author/ }));
  await act(async () => {});
};

beforeEach(() => {
  installBrowserShims();
  nav.search = new URLSearchParams();
  useToastStore.setState(useToastStore.getInitialState(), true);
  useKnowledgeBaseStore.setState(useKnowledgeBaseStore.getInitialState(), true);
  useKnowledgeBaseStore.setState({ allRecordsTableData: STATUS_OPTIONS });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('FilterBar', () => {
  it('keeps a status selection local until Apply filters is clicked', () => {
    const setAllRecordsFilter = vi.spyOn(useKnowledgeBaseStore.getState(), 'setAllRecordsFilter');
    const getAllRootItems = vi.spyOn(KnowledgeHubApi, 'getAllRootItems');
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    fireEvent.click(screen.getByRole('button', { name: /Status/ }));
    fireEvent.click(screen.getByText('Queued'));

    expect(setAllRecordsFilter).not.toHaveBeenCalled();
    expect(getAllRootItems).not.toHaveBeenCalled();
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.indexingStatus).toBeUndefined();

    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));

    expect(setAllRecordsFilter).toHaveBeenCalledTimes(1);
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.indexingStatus).toEqual(['QUEUED']);
    expect(screen.queryByRole('button', { name: 'Apply filters' })).toBeNull();
  });

  it('gives Apply filters a 44px touch target on a phone', async () => {
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = (query: string) =>
      ({
        matches: query.includes('max-width'),
        media: query,
        onchange: null,
        addEventListener: () => {},
        removeEventListener: () => {},
        addListener: () => {},
        removeListener: () => {},
        dispatchEvent: () => false,
      }) as MediaQueryList;

    try {
      renderInTheme(<FilterBar pageViewMode="all-records" />);
      fireEvent.click(screen.getByRole('button', { name: /Status/ }));
      fireEvent.click(screen.getByText('Queued'));

      expect(screen.getByRole('button', { name: 'Apply filters' }).style.minHeight).toBe('44px');
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it('clears applied filters immediately', () => {
    useKnowledgeBaseStore.setState({ allRecordsFilter: { indexingStatus: ['QUEUED'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    fireEvent.click(screen.getByText('Clear filter'));

    expect(useKnowledgeBaseStore.getState().allRecordsFilter).toEqual({});
    expect(screen.queryByText('Clear Filter')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Apply filters' })).toBeNull();
  });

  it('Author and Last modified by chips after Connector in All records, and none in Collections', () => {
    const LABELS = ['Type', 'Status', 'Source', 'Connector', 'Author', 'Last modified by', 'Size'];
    const chipLabels = () =>
      Array.from(screen.getByTestId('kb-filter-chips').querySelectorAll('button'))
        .map((b) => LABELS.find((label) => Array.from(b.querySelectorAll('span')).some((el) => el.textContent === label)))
        .filter(Boolean);

    renderInTheme(<FilterBar pageViewMode="all-records" />);
    expect(chipLabels()).toEqual(['Type', 'Status', 'Source', 'Connector', 'Author', 'Last modified by', 'Size']);
    cleanup();

    useKnowledgeBaseStore.setState({ tableData: STATUS_OPTIONS });
    renderInTheme(<FilterBar pageViewMode="collections" />);
    expect(chipLabels()).toEqual(['Type', 'Status', 'Size']);
  });

  it('asks for no Author options while the page loads, only when the filter is opened', async () => {
    const asked = lookup();
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    expect(asked).not.toHaveBeenCalled();

    await openAuthor();
    expect(asked).toHaveBeenCalledTimes(1);
    expect(asked.mock.calls[0]![0]).toEqual({ q: '', role: 'author', connectorIds: undefined });
  });

  it('offers the lookup\'s people, the caller marked as you, never a row\'s author, and applies authorIds', async () => {
    lookup();
    useKnowledgeBaseStore.setState({
      allRecordsTableData: {
        ...STATUS_OPTIONS,
        // A row's author the lookup does not return must never become an option.
        items: [hubNode({ id: 'r1', name: 'Hidden.pdf', author: { id: 'u-other', name: 'Sam Other' } })],
      },
    });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    await openAuthor();
    expect(screen.getByText('Mei Lin (you)')).toBeTruthy();
    expect(screen.queryByText('Sam Other')).toBeNull();
    fireEvent.click(screen.getByText('Priya Shah'));
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));

    expect(useKnowledgeBaseStore.getState().allRecordsFilter.authorIds).toEqual(['u-priya']);
  });

  it('lists members with nothing readable after the authors, under Other members, and they can be applied', async () => {
    lookup([{ id: 'u-bo', name: 'Bo Chen', isCurrentUser: false, linked: false }, ...ME_AND_PRIYA]);
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    const labels = ['Mei Lin (you)', 'Priya Shah', 'Other members', 'Bo Chen'].map((text) => screen.getByText(text));
    for (let i = 1; i < labels.length; i++) {
      expect(labels[i - 1]!.compareDocumentPosition(labels[i]!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    }
    expect(screen.getByText('Nothing recent by them is in what you can access here.')).toBeTruthy();
    fireEvent.click(screen.getByText('Bo Chen'));
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.authorIds).toEqual(['u-bo']);
  });

  it('keeps a chosen member under Other members after the authors', async () => {
    lookup([{ id: 'u-bo', name: 'Bo Chen', isCurrentUser: false, linked: false }, ...ME_AND_PRIYA]);
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Bo Chen' }));
    expect(screen.getByRole('checkbox', { name: 'Bo Chen' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getAllByText('Other members')).toHaveLength(1);
    const [priya, head, bo] = [
      screen.getByRole('checkbox', { name: 'Priya Shah' }),
      screen.getByText('Other members'),
      screen.getByRole('checkbox', { name: 'Bo Chen' }),
    ];
    expect(priya.compareDocumentPosition(head) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(head.compareDocumentPosition(bo) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('says only the first 20 people are listed when the lookup returns a full page', async () => {
    const page = (n: number) => Array.from({ length: n }, (_, i) => ({
      id: `p-${i}`, name: `Person ${String(i).padStart(2, '0')}`, isCurrentUser: false,
    }));
    const NOTE = 'Showing the first 20 people. Type a name to find others.';
    lookup(page(19));
    const first = renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(screen.getByRole('checkbox', { name: 'Person 18' })).toBeTruthy();
    expect(screen.queryByText(NOTE)).toBeNull();
    first.unmount();

    lookup(page(20));
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(screen.getByRole('checkbox', { name: 'Person 19' })).toBeTruthy();
    expect(screen.getByText(NOTE)).toBeTruthy();
  });

  it('does not carry a chosen member\'s Other members place into another connector scope', async () => {
    const BO = { id: 'u-bo', name: 'Bo Chen', isCurrentUser: false, linked: false };
    vi.spyOn(KnowledgeHubApi, 'searchAuthors').mockImplementation(async ({ connectorIds }) =>
      connectorIds ? ME_AND_PRIYA : [...ME_AND_PRIYA, BO]);
    nav.search = new URLSearchParams('view=all-records');
    useKnowledgeBaseStore.setState({ allRecordsFilter: { authorIds: ['u-bo'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    const openAuthorTrigger = async () => {
      fireEvent.click(screen.getAllByRole('button', { name: /Author/ })[0]!);
      await act(async () => {});
    };
    await openAuthorTrigger();
    await waitFor(() => expect(screen.getAllByText('Other members')).toHaveLength(1));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await act(async () => {});

    // Bo has recent records in app-2: the lookup there does not list Bo, so nothing may say Bo has none.
    act(() => useKnowledgeBaseStore.setState({ allRecordsFilter: { authorIds: ['u-bo'], connectorIds: ['app-2'] } }));
    await openAuthorTrigger();
    await waitFor(() => expect(screen.getByRole('checkbox', { name: 'Bo Chen' })).toBeTruthy());
    expect(screen.queryByText('Other members')).toBeNull();
  });

  it('shows no Other members heading when every person is linked', async () => {
    lookup();
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(screen.getByText('Priya Shah')).toBeTruthy();
    expect(screen.queryByText('Other members')).toBeNull();
  });

  it('asks by what is typed, from 2 letters, and says to type more when no one matches', async () => {
    const asked = lookup((q) => (q === 'pri' ? ME_AND_PRIYA.slice(1) : []));
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();

    fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'p' } });
    await waitFor(() => expect(screen.getByText('Type at least 3 letters to find people.')).toBeTruthy());
    fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'pr' } });
    await waitFor(() => expect(screen.getByText('No people match. Type at least 3 letters to search part of a name.')).toBeTruthy());
    fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'pri' } });
    await waitFor(() => expect(asked.mock.calls.at(-1)![0].q).toBe('pri'));
    await waitFor(() => expect(screen.getByText('Priya Shah')).toBeTruthy());
    fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'zed' } });
    await waitFor(() => expect(screen.getByText('No authors match. Type more of the name.')).toBeTruthy());
    expect(asked.mock.calls.map((call) => call[0].q)).not.toContain('p');
  });

  it('a Collections link that names authors shows no Author chip and no over-limit notice', () => {
    useToastStore.setState({ toasts: [] });
    nav.search = new URLSearchParams(`authorIds=${Array.from({ length: 25 }, (_, i) => `u-${i}`).join(',')}`);
    useKnowledgeBaseStore.setState({ tableData: STATUS_OPTIONS });
    renderInTheme(<FilterBar pageViewMode="collections" />);
    expect(screen.queryByText('Author')).toBeNull();
    expect(useToastStore.getState().toasts.filter((x) => x.variant === 'info')).toEqual([]);
  });

  it('Author says that someone may be missing when a source was left out, with names and without', async () => {
    const NOTE = en.filter.sourcesLeftOut;
    expect(NOTE).toBeTruthy();
    const answers = vi.spyOn(KnowledgeHubApi, 'searchAuthors');
    answers.mockResolvedValue(Object.assign([...ME_AND_PRIYA], { leftOut: true as const }));
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(screen.getByText('Priya Shah')).toBeTruthy();
    expect(screen.getByText(NOTE)).toBeTruthy();
    cleanup();
    answers.mockResolvedValue(Object.assign([], { leftOut: true as const }));
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(screen.getByText((text) => text.length > NOTE.length && text.endsWith(NOTE))).toBeTruthy();
    cleanup();
    answers.mockResolvedValue(ME_AND_PRIYA);
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(screen.getByText('Priya Shah')).toBeTruthy();
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it('says the lookup failed instead of showing no one', async () => {
    vi.spyOn(KnowledgeHubApi, 'searchAuthors').mockRejectedValue(new Error('down'));
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    await waitFor(() => expect(screen.getByText("Couldn't load people. Try again.")).toBeTruthy());
  });

  it('keeps the lookup to the open app or chosen connectors (All records)', async () => {
    const asked = lookup();
    nav.search = new URLSearchParams('view=all-records&nodeType=app&nodeId=app-9');
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(asked.mock.calls.at(-1)![0].connectorIds).toEqual(['app-9']);
    cleanup();

    nav.search = new URLSearchParams('view=all-records');
    useKnowledgeBaseStore.setState({ allRecordsFilter: { connectorIds: ['app-2', 'kb-3'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    expect(asked.mock.calls.at(-1)![0].connectorIds).toEqual(['app-2', 'kb-3']);
  });

  it('clears an applied Author filter with its own clear control', () => {
    useKnowledgeBaseStore.setState({ allRecordsFilter: { authorIds: ['u-priya'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    fireEvent.click(screen.getByRole('button', { name: 'Clear Author filter' }));
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.authorIds).toEqual([]);
  });
});

describe('FilterBar Author, fix round 1', () => {
  // With a selection the chip's trigger is a button named "Author is …" (one value names itself) or "Author is any of …".
  const openSelectedAuthorChip = () => fireEvent.click(screen.getByRole('button', { name: /^Author\s+is/ }));
  const infoToasts = () => useToastStore.getState().toasts.filter((t) => t.variant === 'info').map((t) => t.title);
  it('F1: a person with no name is not offered and does not break the bar or its search', async () => {
    lookup([{ id: 'p-nameless', name: null as unknown as string, isCurrentUser: false }, ME_AND_PRIYA[1]!]);
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    await openAuthor();
    expect(screen.getByText('Priya Shah')).toBeTruthy();
    expect(screen.queryByText('p-nameless')).toBeNull();
    fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'pri' } });
    await waitFor(() => expect(screen.getByText('Priya Shah')).toBeTruthy());
  });

  it('F2: a selected id the list does not hold shows a neutral label, never the id', () => {
    useKnowledgeBaseStore.setState({ allRecordsTableData: null, allRecordsFilter: { authorIds: ['u-gone'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    // The chip names its one value, and the open list shows it too: the neutral label in both, never the id.
    expect(screen.getByRole('button', { name: /^Author\s+is\s+Person not in this list$/ })).toBeTruthy();
    openSelectedAuthorChip();
    expect(screen.getAllByText('Person not in this list').length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toContain('u-gone');
  });

  it('a selected id a listed row names is shown by that name before the filter is opened', () => {
    const rows = hubResponse(
      [
        hubNode({ id: 'r-1', name: 'a.pdf', author: { id: 'u-jason', name: 'Jason Carr' } }),
        hubNode({ id: 'r-2', name: 'b.pdf', lastModifiedBy: { id: 'u-lee', name: 'Lee Wu' } }),
      ],
      { filters: STATUS_OPTIONS.filters },
    );
    useKnowledgeBaseStore.setState({
      allRecordsTableData: rows,
      allRecordsFilter: { authorIds: ['u-jason', 'u-lee', 'u-gone'] },
    });
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    openSelectedAuthorChip();
    expect(screen.getAllByText('Jason Carr').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Lee Wu').length).toBeGreaterThan(0);
    // An id no visible row names keeps the neutral label.
    expect(screen.getAllByText('Person not in this list').length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toContain('u-jason');
  });

  it('F2: a person picked from the lookup stays named after the lookup moves on', async () => {
    const asked = lookup((q) => (q === 'zed' ? [] : ME_AND_PRIYA));
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openAuthor();
    fireEvent.click(screen.getByText('Priya Shah'));
    fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'zed' } });
    await waitFor(() => expect(asked.mock.calls.at(-1)![0].q).toBe('zed'));
    await act(async () => {});
    expect(screen.queryByText('Mei Lin (you)')).toBeNull();
    expect(screen.getAllByText('Priya Shah').length).toBeGreaterThan(0);
    expect(screen.queryByText('Person not in this list')).toBeNull();
  });

  it('F4: a 21st pick is not added, and the bar says why', async () => {
    const people = Array.from({ length: 21 }, (_, i) => ({ id: `u-${i + 1}`, name: `Person ${i + 1}`, isCurrentUser: false }));
    lookup(people);
    useKnowledgeBaseStore.setState({ allRecordsFilter: { authorIds: people.slice(0, 20).map((p) => p.id) } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    openSelectedAuthorChip();
    await act(async () => {});
    fireEvent.click(screen.getByText('Person 21'));
    expect(infoToasts()).toEqual(['You can filter by up to 20 authors. Only the first 20 are used.']);
    expect(screen.queryByRole('button', { name: 'Apply filters' })).toBeNull();
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.authorIds).toHaveLength(20);
  });

  it('F4: a link with more than 20 authors says only the first 20 are used', () => {
    nav.search = new URLSearchParams(`authorIds=${Array.from({ length: 25 }, (_, i) => `u-${i}`).join(',')}`);
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    expect(infoToasts()).toEqual(['You can filter by up to 20 authors. Only the first 20 are used.']);
  });

  it('F4: a link with 20 authors says nothing', () => {
    nav.search = new URLSearchParams(`authorIds=${Array.from({ length: 20 }, (_, i) => `u-${i}`).join(',')},u-0`);
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    expect(infoToasts()).toEqual([]);
  });
});

describe('FilterBar Last modified by', () => {
  const infoToasts = () => useToastStore.getState().toasts.filter((t) => t.variant === 'info').map((t) => t.title);
  const openModifier = async () => {
    fireEvent.click(screen.getByRole('button', { name: /Last modified by/ }));
    await act(async () => {});
  };

  it('asks no editor lookup until opened, then asks with role editor and applies modifierIds only', async () => {
    const asked = lookup();
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    expect(asked).not.toHaveBeenCalled();

    await openModifier();
    expect(asked).toHaveBeenCalledTimes(1);
    expect(asked.mock.calls[0]![0]).toEqual({ q: '', role: 'editor', connectorIds: undefined });

    fireEvent.click(screen.getByText('Priya Shah'));
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    const applied = useKnowledgeBaseStore.getState().allRecordsFilter;
    expect(applied.modifierIds).toEqual(['u-priya']);
    expect(applied.authorIds).toBeUndefined();
  });

  it('keeps Author and Last modified by selections separate', async () => {
    lookup();
    useKnowledgeBaseStore.setState({ allRecordsFilter: { authorIds: ['u-me'], modifierIds: ['u-priya'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    fireEvent.click(screen.getByRole('button', { name: /^Last modified by\s+is/ }));
    await act(async () => {});
    fireEvent.click(screen.getByText('Mei Lin (you)'));
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter).toEqual({ authorIds: ['u-me'], modifierIds: ['u-priya', 'u-me'] });
  });

  it('is hidden in Collections, with no notice for a link that names last editors', () => {
    nav.search = new URLSearchParams(`modifierIds=${Array.from({ length: 25 }, (_, i) => `u-${i}`).join(',')}`);
    useKnowledgeBaseStore.setState({ tableData: STATUS_OPTIONS });
    renderInTheme(<FilterBar pageViewMode="collections" />);

    expect(screen.queryByText('Last modified by')).toBeNull();
    expect(infoToasts()).toEqual([]);
  });

  it('says when no people match and when the lookup fails', async () => {
    lookup([]);
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openModifier();
    expect(screen.getByText('No people who last modified a record match. Type more of the name.')).toBeTruthy();
    cleanup();

    vi.restoreAllMocks();
    vi.spyOn(KnowledgeHubApi, 'searchAuthors').mockRejectedValue(new Error('down'));
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    await openModifier();
    expect(screen.getByText("Couldn't load people. Try again.")).toBeTruthy();
  });

  it('a 21st pick is not added, and the bar says why', async () => {
    const people = Array.from({ length: 21 }, (_, i) => ({ id: `u-${i + 1}`, name: `Person ${i + 1}`, isCurrentUser: false }));
    lookup(people);
    useKnowledgeBaseStore.setState({ allRecordsFilter: { modifierIds: people.slice(0, 20).map((p) => p.id) } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    fireEvent.click(screen.getByRole('button', { name: /^Last modified by\s+is/ }));
    await act(async () => {});
    fireEvent.click(screen.getByText('Person 21'));
    expect(infoToasts()).toEqual(['You can filter by up to 20 people. Only the first 20 are used.']);
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.modifierIds).toHaveLength(20);
  });

  it('a link with more than 20 last editors says only the first 20 are used; 20 says nothing', () => {
    nav.search = new URLSearchParams(`modifierIds=${Array.from({ length: 25 }, (_, i) => `u-${i}`).join(',')}`);
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    expect(infoToasts()).toEqual(['You can filter by up to 20 people. Only the first 20 are used.']);
    cleanup();
    useToastStore.setState(useToastStore.getInitialState(), true);

    nav.search = new URLSearchParams(`modifierIds=${Array.from({ length: 20 }, (_, i) => `u-${i}`).join(',')},u-0`);
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    expect(infoToasts()).toEqual([]);
  });

  it('clears an applied Last modified by filter with its own clear control', () => {
    useKnowledgeBaseStore.setState({ allRecordsFilter: { modifierIds: ['u-priya'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    fireEvent.click(screen.getByRole('button', { name: 'Clear Last modified by filter' }));
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.modifierIds).toEqual([]);
  });

  it('Clear filter removes it from the applied filter', () => {
    useKnowledgeBaseStore.setState({ allRecordsFilter: { modifierIds: ['u-priya'] } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);

    fireEvent.click(screen.getByText('Clear filter'));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter).toEqual({});
  });
});
