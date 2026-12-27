import type { Breadcrumb } from '../types';

export interface AuthorScopeInput {
  /** Collections view or All records. */
  isCollectionsMode: boolean;
  /** The open node's breadcrumb trail, from the listing. */
  breadcrumbs?: readonly Breadcrumb[] | null;
  /** The collections (top-level nodes) the sidebar holds; a collection is an app. */
  collectionIds?: readonly string[];
  /** The open collection's id from the URL, when the trail has not arrived yet. */
  urlKbId?: string | null;
  /** The open node from the URL (All records). */
  urlNodeType?: string | null;
  urlNodeId?: string | null;
  /** The sources chosen in the Connector filter (All records). */
  connectorIds?: readonly string[];
}

/**
 * The apps or collections the Author filter looks for people in: the source of the node being viewed, else the
 * sources the Connector filter chose, else none (every source the caller can read). Ids only narrow the lookup on the
 * server, which never widens it past what the caller can read.
 */
export function authorScopeConnectorIds(input: AuthorScopeInput): string[] | undefined {
  const crumbs = input.breadcrumbs ?? [];
  if (input.isCollectionsMode) {
    const roots = new Set(input.collectionIds ?? []);
    // A collection is an app in the Knowledge Hub, so its trail entry and URL may name it as one.
    const root = crumbs.find((crumb) => roots.has(crumb.id) || crumb.nodeType === 'kb' || crumb.nodeType === 'app');
    const fromUrl = input.urlNodeType === 'app' ? input.urlNodeId : null;
    const id = root?.id ?? input.urlKbId ?? fromUrl ?? undefined;
    return id ? [id] : undefined;
  }
  if (input.urlNodeType === 'app' && input.urlNodeId) return [input.urlNodeId];
  const app = crumbs.find((crumb) => crumb.nodeType === 'app');
  if (input.urlNodeId && app) return [app.id];
  const chosen = (input.connectorIds ?? []).filter(Boolean);
  return chosen.length > 0 ? [...chosen] : undefined;
}
