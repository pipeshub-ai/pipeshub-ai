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
