/**
 * TS-UIS-01, TS-UIS-05 and TS-PERF-05: the pure functions that narrow fetched results in the browser.
 */
import { describe, it, expect } from 'vitest';
import type { SearchResultItem, SearchResultMetadata } from '@/chat/types';
import {
  EMPTY_NARROWING,
  hiddenForNoPerson,
  narrowResults,
  narrowingCount,
  narrowingToSearchFields,
  MAX_PEOPLE_PER_CLAUSE,
  peopleOn,
  sameNarrowing,
  type ResultNarrowing,
} from '../narrowing';

const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false };
const ARJUN = { id: 'u-arjun', name: 'Arjun Rao', isCurrentUser: false };
const MEI = { id: 'u-mei', name: 'Mei Lin', isCurrentUser: true };

const at = (y: number, m: number, d: number, h = 12) => new Date(y, m - 1, d, h).getTime();

function hit(id: string, meta: Partial<SearchResultMetadata> = {}): SearchResultItem {
  return {
    score: 0.5,
    citationType: 'vectordb|document',
    content: id,
    metadata: {
      orgId: 'org-a',
      recordId: id,
      virtualRecordId: `v-${id}`,
      recordName: id,
      recordType: 'FILE',
      origin: 'CONNECTOR',
      connector: 'SHAREPOINT ONLINE',
      connectorId: 'sp-1',
      extension: 'pdf',
      mimeType: 'application/pdf',
      ...meta,
    },
  };
}

const n = (patch: Partial<ResultNarrowing>): ResultNarrowing => ({ ...EMPTY_NARROWING, ...patch });

describe('narrowResults', () => {
  const results = [
    hit('a', { author: PRIYA, lastModifiedBy: ARJUN, sourceCreatedAtTimestamp: at(2026, 10, 2), sourceLastModifiedTimestamp: at(2026, 10, 20) }),
    hit('b', { author: ARJUN, connector: 'JIRA', connectorId: 'jira-1', recordType: 'TICKET', extension: '' }),
    hit('c', { author: null, extension: 'docx', mimeType: '' }),
    hit('d', { author: PRIYA, recordType: 'MAIL', connector: 'GMAIL', extension: '', sourceCreatedAtTimestamp: at(2026, 8, 1) }),
  ];

  it('keeps everything with no filter', () => {
    expect(narrowResults(results, EMPTY_NARROWING)).toHaveLength(4);
  });

  it('ANDs across keys and ORs inside one', () => {
    expect(narrowResults(results, n({ authorIds: ['u-priya'] })).map((r) => r.metadata.recordId)).toEqual(['a', 'd']);
    expect(narrowResults(results, n({ authorIds: ['u-priya'], sources: ['GMAIL'] })).map((r) => r.metadata.recordId)).toEqual(['d']);
    expect(narrowResults(results, n({ sources: ['JIRA', 'GMAIL'] })).map((r) => r.metadata.recordId)).toEqual(['b', 'd']);
    expect(narrowResults(results, n({ modifierIds: ['u-arjun'] })).map((r) => r.metadata.recordId)).toEqual(['a']);
  });

  it('a result with no author never matches an Author filter', () => {
    expect(narrowResults(results, n({ authorIds: ['u-priya', 'u-arjun'] })).map((r) => r.metadata.recordId)).not.toContain('c');
  });

  it('skips one key so an option list can show what picking it would leave', () => {
    const both = n({ authorIds: ['u-arjun'], sources: ['GMAIL'] });
    expect(narrowResults(results, both)).toHaveLength(0);
    expect(narrowResults(results, both, 'authorIds').map((r) => r.metadata.recordId)).toEqual(['d']);
  });

  it('narrowResults over 50 x 3 filters under 2 ms', () => {
    const many = Array.from({ length: 50 }, (_, i) =>
      hit(`r${i}`, {
        author: i % 3 ? PRIYA : ARJUN,
        lastModifiedBy: i % 2 ? ARJUN : MEI,
        connector: i % 4 ? 'SHAREPOINT ONLINE' : 'JIRA',
        sourceCreatedAtTimestamp: at(2026, 9, 1 + (i % 28)),
        sourceLastModifiedTimestamp: at(2026, 10, 1 + (i % 28)),
      }),
    );
    const six = n({
      sources: ['SHAREPOINT ONLINE'],
      authorIds: ['u-priya'],
      modifierIds: ['u-arjun', 'u-mei'],
    });
    expect(narrowingCount(six)).toBe(3);
    for (let i = 0; i < 20; i++) narrowResults(many, six);
    const runs = 200;
    const t0 = performance.now();
    for (let i = 0; i < runs; i++) narrowResults(many, six);
    const perRun = (performance.now() - t0) / runs;
    expect(perRun).toBeLessThan(2);
  });
});

