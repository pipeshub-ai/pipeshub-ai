import { KnowledgeHubApi } from '@/app/(main)/knowledge-base/api';
import type { NodeType } from '@/app/(main)/knowledge-base/types';
import { useChatStore } from '@/chat/store';
import { isHiddenSource } from '@/chat/project-types';
import { getCurrentUserId } from '@/chat/utils/current-user-id';
import { openChatNow } from '@/chat/utils/open-scope';
import { SELECTION_KEYS } from '@/chat/utils/tree-selection';
import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { isGoneError } from '@/lib/api/api-error';
import { onSessionEnd } from '@/lib/api/session-cache';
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
// An answer that comes after its session never settles, so its check would be waited for from then on.
onSessionEnd(() => running.clear());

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
  const since = Date.now();
  try {
    const { breadcrumbs } = await KnowledgeHubApi.getNodeChildren(nodeType, id, {
      onlyContainers: false,
      limit: 1,
      include: 'breadcrumbs',
      quiet: true,
    });
    if (askerNow() !== asker) return;
    const known = useChatStore.getState().collectionMetaCache[id];
    // Said also of one never refused here: a stored question may still mark it as one that can't be opened.
    if (known?.unavailable === false) return;
    // Refused, or read as deleted, after this check was made: that is the newer answer.
    if (known?.unavailable && (known.refusedAt ?? 0) > since) return;
    // The refusal took its name and place away; without a place here, the lookup of places asks for it.
    const path = breadcrumbs ?? [];
    const self = path[path.length - 1];
    const found = self?.id === id;
    if (!known && !found) return;
    const { ancestorIds, ...rest } = known ?? { name: '', nodeType, connector: '' };
    const place = ancestorIds?.length ? ancestorIds : found ? path.slice(0, -1).map((crumb) => crumb.id) : undefined;
    const lifted = { ...rest, name: known?.name || (found ? self.name : ''), unavailable: false, ...(place && { ancestorIds: place }) };
    // Set whole: `setCollectionMetaCache` would keep the empty place a refusal writes, which reads as placed.
    useChatStore.setState((s) => ({ collectionMetaCache: { ...s.collectionMetaCache, [id]: lifted } }));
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

/**
 * Asks once more about the sources of a question that is about to be refused, as none of them could be opened: access can
 * be given back. False when another chat was opened, or an answer started in this one, meanwhile; the person is told.
 */
export async function askedAgainHere(filters: Parameters<typeof checkSources>[0], slotId: string): Promise<boolean> {
  const askedIn = openChatNow();
  await checkSources(filters);
  const slot = useChatStore.getState().slots[slotId];
  if (slot && !slot.isStreaming && !slot.remoteRunInProgress && openChatNow() === askedIn) return true;
  toast.info(i18n.t('chat.notSentChatChanged'));
  return false;
}
