'use client';

import { createContext, useContext } from 'react';

/**
 * Whose knowledge hub a picker browses: null for the signed-in person's own,
 * or a service account's id while an administrator picks what one of that
 * account's tokens may see. Only the service token panel sets it.
 */
export const KnowledgeHubViewerContext = createContext<string | null>(null);

export function useKnowledgeHubViewer(): string | null {
  return useContext(KnowledgeHubViewerContext);
}

/**
 * The knowledge hub's browse route for a viewer, and the query that names the
 * viewer. A service account's view is answered by the service token routes,
 * which are for administrators only.
 */
export function knowledgeHubBrowseRoute(asServiceAccount?: string | null): {
  base: string;
  params: { serviceAccountId?: string };
} {
  return asServiceAccount
    ? { base: '/api/v1/service-tokens', params: { serviceAccountId: asServiceAccount } }
    : { base: '/api/v1/knowledgeBase', params: {} };
}