describe('narrowingCount and the reset on a new search', () => {
  it('counts one per key that is set', () => {
    expect(narrowingCount(EMPTY_NARROWING)).toBe(0);
    expect(narrowingCount(n({ authorIds: ['a', 'b'] }))).toBe(1);
    expect(narrowingCount(n({ authorIds: ['a'], sources: ['JIRA'] }))).toBe(2);
  });

  it('EMPTY_NARROWING cannot be changed by a caller, so a reset is always empty', () => {
    expect(Object.isFrozen(EMPTY_NARROWING)).toBe(true);
    expect(sameNarrowing(EMPTY_NARROWING, n({}))).toBe(true);
    expect(sameNarrowing(n({ authorIds: ['a', 'b'] }), n({ authorIds: ['b', 'a'] }))).toBe(true);
    expect(sameNarrowing(n({ authorIds: ['a'] }), n({ modifierIds: ['a'] }))).toBe(false);
  });
});

describe('peopleOn', () => {
  it('options only from fetched results', () => {
    const results = [hit('a', { author: PRIYA }), hit('b', { author: MEI }), hit('c', { author: PRIYA }), hit('d', { author: null })];
    const people = peopleOn(results, (m) => m.author, EMPTY_NARROWING, 'authorIds');
    expect(people.map((p) => p.person.id)).toEqual(['u-mei', 'u-priya']);
    // Arjun is on no fetched result, so he is not offered, whatever else the caller knows.
    expect(people.some((p) => p.person.id === ARJUN.id)).toBe(false);
    expect(peopleOn(results, (m) => m.lastModifiedBy, EMPTY_NARROWING, 'modifierIds')).toEqual([]);
  });

  it('orders the reader first, then by count, then by name', () => {
    const results = [hit('a', { author: ARJUN }), hit('b', { author: PRIYA }), hit('c', { author: PRIYA }), hit('d', { author: MEI })];
    expect(peopleOn(results, (m) => m.author, EMPTY_NARROWING, 'authorIds').map((p) => p.person.id)).toEqual(['u-mei', 'u-priya', 'u-arjun']);
  });
});

describe('hiddenForNoPerson', () => {
  it('counts only results the people filter alone hides for naming nobody', () => {
    const results = [hit('a', { author: PRIYA }), hit('b', { author: null }), hit('c', { author: null, connector: 'JIRA' }), hit('d', { author: ARJUN })];
    expect(hiddenForNoPerson(results, EMPTY_NARROWING)).toEqual([]);
    expect(hiddenForNoPerson(results, n({ authorIds: ['u-priya'] })).map((r) => r.metadata.recordId)).toEqual(['b', 'c']);
    expect(hiddenForNoPerson(results, n({ authorIds: ['u-priya'], sources: ['JIRA'] })).map((r) => r.metadata.recordId)).toEqual(['c']);
  });
});

