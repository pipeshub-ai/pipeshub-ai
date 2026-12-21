import { describe, expect, it } from 'vitest';
import {
  MAX_AUTHOR_IDS,
  authorIdsOverCap,
  modifierIdsOverCap,
  parseAllRecordsParams,
  parseCollectionsParams,
  serializeAllRecordsParams,
  serializeCollectionsParams,
} from '../url-params';
import { buildAllRecordsFilterParams, buildFilterParams, hasKnowledgeHubFlatteningFilters } from '../utils';

const PAGE = { cursor: null, limit: 50 };

describe('authorIds in the URL and the listing request', () => {
  it('authorIds round-trips URL and buildFilterParams (All records)', () => {
    const url = new URLSearchParams(
      serializeAllRecordsParams({ authorIds: ['u-priya', 'u-arjun'] }, { field: 'name', order: 'asc' }, PAGE, ''),
    );
    expect(url.get('authorIds')).toBe('u-priya,u-arjun');

    const { filter } = parseAllRecordsParams(url);
    expect(filter.authorIds).toEqual(['u-priya', 'u-arjun']);

    const params = buildAllRecordsFilterParams(filter, { field: 'name', order: 'asc' }, {
      ...PAGE,
      totalItems: 0,
      startIndex: 0,
      endIndex: 0,
      hasNext: false,
      hasPrev: false,
      nextCursor: null,
      prevCursor: null,
    });
    expect(params.authorIds).toBe('u-priya,u-arjun');
  });

  it('Collections keep no author filter: not written to the URL, not read from a link, not sent', () => {
    const url = new URLSearchParams(
      serializeCollectionsParams({ authorIds: ['u-priya'], recordTypes: ['FILE'] }, { field: 'name', order: 'asc' }, PAGE, ''),
    );
    expect(url.has('authorIds')).toBe(false);
    expect(url.get('recordTypes')).toBe('FILE');
    const { filter } = parseCollectionsParams(new URLSearchParams('authorIds=u-priya&recordTypes=FILE'));
    expect(filter.authorIds).toBeUndefined();
    expect(filter.recordTypes).toEqual(['FILE']);
    expect(buildFilterParams({ authorIds: ['u-priya'] }, { field: 'name', order: 'asc' }, PAGE).authorIds).toBeUndefined();
  });

  it('sends no authorIds when none is chosen', () => {
    expect(new URLSearchParams(serializeAllRecordsParams({}, { field: 'name', order: 'asc' }, PAGE, '')).has('authorIds')).toBe(false);
    expect(buildFilterParams({}, { field: 'name', order: 'asc' }, PAGE).authorIds).toBeUndefined();
    expect(parseAllRecordsParams(new URLSearchParams('authorIds=')).filter.authorIds).toBeUndefined();
  });

  it('drops empty and repeated ids and keeps at most the 20 the listing accepts', () => {
    const many = Array.from({ length: 30 }, (_, i) => `u-${i}`);
    const url = new URLSearchParams({ authorIds: [' u-0 ', '', 'u-0', ...many].join(',') });
    const { filter } = parseAllRecordsParams(url);
    expect(filter.authorIds).toHaveLength(MAX_AUTHOR_IDS);
    expect(filter.authorIds?.[0]).toBe('u-0');
    expect(new Set(filter.authorIds).size).toBe(MAX_AUTHOR_IDS);
  });

  it('an author filter lists records, not collection folders', () => {
    expect(hasKnowledgeHubFlatteningFilters({ authorIds: ['u-priya'] })).toBe(true);
    expect(hasKnowledgeHubFlatteningFilters({ authorIds: [] })).toBe(false);
  });
});

