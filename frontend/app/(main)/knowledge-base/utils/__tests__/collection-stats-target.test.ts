import { describe, expect, it } from 'vitest';
import { collectionStatsTargetOf } from '../collection-stats-target';

const app = { id: 'conn-1', name: 'my-repo', nodeType: 'app', subType: 'Local Repository' };
const group = { id: 'rg-1', name: 'my-repo', nodeType: 'recordGroup' };
const folder = { id: 'f-1', name: 'base', nodeType: 'folder' };

describe('collectionStatsTargetOf', () => {
  it('is the app at its own root, whichever kind of app it is', () => {
    expect(collectionStatsTargetOf([app], null)).toEqual({ id: 'conn-1', name: 'my-repo' });
  });

  it('stays the app below its record group and folders, never the record group', () => {
    expect(collectionStatsTargetOf([app, group, folder], 'rg-1')).toEqual({ id: 'conn-1', name: 'my-repo' });
  });

  it('uses the collection id when the trail names no app', () => {
    expect(collectionStatsTargetOf([{ id: 'kb-1', name: 'Docs', nodeType: 'kb' }], 'kb-1')).toEqual({ id: 'kb-1', name: 'Docs' });
    expect(collectionStatsTargetOf(undefined, 'kb-1', 'Docs')).toEqual({ id: 'kb-1', name: 'Docs' });
    expect(collectionStatsTargetOf([], 'kb-1')).toEqual({ id: 'kb-1', name: 'Collection' });
  });

  it('is nothing when there is neither an app nor a collection id', () => {
    expect(collectionStatsTargetOf([folder], null)).toBeNull();
    expect(collectionStatsTargetOf(null, null)).toBeNull();
  });
});
