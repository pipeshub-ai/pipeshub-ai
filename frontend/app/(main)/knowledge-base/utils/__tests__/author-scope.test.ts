import { describe, expect, it } from 'vitest';
import { authorScopeConnectorIds } from '../author-scope';

describe('authorScopeConnectorIds', () => {
  it('Collections: the open collection from the trail, else from the URL, else none', () => {
    const crumbs = [
      { id: 'kb-1', name: 'Team', nodeType: 'folder' },
      { id: 'f-1', name: 'Docs', nodeType: 'folder' },
    ];
    expect(authorScopeConnectorIds({ isCollectionsMode: true, breadcrumbs: crumbs, collectionIds: ['kb-1'] })).toEqual(['kb-1']);
    expect(authorScopeConnectorIds({ isCollectionsMode: true, breadcrumbs: [{ id: 'kb-2', name: 'X', nodeType: 'kb' }] })).toEqual(['kb-2']);
    expect(authorScopeConnectorIds({ isCollectionsMode: true, urlKbId: 'kb-3' })).toEqual(['kb-3']);
    expect(
      authorScopeConnectorIds({ isCollectionsMode: true, breadcrumbs: [{ id: 'kb-4', name: 'Legal', nodeType: 'app' }] }),
    ).toEqual(['kb-4']);
    expect(authorScopeConnectorIds({ isCollectionsMode: true, urlNodeType: 'app', urlNodeId: 'kb-5' })).toEqual(['kb-5']);
    expect(authorScopeConnectorIds({ isCollectionsMode: true, urlNodeType: 'folder', urlNodeId: 'f-1' })).toBeUndefined();
    expect(authorScopeConnectorIds({ isCollectionsMode: true })).toBeUndefined();
  });

  it('All records: the open app, else the app above the open node, else the chosen connectors, else none', () => {
    expect(authorScopeConnectorIds({ isCollectionsMode: false, urlNodeType: 'app', urlNodeId: 'app-1' })).toEqual(['app-1']);
    expect(
      authorScopeConnectorIds({
        isCollectionsMode: false,
        urlNodeType: 'folder',
        urlNodeId: 'f-9',
        breadcrumbs: [{ id: 'app-2', name: 'Drive', nodeType: 'app' }, { id: 'f-9', name: 'F', nodeType: 'folder' }],
      }),
    ).toEqual(['app-2']);
    expect(authorScopeConnectorIds({ isCollectionsMode: false, connectorIds: ['app-3', ''] })).toEqual(['app-3']);
    expect(authorScopeConnectorIds({ isCollectionsMode: false })).toBeUndefined();
  });
});
