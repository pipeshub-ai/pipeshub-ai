import { beforeEach, describe, expect, it } from 'vitest';
import {
  EMPTY_COMPOSER_FILTERS,
  NEW_CHAT_KEY,
  composerFilterCount,
  composerFiltersOffered,
  composerValueCount,
  fromAppliedFilters,
  toApiFilters,
  toAppliedFilters,
  turnComposerScope,
  useComposerFiltersStore,
  withTurnComposerFilters,
} from '../composer-filters-store';

import { hasComposerApplied, hasDate, toApiDates } from '../composer-filters-store';

const priya = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: true };
const arjun = { id: 'p-arjun', name: 'Arjun Rao' };

const store = () => useComposerFiltersStore.getState();

beforeEach(() => {
  useComposerFiltersStore.setState({ bySlot: {} });
});

describe('composer filter store (TS-UIC-01)', () => {
  it('sets, removes and clears filters for one conversation', () => {
    store().setPeople('s1', [priya, arjun]);
    store().setModifiers('s1', [arjun]);
    expect(composerFilterCount(store().get('s1'))).toBe(2);

    store().setPeople('s1', [arjun]);
    expect(store().get('s1').people).toEqual([arjun]);

    store().clear('s1');
    expect(store().get('s1')).toEqual(EMPTY_COMPOSER_FILTERS);
  });

  it('keeps filters across questions until they are removed (D5)', () => {
    store().setPeople('s1', [priya]);
    const first = toApiFilters(store().get('s1'));
    const second = toApiFilters(store().get('s1'));
    expect(second).toEqual(first);
    expect(first.filters.people).toEqual([{ roles: ['author'], ids: ['u-priya'] }]);

    store().setPeople('s1', []);
    expect(toApiFilters(store().get('s1')).filters.people).toBeUndefined();
  });

  it('builds the API payload: people clauses only, never a type or a date', () => {
    const payload = toApiFilters({ people: [priya], modifiers: [arjun] });
    expect(payload).toEqual({
      filters: {
        people: [
          { roles: ['author'], ids: ['u-priya'] },
          { roles: ['editor'], ids: ['p-arjun'] },
        ],
      },
    });
  });

  it('sends nothing when no filter is set', () => {
    expect(toApiFilters(EMPTY_COMPOSER_FILTERS)).toEqual({ filters: {} });
    expect(toAppliedFilters(EMPTY_COMPOSER_FILTERS)).toEqual({});
  });

  it('replays from appliedFilters, chips and all', () => {
    const applied = toAppliedFilters({ people: [priya, arjun], modifiers: [] });
    expect(applied.people).toEqual([
      { roles: ['author'], ids: ['u-priya', 'p-arjun'], labels: ['Priya Shah', 'Arjun Rao'] },
    ]);
    const back = fromAppliedFilters(applied);
    expect(back.people.map((p) => [p.id, p.name])).toEqual([
      ['u-priya', 'Priya Shah'],
      ['p-arjun', 'Arjun Rao'],
    ]);
  });

  it('replays a shared turn without people (the server removed them) as no filter', () => {
    const back = fromAppliedFilters({ apps: [], kb: [] });
    expect(back.people).toEqual([]);
    expect(composerFilterCount(back)).toBe(0);
  });

  it('drops replayed values it does not know instead of sending them on', () => {
    const back = fromAppliedFilters({
      apps: [],
      kb: [],
      people: [{ roles: ['author'], ids: ['', 'u-1'], labels: ['x', 'One'] }],
    });
    expect(back.people).toEqual([{ id: 'u-1', name: 'One' }]);
  });

  it('keeps no state between conversations', () => {
    store().setPeople('s1', [priya]);
    expect(store().get('s2')).toEqual(EMPTY_COMPOSER_FILTERS);
    store().setPeople('s2', [arjun]);
    expect(store().get('s1').people).toEqual([priya]);
  });

  it('a new chat starts empty, and its filters move to the conversation it becomes', () => {
    store().setPeople(NEW_CHAT_KEY, [priya]);
    store().adoptNewChat('s9');
    expect(store().get('s9').people).toEqual([priya]);
    expect(store().get(NEW_CHAT_KEY)).toEqual(EMPTY_COMPOSER_FILTERS);

    store().setPeople(NEW_CHAT_KEY, [arjun]);
    store().onActiveKeyChange('s9', NEW_CHAT_KEY);
    expect(store().get(NEW_CHAT_KEY)).toEqual(EMPTY_COMPOSER_FILTERS);
  });

  it('replay fills a conversation once and never overwrites what the person changed since', () => {
    const applied = { apps: [], kb: [], people: [{ roles: ['author' as const], ids: ['u-1'], labels: ['One'] }] };
    store().replay('s1', applied);
    expect(store().get('s1').people).toEqual([{ id: 'u-1', name: 'One' }]);
    store().setPeople('s1', []);
    store().replay('s1', applied);
    expect(store().get('s1').people).toEqual([]);
  });

  it('a newer question replacing the slot clears the refusal of the date it replaced', () => {
    store().setDate('s1', { field: 'created', after: '2026-12-01' });
    store().replay('s1', { apps: [], kb: [] }, 'q1');
    store().setDate('s1', { field: 'created', after: '2026-12-02' });
    store().markDateRefused('s1', 'refused');
    // Another device asked a newer question: the refetch replaces this slot's filters.
    store().replay('s1', { apps: [], kb: [], createdAfter: '2026-11-01' }, 'q2');
    expect(store().get('s1').date).toEqual({ field: 'created', after: '2026-11-01' });
    expect(store().dateRefused['s1']).toBeUndefined();
  });

  it('the same question refetched keeps the date and its refusal', () => {
    store().replay('s1', { apps: [], kb: [], createdAfter: '2026-12-01' }, 'q1');
    store().markDateRefused('s1', 'refused');
    store().replay('s1', { apps: [], kb: [], createdAfter: '2026-12-01' }, 'q1');
    expect(store().dateRefused['s1']).toBe('refused');
  });
});

