import { expect } from 'chai';
import {
  appliedScopeOf,
  broughtWithQuestion,
  registerScopeFiltersView,
  storedScopeOf,
} from '../../../../src/modules/enterprise_search/utils/stored-scope';

const KB = '43a80a84-1cf0-468f-96ce-e38a9b49e686';
const RECORD = '56113669-53d5-452b-b8c8-4b9318580250';
const asSent = (filters: Record<string, unknown>) => filters;

describe("storedScopeOf: the view of a turn's filters", () => {
  // An edition may have registered its own view when it loaded; each test puts it back.
  let before: ReturnType<typeof registerScopeFiltersView>;
  beforeEach(() => {
    before = registerScopeFiltersView(asSent);
  });
  afterEach(() => registerScopeFiltersView(before));

  it('reads the filters as sent when no view is registered', () => {
    expect(
      storedScopeOf({ filters: { kb: [KB], recordsExact: [RECORD] } }),
    ).to.deep.equal({
      kb: [{ id: KB }],
      recordsExact: [{ id: RECORD }],
    });
  });

  it('stores what a registered view keeps, on the turn writers and the run admission alike', () => {
    registerScopeFiltersView((filters) => {
      const chosen = { ...filters };
      delete chosen.recordsExact;
      return chosen;
    });
    expect(
      storedScopeOf({ filters: { kb: [KB], recordsExact: [RECORD] } }),
    ).to.deep.equal({ kb: [{ id: KB }] });
    expect(
      appliedScopeOf({ filters: { recordsExact: [RECORD] } }),
    ).to.deep.equal({});
  });

  it('what a question brings: the sources named with @ and its files, not what only narrows the agent', () => {
    const applied = {
      apps: [{ id: 'app-1', mentioned: false }],
      kb: [{ id: KB, mentioned: true }],
      recordGroups: [{ id: 'folder-1', mentioned: true }],
      records: [{ id: RECORD, mentioned: true }, { id: 'rec-agent' }],
    } as never;
    expect(
      broughtWithQuestion({
        appliedFilters: applied,
        attachments: [{ recordId: 'upload-1' }, { recordId: RECORD }, null, {}],
      }),
    ).to.deep.equal([KB, 'folder-1', RECORD, 'upload-1']);
    // An API caller says no @: its records and folders count, its apps and collections do not.
    expect(
      broughtWithQuestion({ filters: { kb: [KB], records: [RECORD] } }),
    ).to.deep.equal([RECORD]);
    expect(broughtWithQuestion({ filters: {} })).to.deep.equal([]);
  });

  it('never applies the view to a scope the caller sent as appliedFilters', () => {
    registerScopeFiltersView(() => ({}));
    const applied = {
      kb: [{ id: KB, name: 'Policies', nodeType: 'kb', connector: 'KB' }],
    };
    expect(
      storedScopeOf({ appliedFilters: applied, filters: { kb: [KB] } }),
    ).to.equal(applied);
  });
});
