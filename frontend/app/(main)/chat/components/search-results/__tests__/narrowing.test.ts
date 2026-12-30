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

  // What a project lists: one SharePoint folder (from an app it does not list whole), a Jira app, a Collection folder.
  const project = (apps: string[] = [], records: string[] = ['f-sp'], kinds: Record<string, string> = {}) => ({
    connectors: [
      { id: 'jira-1', label: 'Jira', connectorKind: 'Jira' },
      ...records.map((id) => ({ id, label: id, connectorKind: kinds[id] ?? 'SharePoint Online', nodeType: 'folder' })),
    ],
    knowledgeCollectionRows: [{ id: 'f-kb', name: 'Specs', sourceType: 'KB', nodeType: 'folder' }],
    knowledgeDefaults: { apps, kb: [], records: [...records, 'f-kb'] },
  });

  // Cursor review: a source the project reaches through a folder was refetched for the whole project at 50 results.
  it("inside a project a source it lists only in part is sent as the project's folders of that source", () => {
    const inProject = narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'], authorIds: ['u-priya'] }), results, project(['jira-1']));
    expect(inProject?.sourcesInBrowser).toBe(true);
    expect(inProject?.fields.filters).toEqual({ records: ['f-sp'], people: [{ roles: ['author'], ids: ['u-priya'] }] });
  });

  it('inside a project a source it lists whole is sent as that app, and still narrowed in the browser for the project files', () => {
    const inProject = narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'] }), results, project(['sp-1'], []));
    expect(inProject).toMatchObject({ fields: { filters: { apps: ['sp-1'] } }, sourcesInBrowser: true });
  });

  it("inside a project an app listed whole and another reached by a folder are both sent, and never another source's", () => {
    const two = [...results, hit('b', { connectorId: 'sp-2' })];
    const out = narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'] }), two, project(['sp-1', 'jira-1'], ['f-sp', 'f-jira'], { 'f-jira': 'Jira' }));
    expect(out?.fields.filters).toEqual({ apps: ['sp-1'], records: ['f-sp'] });
  });

  it('inside a project only the same connector type is sent: a longer name is another source, Personal Data Center is Data Center', () => {
    const jira = [hit('j', { connector: 'JIRA', connectorId: 'jira-2' })];
    const jiraOut = narrowingToSearchFields(base, n({ sources: ['JIRA'] }), jira, project([], ['f-jira', 'f-jdc'], { 'f-jira': 'Jira', 'f-jdc': 'Jira Data Center' }));
    expect(jiraOut?.fields.filters).toEqual({ records: ['f-jira'] });
    const cdc = [hit('c', { connector: 'CONFLUENCE DATA CENTER', connectorId: 'cdc-1' })];
    const cdcOut = narrowingToSearchFields(base, n({ sources: ['CONFLUENCE DATA CENTER'] }), cdc,
      project([], ['f-cdc', 'f-conf'], { 'f-cdc': 'Confluence Data Center Personal', 'f-conf': 'Confluence' }));
    expect(cdcOut?.fields.filters).toEqual({ records: ['f-cdc'] });
  });

  it('inside a project a node of no known type is never sent; a source that may come through it keeps the scope as it was', () => {
    const typedAndUntyped = project(['sp-9'], ['f-sp', 'f-unknown'], { 'f-unknown': '' });
    typedAndUntyped.connectors.push({ id: 'sp-9', label: 'SP', connectorKind: 'SharePoint Online' });
    // Reached through a folder, and the untyped one could be it.
    expect(narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'] }), results, typedAndUntyped)?.fields.filters).toEqual({});
    // Reached through an app listed whole: the untyped node does not matter and is not sent.
    const whole = [hit('w', { connectorId: 'sp-9' })];
    expect(narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'] }), whole, typedAndUntyped)?.fields.filters)
      .toEqual({ apps: ['sp-9'], records: ['f-sp'] });
  });

  it('inside a project every app of the source it lists whole is sent, not only those on the first page', () => {
    const scope = project(['sp-1', 'sp-2', 'jira-1'], []);
    scope.connectors.push({ id: 'sp-1', label: 'SP', connectorKind: 'SharePoint Online' }, { id: 'sp-2', label: 'SP 2', connectorKind: 'SharePoint Online' });
    expect(narrowingToSearchFields(base, n({ sources: ['SHAREPOINT ONLINE'] }), results, scope)?.fields.filters).toEqual({ apps: ['sp-1', 'sp-2'] });
  });

  it('inside a project the sources the search ran with bound what is sent', () => {
    const picked = { apps: ['jira-1'], kb: ['k-1'], records: ['f-sp'] };
    expect(narrowingToSearchFields(picked, n({ sources: ['SHAREPOINT ONLINE'] }), results, project(['sp-1']))?.fields.filters).toEqual({ records: ['f-sp'] });
    // The search left the folder out: nothing it ran with reaches the source, so its own scope is sent as it was.
    expect(narrowingToSearchFields({ apps: ['jira-1'], kb: [] }, n({ sources: ['SHAREPOINT ONLINE'] }), results, project())?.fields.filters).toEqual({ apps: ['jira-1'] });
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