describe('withTurnComposerFilters (ask again)', () => {
  it("uses the turn's own people, not the composer's", () => {
    const request = { filters: { apps: ['a1'], kb: [], people: [{ roles: ['author' as const], ids: ['now'] }] } };
    const out = withTurnComposerFilters(request, {
      apps: [],
      kb: [],
      people: [{ roles: ['author'], ids: ['then'], labels: ['Then'] }],
    });
    expect(out.filters).toEqual({ apps: ['a1'], kb: [], people: [{ roles: ['author'], ids: ['then'] }] });
  });

  it('a turn without them sends none', () => {
    const out = withTurnComposerFilters(
      { filters: { apps: [], kb: [], people: [{ roles: ['author' as const], ids: ['now'] }] } },
      undefined,
    );
    expect(out).toEqual({ filters: { apps: [], kb: [] } });
  });
});

describe('turnComposerScope (regenerate, edit)', () => {
  it("is the question's people", () => {
    expect(
      turnComposerScope({ apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-1'], labels: ['One'] }] }),
    ).toEqual({ filters: { people: [{ roles: ['author'], ids: ['u-1'] }] } });
  });

  it('is null for a question without composer filters', () => {
    expect(turnComposerScope({ apps: [{ id: 'a', name: 'A' }], kb: [] } as never)).toBeNull();
    expect(turnComposerScope(undefined)).toBeNull();
  });
});

describe('composerFiltersOffered', () => {
  const assistant = { isAgent: false, agentKnowledgeDefaults: null, queryMode: 'chat' };

  it('offers the filters in an assistant chat', () => {
    expect(composerFiltersOffered(assistant)).toBe(true);
  });

  it('does not offer them in the search view, which has its own filter row', () => {
    expect(composerFiltersOffered({ ...assistant, searchMode: true })).toBe(false);
  });

  it('does not offer them in web search', () => {
    expect(composerFiltersOffered({ ...assistant, queryMode: 'web-search' })).toBe(false);
  });

  it('offers them to an agent only when it has knowledge to search', () => {
    expect(composerFiltersOffered({ ...assistant, isAgent: true })).toBe(false);
    expect(composerFiltersOffered({ ...assistant, isAgent: true, agentKnowledgeDefaults: { apps: ['a'], kb: [] } })).toBe(true);
  });
});

describe('composerValueCount', () => {
  it('counts every chosen value, whichever control holds it', () => {
    const f = {
      people: [{ id: 'a', name: 'A' }, { id: 'b', name: 'B' }],
      modifiers: [{ id: 'c', name: 'C' }],
      others: [{ roles: ['author', 'editor'], ids: ['d', 'd', 'e'], labels: [] }],
    };
    expect(composerValueCount(f as never)).toBe(5);
    expect(composerValueCount({ people: [], modifiers: [] })).toBe(0);
  });
});

describe('date filter', () => {
  const people = { people: [], modifiers: [] };

  // The four modes, as the date picker's apply handler stores them (on = one day on both sides).
  it.each([
    ['on', { field: 'created', after: '2026-12-03', before: '2026-12-03' }, { createdAfter: '2026-12-03', createdBefore: '2026-12-03' }],
    ['before', { field: 'created', before: '2026-12-03' }, { createdBefore: '2026-12-03' }],
    ['after', { field: 'modified', after: '2026-12-03' }, { modifiedAfter: '2026-12-03' }],
    ['between', { field: 'modified', after: '2026-12-01', before: '2026-12-05' }, { modifiedAfter: '2026-12-01', modifiedBefore: '2026-12-05' }],
  ] as const)('%s: maps to the matching request fields and back from appliedFilters', (_mode, date, fields) => {
    const f = { ...people, date };
    expect(toApiDates(date)).toEqual(fields);
    expect(toApiFilters(f)).toEqual({ filters: { dates: fields } });
    expect(toAppliedFilters(f)).toEqual(fields);
    expect(fromAppliedFilters({ apps: [], kb: [], ...fields }).date).toEqual(date);
    expect(hasComposerApplied({ apps: [], kb: [], ...fields })).toBe(true);
    expect(composerFilterCount(f)).toBe(1);
    expect(composerValueCount(f)).toBe(1);
  });

  it('sends nothing for an empty or unset date, and the key is absent', () => {
    expect(hasDate(undefined)).toBe(false);
    expect(hasDate({ field: 'created' })).toBe(false);
    expect(toApiFilters({ ...people, date: { field: 'created' } })).toEqual({ filters: {} });
    store().setDate('s1', { field: 'created' });
    expect(store().get('s1').date).toBeUndefined();
  });

  it('is kept per conversation, cleared with the rest, and moves with a new chat', () => {
    store().setDate('s1', { field: 'created', after: '2026-12-01' });
    expect(store().get('s2').date).toBeUndefined();
    store().setDate('s1', undefined);
    expect(store().get('s1').date).toBeUndefined();
    store().setDate(NEW_CHAT_KEY, { field: 'modified', before: '2026-12-09' });
    store().adoptNewChat('s9');
    expect(store().get('s9').date).toEqual({ field: 'modified', before: '2026-12-09' });
    store().clear('s9');
    expect(store().get('s9')).toEqual(EMPTY_COMPOSER_FILTERS);
  });

  it('replay ignores values that are not a day, so a stored turn is never widened by junk', () => {
    expect(fromAppliedFilters({ apps: [], kb: [], createdAfter: 'yesterday' }).date).toBeUndefined();
  });

  it('replay keeps a stored datetime bound as it was, never cut to its day', () => {
    const applied = { apps: [], kb: [], createdAfter: '2026-12-01T10:00:00Z', createdBefore: '2026-12-05' };
    const date = fromAppliedFilters(applied).date;
    expect(date).toEqual({ field: 'created', after: '2026-12-01T10:00:00Z', before: '2026-12-05' });
    expect(toApiDates(date)).toEqual({ createdAfter: '2026-12-01T10:00:00Z', createdBefore: '2026-12-05' });
    expect(turnComposerScope(applied)).toEqual({ filters: { dates: { createdAfter: '2026-12-01T10:00:00Z', createdBefore: '2026-12-05' } } });
  });

  it('replay keeps the bounds on both fields: the picker shows one, and the other is sent as it was', () => {
    const applied = { apps: [], kb: [], createdAfter: '2026-12-01', modifiedBefore: '2026-12-05' };
    const date = fromAppliedFilters(applied).date;
    expect(date).toEqual({ field: 'created', after: '2026-12-01', more: { modifiedBefore: '2026-12-05' } });
    expect(toApiDates(date)).toEqual({ createdAfter: '2026-12-01', modifiedBefore: '2026-12-05' });
    expect(turnComposerScope(applied)).toEqual({ filters: { dates: { createdAfter: '2026-12-01', modifiedBefore: '2026-12-05' } } });
    // A new choice of date replaces the whole date filter.
    store().setDate('s10', { field: 'created', after: '2026-12-02' });
    expect(toApiDates(store().get('s10').date)).toEqual({ createdAfter: '2026-12-02' });
  });

  it('Ask again, Regenerate and Edit re-send the stored turn dates, and only those', () => {
    const applied = { apps: [], kb: [], createdAfter: '2026-12-01', createdBefore: '2026-12-05' };
    expect(turnComposerScope(applied)).toEqual({ filters: { dates: { createdAfter: '2026-12-01', createdBefore: '2026-12-05' } } });
    expect(turnComposerScope({ apps: [], kb: [] })).toBeNull();
    const request = { filters: { apps: ['a'], kb: [], dates: { modifiedAfter: '2026-01-01' } } };
    expect(withTurnComposerFilters(request, applied).filters).toEqual({
      apps: ['a'], kb: [], dates: { createdAfter: '2026-12-01', createdBefore: '2026-12-05' },
    });
    expect(withTurnComposerFilters(request, { apps: [], kb: [] }).filters).toEqual({ apps: ['a'], kb: [] });
  });

  it('a person and a date together give both', () => {
    const f = { people: [priya], modifiers: [], date: { field: 'created' as const, after: '2026-12-01' } };
    expect(toApiFilters(f)).toEqual({
      filters: { people: [{ roles: ['author'], ids: ['u-priya'] }], dates: { createdAfter: '2026-12-01' } },
    });
    expect(composerFilterCount(f)).toBe(2);
  });
});


describe('stale date refusals', () => {
  beforeEach(() => {
    useComposerFiltersStore.getState().reset();
  });

  it('prune drops the refusals of slots that are gone and keeps the live and new-chat ones', () => {
    store().markDateRefused('s1', 'live');
    store().markDateRefused('s2', 'gone');
    store().markDateRefused(NEW_CHAT_KEY, 'new');
    store().prune(new Set(['s1']));
    expect(store().dateRefused).toEqual({ s1: 'live', [NEW_CHAT_KEY]: 'new' });
  });

  it('adopting the new chat into a slot clears its refusal, so the next new chat starts clean', () => {
    store().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-19' });
    store().markDateRefused(NEW_CHAT_KEY, 'future');
    store().adoptNewChat('s9');
    expect(store().dateRefused[NEW_CHAT_KEY]).toBeUndefined();
    expect(store().get('s9').date).toEqual({ field: 'created', after: '2026-12-19' });
  });

  it('adopting clears it even when the slot already had filters of its own', () => {
    store().setPeople('s9', [priya]);
    store().setDate(NEW_CHAT_KEY, { field: 'created', after: '2026-12-19' });
    store().markDateRefused(NEW_CHAT_KEY, 'future');
    store().adoptNewChat('s9');
    expect(store().dateRefused).toEqual({});
  });

  it('opening a new chat from another conversation clears a refusal left under the new-chat key, and leaves the conversation its own', () => {
    store().markDateRefused(NEW_CHAT_KEY, 'future');
    store().markDateRefused('s1', 'kept');
    store().onActiveKeyChange('s1', NEW_CHAT_KEY);
    expect(store().dateRefused).toEqual({ s1: 'kept' });
  });
});
