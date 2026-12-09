import { useChatStore } from '@/chat/store';
import type { AppliedFilterNode, AppliedFilters, ChatKnowledgeFilters, CollectionMeta } from '@/chat/types';
import { bucketFor, SELECTION_KEYS } from '@/chat/utils/tree-selection';

const BUCKETS = SELECTION_KEYS;

// Older chats stored one app for all collections; it no longer exists, and
// sending its id would search nothing.
const LEGACY_COLLECTIONS_APP_PREFIX = 'knowledgeBase_';

// Someone a chat was shared with gets a node they cannot read as
// `{ redacted, reason, name }`, with no id: there is nothing to select again.
const hasId = (node: AppliedFilterNode | null | undefined): node is AppliedFilterNode =>
  typeof node?.id === 'string' && node.id !== '';

// A source the question named with @ scoped that question only: it was never part of the chat's selection.
const selected = (nodes: AppliedFilterNode[]): AppliedFilterNode[] => nodes.filter((node) => node.mentioned !== true);

function restorable(applied: AppliedFilters): AppliedFilters {
  const kept = { ...applied };
  for (const bucket of BUCKETS) {
    const nodes = applied[bucket];
    if (nodes) kept[bucket] = selected(nodes.filter(hasId));
  }
  return {
    ...kept,
    apps: (kept.apps ?? []).filter((node) => !node.id.startsWith(LEGACY_COLLECTIONS_APP_PREFIX)),
    kb: kept.kb ?? [],
  };
}

/**
 * The selection a stored message carried, as chat filters. Collections that an
 * older message stored under `kb` come back under `apps`, where they are sent now.
 */
export function filtersFromAppliedFilters(applied: AppliedFilters): ChatKnowledgeFilters {
  const kept = restorable(applied);
  const ids = (bucket: (typeof BUCKETS)[number]) => (kept[bucket] ?? []).map((node) => node.id);
  return {
    apps: [...new Set([...ids('apps'), ...ids('kb')])],
    kb: [],
    recordGroups: ids('recordGroups'),
    records: ids('records'),
    ...(ids('recordsExact').length ? { recordsExact: ids('recordsExact') } : {}),
  };
}

/**
 * Put a stored message's selection back in the composer, with the names its
 * pills need. A saved-agent or project chat narrows its own apps and
 * collections, which it keeps apart.
 */
export function restoreAppliedFilters(
  applied: AppliedFilters | null | undefined,
  forAgentChat: boolean,
  projectId?: string | null
): void {
  const store = useChatStore.getState();
  if (applied == null) {
    // The question carried no scope (an API caller that sent no filters): the agent's own sources.
    if (forAgentChat) store.setAgentKnowledgeScope(null);
    return;
  }
  const kept = restorable(applied);
  // A node the viewer cannot read (no id) still counts: the chat was narrowed, only not to anything they can see.
  const narrowed = BUCKETS.some((bucket) => (applied[bucket] ?? []).some((node) => node?.mentioned !== true));
  if (forAgentChat && !narrowed) {
    // Every list empty. Questions sent through the API without filters were stored this way before
    // a missing scope was stored as none, so an agent chat reopens on the agent's own sources. The
    // cost: a chat in which someone switched every source off reopens with them on again.
    store.setAgentKnowledgeScope(null);
    return;
  }
  if (forAgentChat || projectId) {
    const ids = (bucket: (typeof BUCKETS)[number]) => (kept[bucket] ?? []).map((node) => node.id);
    const scope: ChatKnowledgeFilters = {
      apps: ids('apps'),
      kb: ids('kb'),
      ...(ids('recordGroups').length ? { recordGroups: ids('recordGroups') } : {}),
      ...(ids('records').length ? { records: ids('records') } : {}),
      ...(ids('recordsExact').length ? { recordsExact: ids('recordsExact') } : {}),
    };
    if (forAgentChat) store.setAgentKnowledgeScope(scope);
    else if (projectId) store.restoreProjectKnowledgeScope(projectId, scope);
  } else {
    store.setFilters(filtersFromAppliedFilters(kept));
  }
  const names: Record<string, string> = {};
  const meta: Record<string, CollectionMeta> = {};
  for (const bucket of BUCKETS) {
    for (const node of kept[bucket] ?? []) {
      // A scope an API caller sent is stored by id alone; the pill then looks its name up.
      if (!node.name) continue;
      names[node.id] = node.name;
      // Where it sits in the tree is not stored with a message; keep it when this session knows it.
      const ancestorIds = store.collectionMetaCache[node.id]?.ancestorIds;
      meta[node.id] = {
        name: node.name,
        nodeType: node.nodeType,
        connector: node.connector,
        ...(node.extension ? { extension: node.extension } : {}),
        ...(node.mimeType ? { mimeType: node.mimeType } : {}),
        ...(ancestorIds ? { ancestorIds } : {}),
      };
    }
  }
  store.setCollectionNamesCache(names);
  store.setCollectionMetaCache(meta);
}

/** A list of nodes as stored filters, each under the key its type is sent with. */
export function appliedFiltersFromNodes(nodes: AppliedFilterNode[]): AppliedFilters {
  const applied = { apps: [], kb: [], recordGroups: [], records: [] } satisfies AppliedFilters as Required<
    Pick<AppliedFilters, 'apps' | 'kb' | 'recordGroups' | 'records'>
  >;
  for (const node of nodes) applied[bucketFor(node.nodeType)].push(node);
  return applied;
}
