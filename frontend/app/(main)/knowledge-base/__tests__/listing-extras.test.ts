import { describe, expect, it, vi } from 'vitest';

import { parseAllRecordsParams, parseCollectionsParams, serializeAllRecordsParams } from '../url-params';
import { buildAllRecordsFilterParams, buildFilterParams } from '../utils';
import { extrasKey, parseExtras, pickExtras, usableExtraKeys } from '../listing-extras';

// An edition that registers extras, and (as a careless one would) some names the listing itself uses.
const KEYS = ['groupIds', 'groupMode', 'limit', 'q', 'include', 'cursor', 'nodeTypes', 'sortBy', 'bad name'];

const SORT = { field: 'updatedAt', order: 'desc' } as const;
const PAGE = { cursor: null, limit: 50 } as never;

describe('T-B3-BAG: the extra parameters an edition registers', () => {
  it('never accept a name the listing uses itself, or a malformed one (R2-1)', () => {
    expect(usableExtraKeys(KEYS)).toEqual(['groupIds', 'groupMode']);
    expect(usableExtraKeys()).toEqual([]);
  });

  it('round-trip through the URL: read for registered names only, written back, filter cleared by a new filter', () => {
    const sp = new URLSearchParams('view=all-records&groupIds=a,b&groupMode=direct&other=zz&limit=20&q=hello&include=none');
    const parsed = parseAllRecordsParams(sp, KEYS);
    expect(parsed.filter.extra).toEqual({ groupIds: 'a,b', groupMode: 'direct' });
    // The listing's own names in the URL keep their own meaning.
    expect(parsed.limit).toBe(20);
    const written = serializeAllRecordsParams(parsed.filter, parsed.sort, { cursor: null, limit: 50 }, '', KEYS);
    expect(written).toEqual({ groupIds: 'a,b', groupMode: 'direct' });
  });

  it('collections mode keeps none of them', () => {
    expect(parseCollectionsParams(new URLSearchParams('groupIds=a')).filter).toEqual({});
  });

  it('are written with the keys in use: parameters not in use leave the URL', () => {
    const filter = { extra: { groupIds: 'a' } };
    expect(serializeAllRecordsParams(filter, SORT, PAGE, '', [])).toEqual({});
    expect(serializeAllRecordsParams(filter, SORT, PAGE, '')).toEqual({});
    expect(parseAllRecordsParams(new URLSearchParams('groupIds=a'), []).filter).toEqual({});
    expect(parseAllRecordsParams(new URLSearchParams('groupIds=a')).filter).toEqual({});
  });

  it('cannot override a built-in request parameter, nor inject one that is not set (leaking control)', () => {
    const crafted = { groupIds: 'a', limit: '100000', include: 'secrets', cursor: 'forged', q: 'x', nodeTypes: 'app', sortBy: 'x' };
    const params = buildAllRecordsFilterParams({ extra: crafted }, SORT, PAGE, KEYS);
    expect(params.limit).toBe(50);
    expect(params.include).toBe('counts,permissions,breadcrumbs,availableFilters');
    expect(params.cursor).toBeUndefined();
    expect(params.q).toBeUndefined();
    expect(params.nodeTypes).toBeUndefined();
    expect(params.sortBy).toBe('updatedAt');
    expect((params as Record<string, unknown>).groupIds).toBe('a');
    // The control: without the allow-list the crafted bag would have gone straight into the request.
    expect(Object.keys(crafted).filter((k) => k !== 'groupIds' && (params as Record<string, unknown>)[k] === (crafted as Record<string, string>)[k])).toEqual([]);
    const coll = buildFilterParams({ extra: crafted }, SORT, { cursor: null, limit: 50 }, KEYS);
    expect(coll.limit).toBe(50);
    expect(coll.cursor).toBeUndefined();
  });

  it('a crafted URL carrying built-in names reaches the request as nothing but the built-ins it already was', () => {
    const parsed = parseAllRecordsParams(new URLSearchParams('limit=7&include=x&cursor=c&q=hello&groupIds=a'), KEYS);
    expect(parsed.filter.extra).toEqual({ groupIds: 'a' });
    expect(parsed.cursor).toBe('c');
    expect(parsed.limit).toBe(7);
  });

  it('drops empty, non-string and over-long values', () => {
    expect(pickExtras({ groupIds: '', groupMode: 5 }, KEYS)).toBeUndefined();
    expect(pickExtras({ groupIds: 'x'.repeat(1001) }, KEYS)).toBeUndefined();
    expect(pickExtras(null, KEYS)).toBeUndefined();
    expect(parseExtras(new URLSearchParams('groupIds='), KEYS)).toBeUndefined();
  });

  it('count as an active filter, and have a stable key', () => {
    expect(extrasKey({ groupMode: 'direct', groupIds: 'a' })).toBe(extrasKey({ groupIds: 'a', groupMode: 'direct' }));
    expect(extrasKey({})).toBe('');
  });

  it('never give one key to two different bags', () => {
    expect(extrasKey({ groupIds: 'a&groupMode=b' })).not.toBe(extrasKey({ groupIds: 'a', groupMode: 'b' }));
    expect(extrasKey({ groupIds: 'a', groupMode: 'b' })).toBe(extrasKey({ groupMode: 'b', groupIds: 'a' }));
    expect(extrasKey({ a: '', b: 5 })).toBe('');
  });
});
