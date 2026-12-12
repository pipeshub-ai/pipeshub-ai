'use client';

import { createContext, useContext } from 'react';

/**
 * Someone other than the signed-in person whose knowledge hub a picker
 * browses, and the route that answers as them. `id` tells one viewer from
 * another (requests and caches are kept apart per viewer). Null, the default:
 * the signed-in person's own knowledge hub.
 */
export interface KnowledgeHubViewer {
  id: string;
  base: string;
  params: Record<string, string>;
}

/** Keep the value stable (memoised): the tree reloads when it changes. */
export const KnowledgeHubViewerContext = createContext<KnowledgeHubViewer | null>(null);

export function useKnowledgeHubViewer(): KnowledgeHubViewer | null {
  return useContext(KnowledgeHubViewerContext);
}

/** The knowledge hub's browse route for a viewer, and the query that names it. */
export function knowledgeHubBrowseRoute(viewer?: KnowledgeHubViewer | null): {
  base: string;
  params: Record<string, string>;
} {
  return viewer ? { base: viewer.base, params: viewer.params } : { base: '/api/v1/knowledgeBase', params: {} };
}
