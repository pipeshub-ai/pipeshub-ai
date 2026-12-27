import type { Breadcrumb } from '../types';

export interface CollectionStatsTarget {
  id: string;
  name: string;
}

/**
 * What the Analytics (indexing stats) button reports on: the app the open node
 * hangs under, which is a collection or a connector. Stats are kept per app, so
 * the trail's first `app` crumb is the answer at the app's root, in a folder of
 * it, and before the sidebar has said which apps are collections.
 *
 * `selectedKbId` only stands in for a trail that names no app (a collection
 * opened from the URL's `kbId` alone): it is the collection-scoped id the page
 * uploads and renames with, and inside a connector it is the record group.
 */
export function collectionStatsTargetOf(
  breadcrumbs: Breadcrumb[] | null | undefined,
  selectedKbId: string | null,
  currentName?: string | null,
): CollectionStatsTarget | null {
  const crumbs = breadcrumbs ?? [];
  const app = crumbs.find((crumb) => crumb.nodeType === 'app');
  if (app) return { id: app.id, name: app.name };
  if (!selectedKbId) return null;
  const root = crumbs.find((crumb) => crumb.id === selectedKbId || crumb.nodeType === 'kb');
  return { id: selectedKbId, name: root?.name ?? currentName ?? 'Collection' };
}
