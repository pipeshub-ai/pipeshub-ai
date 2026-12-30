import { describe, expect, it } from 'vitest';
import { useListingExtraKeys, useExtraListingChips, interpretExtraListing } from '../hooks/use-extra-listing-chips';
import { renderHook } from '@testing-library/react';
import { parseAllRecordsParams, serializeAllRecordsParams, parseCollectionsParams } from '../url-params';
import { buildAllRecordsFilterParams, buildFilterParams } from '../utils';

/**
 * T-B3-BAG, shared half. An edition that registers no extra parameters behaves exactly as before: nothing the URL or a
 * filter carries beyond the listing's own parameters is read, written or sent. (Editions that register some are tested
 * with their own registrations; see listing-extras.test.ts for the rules every registration lives under.)
 */
describe('with no extra parameters registered', () => {
  it('registers none, adds no chip and has nothing to say about a listing', () => {
    expect(renderHook(() => useListingExtraKeys()).result.current).toEqual({ keys: [], known: true });
    expect(renderHook(() => useExtraListingChips({ bag: {}, setBag: () => {} })).result.current).toBeNull();
    expect(interpretExtraListing({ error: { statusCode: 400 }, bag: { groupIds: 'a' } })).toBeNull();
  });

  it('reads none from the URL', () => {
    const sp = new URLSearchParams('view=all-records&groupIds=a&anything=b&limit=20&include=none');
    const parsed = parseAllRecordsParams(sp);
    expect(parsed.filter).toEqual({});
    expect(parsed.limit).toBe(20);
    expect(parseCollectionsParams(sp).filter).toEqual({});
  });

  it('writes none to the URL, whatever a filter holds', () => {
    const filter = { authorIds: ['u1'], extra: { groupIds: 'a', anything: 'b' } };
    const params = serializeAllRecordsParams(filter, { field: 'updatedAt', order: 'desc' }, { cursor: null, limit: 50 }, '');
    expect(params).toEqual({ authorIds: 'u1' });
  });

  it('sends none, in either request builder', () => {
    const all = buildAllRecordsFilterParams(
      { extra: { groupIds: 'a', anything: 'b' }, authorIds: ['u1'] },
      { field: 'updatedAt', order: 'desc' },
      { cursor: null, limit: 50 } as never,
    );
    expect(all).toEqual({
      limit: 50,
      include: 'counts,permissions,breadcrumbs,availableFilters',
      authorIds: 'u1',
      sortBy: 'updatedAt',
      sortOrder: 'desc',
    });
    const coll = buildFilterParams({ extra: { groupIds: 'a' } }, { field: 'updatedAt', order: 'desc' }, { cursor: null, limit: 50 });
    expect(coll).not.toHaveProperty('groupIds');
  });
});