describe('narrowingToSearchFields', () => {
  const base = { apps: [], kb: [] };
  const results = [hit('a', { author: PRIYA }), hit('u', { origin: 'UPLOAD', connector: 'KB', connectorId: undefined })];
  const fieldsOf = (...args: Parameters<typeof narrowingToSearchFields>) => {
    const out = narrowingToSearchFields(...args);
    if (!out) throw new Error('expected a request');
    return out.fields;
  };

  it('sends people by role, and no type or date field', () => {
    const out = fieldsOf(base, n({ authorIds: ['u-priya'], modifierIds: ['u-arjun'] }), results);
    expect(out.filters.people).toEqual([
      { roles: ['author'], ids: ['u-priya'] },
      { roles: ['editor'], ids: ['u-arjun'] },
    ]);
    expect(Object.keys(out)).toEqual(['filters']);
    expect(out.filters).not.toHaveProperty('types');
  });

  it('sends at most 20 people per clause, the server maximum', () => {
    const many = Array.from({ length: 25 }, (_, i) => `u-${i}`);
    const out = fieldsOf(base, n({ authorIds: many, modifierIds: many }), results);
    expect(MAX_PEOPLE_PER_CLAUSE).toBe(20);
    for (const clause of out.filters.people ?? []) expect(clause.ids).toHaveLength(20);
  });

  it('never sends an empty apps or kb list', () => {
    expect(fieldsOf(base, EMPTY_NARROWING, results).filters).not.toHaveProperty('apps');
    expect(fieldsOf(base, EMPTY_NARROWING, results).filters).not.toHaveProperty('kb');
    expect(fieldsOf(base, n({ sources: ['KB'] }), results).filters).not.toHaveProperty('apps');
  });

  it('a source becomes the apps that showed it when the search had no scope; an upload is narrowed in the browser', () => {
    expect(narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'] }), results)).toMatchObject({
      fields: { filters: { apps: ['sp-1'] } },
      sourcesInBrowser: false,
    });
    expect(narrowingToSearchFields(base, n({ sources: ['KB'] }), results)?.sourcesInBrowser).toBe(true);
    expect(narrowingToSearchFields(base, EMPTY_NARROWING, results)?.sourcesInBrowser).toBe(false);
  });

  // A project may reach an app only through some of its folders: a whole-app pick would lose those records.
  it("inside a project a source it lists only in part is narrowed in the browser, with the project's scope as it was", () => {
    const inProject = narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'], authorIds: ['u-priya'] }), results, []);
    expect(inProject?.sourcesInBrowser).toBe(true);
    expect(inProject?.fields.filters).not.toHaveProperty('apps');
    expect(inProject?.fields.filters.people).toEqual([{ roles: ['author'], ids: ['u-priya'] }]);
  });

  it('inside a project a source it lists whole is sent, and still narrowed in the browser for the project files', () => {
    const inProject = narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'] }), results, ['sp-1']);
    expect(inProject).toMatchObject({ fields: { filters: { apps: ['sp-1'] } }, sourcesInBrowser: true });
  });

  it('never widens the scope the search was asked with', () => {
    const sp1 = n({ sources: ['SHAREPOINT ONLINE'] });
    // Picked source inside the scope: only the intersection is sent.
    expect(fieldsOf({ apps: ['sp-1', 'sp-2'], kb: [] }, sp1, results).filters.apps).toEqual(['sp-1']);
    // Outside it: nothing can match, so no request at all.
    expect(narrowingToSearchFields({ apps: ['sp-2'], kb: [] }, sp1, results)).toBeNull();
    // Scoped by collection only: apps would add to that scope, so the scope is sent as it was and the source is
    // narrowed in the browser.
    const byKb = narrowingToSearchFields({ apps: [], kb: ['k-1'] }, sp1, results);
    expect(byKb?.fields.filters).toEqual({ kb: ['k-1'] });
    expect(byKb?.sourcesInBrowser).toBe(true);
  });

  it('keeps the people the search was asked with, and only narrows them', () => {
    const asked = { apps: [], kb: [], people: [{ roles: ['author' as const], ids: ['u-mei'] }] };
    const out = fieldsOf(asked, n({ authorIds: ['u-priya'] }), results);
    // A new clause is ANDed with the asked one.
    expect(out.filters.people).toEqual([
      { roles: ['author'], ids: ['u-mei'] },
      { roles: ['author'], ids: ['u-priya'] },
    ]);
  });
});
