import { KnowledgeHubApi } from '@/app/(main)/knowledge-base/api';
import type { NodeType } from '@/app/(main)/knowledge-base/types';
import { useChatStore } from '@/chat/store';
import { isHiddenSource } from '@/chat/project-types';
import { getCurrentUserId } from '@/chat/utils/current-user-id';
import { SELECTION_KEYS } from '@/chat/utils/tree-selection';
import { isGoneError } from '@/lib/api/api-error';
import { getOrgIdFromToken } from '@/lib/utils/jwt';

type SelectionKey = (typeof SELECTION_KEYS)[number];

const CHECKS_AT_ONCE = 20;
/** A question waits this long for the checks; after it, it goes with what is known. */
const MAX_WAIT_MS = 5000;

const LOOKUP_TYPE: Record<SelectionKey, NodeType> = {
  apps: 'app',
  kb: 'app',
  recordGroups: 'recordGroup',
  records: 'record',
  recordsExact: 'record',
};

const running = new Set<Promise<void>>();

/** Who a check is made for: an answer that comes after another sign-in says nothing about that one. */
const askerNow = (): string => `${getOrgIdFromToken() ?? ''}|${getCurrentUserId() ?? ''}`;

const atMost = (checks: Promise<unknown>): Promise<void> => {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const limit = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, MAX_WAIT_MS);
  });
  return Promise.race([checks, limit]).then(() => clearTimeout(timer));
};

async function checkOne(id: string, nodeType: NodeType): Promise<void> {
  const asker = askerNow();
  try {
    await KnowledgeHubApi.getNodeChildren(nodeType, id, {
      onlyContainers: false,
      limit: 1,
      include: 'breadcrumbs',
      quiet: true,
    });
    if (askerNow() !== asker) return;
    const { collectionMetaCache, setCollectionMetaCache } = useChatStore.getState();
    const known = collectionMetaCache[id];
    if (known?.unavailable) setCollectionMetaCache({ [id]: { ...known, unavailable: false } });
  } catch (error) {
    // Only a refusal says the source is closed; a check that failed leaves what was known.
    if (!isGoneError(error) || askerNow() !== asker) return;
    const { collectionMetaCache, setCollectionMetaCache } = useChatStore.getState();
    const known = collectionMetaCache[id];
    setCollectionMetaCache({
      [id]: {
        // A name seen while it could be opened is not kept.
        name: '',
        nodeType: known?.nodeType || nodeType,
        connector: known?.connector ?? '',
        ancestorIds: known?.ancestorIds ?? [],
        unavailable: true,
        refusedAt: Date.now(),
      },
    });
  }
}

/**
 * Asks anew whether the person can open the sources of a selection (chat filters, or a question's stored ones),
 * whatever this session learnt before: access can be lost and given back. The chat store's `collectionMetaCache` then
 * says so (`unavailable`). Null when there is nothing to check; the promise never rejects.
 */
export function checkSources(filters: Partial<Record<SelectionKey, readonly unknown[]>> | null | undefined): Promise<void> | null {
  const nodes = new Map<string, NodeType>();
  for (const key of SELECTION_KEYS) {
    for (const item of filters?.[key] ?? []) {
      const id = typeof item === 'string' ? item : (item as { id?: unknown } | null)?.id;
      if (typeof id === 'string' && id && !isHiddenSource(id)) nodes.set(id, LOOKUP_TYPE[key]);
    }
  }
  if (nodes.size === 0) return null;
  const queue = [...nodes];
  const worker = async () => {
    for (let next = queue.shift(); next; next = queue.shift()) await checkOne(...next);
  };
  const checks = Promise.all(Array.from({ length: Math.min(CHECKS_AT_ONCE, queue.length) }, worker)).then(() => undefined);
  running.add(checks);
  void checks.finally(() => running.delete(checks));
  return atMost(checks);
}

/** What a question waits for before it goes: the checks still running. Null when there are none. */
export function sourceChecksDone(): Promise<void> | null {
  return running.size > 0 ? atMost(Promise.all(running)) : null;
}
