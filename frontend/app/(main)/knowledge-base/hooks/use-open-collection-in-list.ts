import { useEffect } from 'react';
import { KnowledgeHubApi } from '../api';
import { useKnowledgeBaseStore } from '../store';
import { isKbCollectionsHubApp } from '../utils/all-records-transformer';
import { kbSessionToken } from '../utils/kb-session';
import type { Breadcrumb } from '../types';

/**
 * The sidebar list loads a page at a time, and what may be done in the open collection (share, upload, rename, move,
 * delete) is read from its row there. A collection opened by link can sit on a page not loaded yet, so its row is asked
 * for by id and added. A collection the server does not list for this person is not added.
 */
export function useOpenCollectionInList(trail: Breadcrumb[] | null | undefined, enabled: boolean): void {
  const openId = (enabled && trail?.find((crumb) => crumb.nodeType === 'app')?.id) || null;
  const missing = useKnowledgeBaseStore(
    (s) => openId !== null && !s.isLoadingFlatCollections && !s.appNodes.some((app) => app.id === openId),
  );

  useEffect(() => {
    if (!openId || !missing) return;
    let current = true;
    const stillSignedIn = kbSessionToken();
    KnowledgeHubApi.getNavigationNodes({
      connectorIds: openId,
      nodeTypes: 'app',
      origins: 'COLLECTION',
      flattened: false,
      include: 'counts',
      limit: 1,
    })
      .then(({ items }) => {
        if (!current || !stillSignedIn()) return;
        const row = items.find((item) => item.id === openId && isKbCollectionsHubApp(item));
        if (row) useKnowledgeBaseStore.getState().appendAppNodes([row]);
      })
      // The client has already said why; without the row no action is offered.
      .catch((error) => console.error('Could not look up the open collection:', error));
    return () => {
      current = false;
    };
  }, [openId, missing]);
}