describe('authorIds from a pasted link (fix round 1)', () => {
  it('F3: drops ids the listing would refuse, so a pasted link cannot fail the listing', () => {
    expect(parseAllRecordsParams(new URLSearchParams('authorIds=a%20b')).filter.authorIds).toBeUndefined();
    expect(parseAllRecordsParams(new URLSearchParams('authorIds=%3Cx%3E')).filter.authorIds).toBeUndefined();
    expect(parseAllRecordsParams(new URLSearchParams('authorIds=<x>')).filter.authorIds).toBeUndefined();
    expect(
      parseAllRecordsParams(new URLSearchParams('authorIds=a%20b,%25%25,-lead,u-priya,people/7,p:12.a_b')).filter.authorIds,
    ).toEqual(['u-priya', 'p:12.a_b']);
    expect(parseAllRecordsParams(new URLSearchParams(`authorIds=${'a'.repeat(257)}`)).filter.authorIds).toBeUndefined();
    expect(parseAllRecordsParams(new URLSearchParams(`authorIds=${'a'.repeat(256)}`)).filter.authorIds).toEqual(['a'.repeat(256)]);
  });

  it('F4: authorIdsOverCap counts distinct well-formed ids only', () => {
    const ids = (n: number) => Array.from({ length: n }, (_, i) => `u-${i}`).join(',');
    expect(authorIdsOverCap(ids(MAX_AUTHOR_IDS + 1))).toBe(true);
    expect(authorIdsOverCap(ids(MAX_AUTHOR_IDS))).toBe(false);
    expect(authorIdsOverCap(`${ids(MAX_AUTHOR_IDS)},u-0,a%20b,<x>`)).toBe(false);
    expect(authorIdsOverCap(null)).toBe(false);
  });
});

describe('modifierIds in the URL and the listing request', () => {
  const PAGER = { ...PAGE, totalItems: 0, startIndex: 0, endIndex: 0, hasNext: false, hasPrev: false, nextCursor: null, prevCursor: null };

  it('round-trips URL and request params (All records), beside authorIds', () => {
    const url = new URLSearchParams(
      serializeAllRecordsParams(
        { authorIds: ['u-a'], modifierIds: ['u-priya', 'u-arjun'] },
        { field: 'name', order: 'asc' },
        PAGE,
        '',
      ),
    );
    expect(url.get('modifierIds')).toBe('u-priya,u-arjun');
    expect(url.get('authorIds')).toBe('u-a');

    const { filter } = parseAllRecordsParams(url);
    expect(filter.modifierIds).toEqual(['u-priya', 'u-arjun']);
    const params = buildAllRecordsFilterParams(filter, { field: 'name', order: 'asc' }, PAGER);
    expect(params.modifierIds).toBe('u-priya,u-arjun');
    expect(params.authorIds).toBe('u-a');
  });

  it('Collections keep none: not written, not read, not sent', () => {
    const url = new URLSearchParams(
      serializeCollectionsParams({ modifierIds: ['u-priya'], recordTypes: ['FILE'] }, { field: 'name', order: 'asc' }, PAGE, ''),
    );
    expect(url.has('modifierIds')).toBe(false);
    expect(parseCollectionsParams(new URLSearchParams('modifierIds=u-priya&recordTypes=FILE')).filter.modifierIds).toBeUndefined();
    expect(buildFilterParams({ modifierIds: ['u-priya'] }, { field: 'name', order: 'asc' }, PAGE).modifierIds).toBeUndefined();
  });

  it('sends nothing when none is chosen', () => {
    expect(new URLSearchParams(serializeAllRecordsParams({}, { field: 'name', order: 'asc' }, PAGE, '')).has('modifierIds')).toBe(false);
    expect(parseAllRecordsParams(new URLSearchParams('modifierIds=')).filter.modifierIds).toBeUndefined();
  });

  it('drops malformed, empty and repeated ids and keeps at most the cap', () => {
    const many = Array.from({ length: 30 }, (_, i) => `u-${i}`);
    const { filter } = parseAllRecordsParams(new URLSearchParams({ modifierIds: [' u-0 ', '', 'a b', 'u-0', ...many].join(',') }));
    expect(filter.modifierIds).toHaveLength(MAX_AUTHOR_IDS);
    expect(new Set(filter.modifierIds).size).toBe(MAX_AUTHOR_IDS);
    expect(modifierIdsOverCap(many.join(','))).toBe(true);
    expect(modifierIdsOverCap(many.slice(0, 20).join(',') + ',u-0')).toBe(false);
  });

  it('a last-editor filter lists records, not collection folders', () => {
    expect(hasKnowledgeHubFlatteningFilters({ modifierIds: ['u-priya'] })).toBe(true);
    expect(hasKnowledgeHubFlatteningFilters({ modifierIds: [] })).toBe(false);
  });
});
