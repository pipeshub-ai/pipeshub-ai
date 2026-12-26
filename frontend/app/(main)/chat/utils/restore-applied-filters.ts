import { useChatStore } from '@/chat/store';
import { isHiddenSource } from '@/chat/project-types';
import type { AppliedFilterNode, AppliedFilters, ChatKnowledgeFilters, CollectionMeta } from '@/chat/types';
import { BELOW_APP_KEYS, bucketFor, openSources, SELECTION_KEYS } from '@/chat/utils/tree-selection';
import { useComposerFiltersStore } from '@/chat/stores/composer-filters-store';
import { isToolApprovalResumeQuery } from '@/chat/tool-approval';

const BUCKETS = SELECTION_KEYS;

// Older chats stored one app for all collections; it no longer exists, and
// sending its id would search nothing.
const LEGACY_COLLECTIONS_APP_PREFIX = 'knowledgeBase_';

// Someone a chat was shared with gets a node they cannot read as
// `{ redacted, reason, name }`, with no id: there is nothing to select again.
// Nor is there in a source that was deleted since, for an agent's or a project's chat. A plain chat keeps it as one
// that can't be opened (`keepDeleted`): without it a chat limited to that source alone would ask in everything.
const selectable =
  (keepDeleted: boolean) =>
  (node: AppliedFilterNode | null | undefined): node is AppliedFilterNode =>
    typeof node?.id === 'string' && node.id !== '' && (keepDeleted || node.deleted !== true);

// A source the question only named with @ scoped that question alone. One the chat had selected too (`picked`) stays.
const isSelected = (node: AppliedFilterNode | null | undefined): boolean => node?.mentioned !== true || node.picked === true;

function restorable(applied: AppliedFilters, keepDeleted: boolean): AppliedFilters {
  const kept = { ...applied };
  for (const bucket of BUCKETS) {
    const nodes = applied[bucket];
    // Nor is there anything to select in the stand-in of a source the person can't open.
    if (nodes) {
      kept[bucket] = nodes.filter(selectable(keepDeleted)).filter((node) => isSelected(node) && !isHiddenSource(node.id));
    }
  }
  return {
    ...kept,
    apps: (kept.apps ?? []).filter((node) => !node.id.startsWith(LEGACY_COLLECTIONS_APP_PREFIX)),
    kb: kept.kb ?? [],
  };
}

/**
 * Whether a stored agent question ran on all of the agent's own apps (or collections). A list the question
 * left out was not narrowed (an API caller that sent `filters: { kb: [...] }` alone): the agent's own sources
 * of that kind. With a selection below app level, the selection is the whole scope and a missing list is none,
 * as the server reads it.
 */
export const usesAgentOwn = (applied: Partial<AppliedFilters>, bucket: 'apps' | 'kb'): boolean =>
  applied[bucket] == null && !BELOW_APP_KEYS.some((key) => (applied[key] ?? []).length > 0);

type SelectionKey = (typeof BUCKETS)[number];

/**
 * A question that opens a turn. A card's reply (`User selections:`, as `isAskUserQuestionResumeQuery` in `runtime.ts`
 * reads it, or `Tool approval:`) carries on the turn before it, and never decides a chat's scope or filters.
 */
export const opensTurn = (text: unknown): boolean =>
  typeof text !== 'string' || (!text.trimStart().startsWith('User selections:') && !isToolApprovalResumeQuery(text));

/**
 * A stored question's scope as chat filters, from the ids `idsOf` gives for each list. In an agent chat a list the
 * question left out (`usesAgentOwn`) is the agent's own sources of that kind, as the server searched them: its whole
 * apps (or collections), and the nodes a source of that kind is limited to.
 */
export function scopeOf(
  applied: Partial<AppliedFilters>,
  idsOf: (bucket: SelectionKey) => string[],
  forAgent: boolean
): ChatKnowledgeFilters {
  const lists = Object.fromEntries(BUCKETS.map((bucket) => [bucket, idsOf(bucket)])) as Record<SelectionKey, string[]>;
  if (forAgent) {
    const store = useChatStore.getState();
    const defaults = store.agentKnowledgeDefaults;
    // The agent's collections sent under `apps` are its `kb`, as the server moves them first: `kb` was then given.
    // A collection limited to some folders or records is listed as those nodes, under its own id (`source`).
    const collections = new Set([...defaults.kb, ...store.agentKnowledgeCollectionRows.map((row) => row.source?.id ?? row.id)]);
    const moved = lists.apps.filter((id) => collections.has(id));
    if (moved.length > 0) {
      lists.apps = lists.apps.filter((id) => !collections.has(id));
      lists.kb = [...new Set([...lists.kb, ...moved])];
    }
    for (const bucket of ['apps', 'kb'] as const) {
      if (!usesAgentOwn(applied, bucket) || (bucket === 'kb' && moved.length > 0)) continue;
      lists[bucket] = [...defaults[bucket]];
      // A limited source is listed as the nodes it is limited to, with the source it belongs to.
      const rows = bucket === 'apps' ? store.agentChatConnectors : store.agentKnowledgeCollectionRows;
      const limited = new Set(rows.filter((row) => row.source).map((row) => row.id));
      for (const key of ['recordGroups', 'records'] as const) {
        lists[key] = [...new Set([...lists[key], ...(defaults[key] ?? []).filter((id) => limited.has(id))])];
      }
    }
  }
  return {
    apps: lists.apps,
    kb: lists.kb,
    ...(lists.recordGroups.length ? { recordGroups: lists.recordGroups } : {}),
    ...(lists.records.length ? { records: lists.records } : {}),
    ...(lists.recordsExact.length ? { recordsExact: lists.recordsExact } : {}),
  };
}

/**
 * A stored question's scope as it is sent again (Ask again, Regenerate, Try again). A source shown without its id
 * can't be named; the server reads it back from the question.
 */
export const resendScope = (applied: Partial<AppliedFilters>, forAgent: boolean): ChatKnowledgeFilters =>
  scopeOf(applied, (bucket) => (applied[bucket] ?? []).flatMap((node) => node?.id || []), forAgent);

/** The stored scope as it is stored with the question sent again: the sources `resendScope` names, and no other. */
export const resendApplied = (applied: AppliedFilters): AppliedFilters => ({
  ...applied,
  ...Object.fromEntries(
    BUCKETS.flatMap((bucket) => (applied[bucket] ? [[bucket, applied[bucket].filter((node) => node?.id)]] : []))
  ),
});

/**
 * The selection a stored message carried, as a plain chat's filters. Collections that an
 * older message stored under `kb` come back under `apps`, where they are sent now.
 */
export function filtersFromAppliedFilters(applied: AppliedFilters): ChatKnowledgeFilters {
  const kept = restorable(applied, true);
  const ids = (bucket: (typeof BUCKETS)[number]) => (kept[bucket] ?? []).map((node) => node.id);
  return {
    apps: [...new Set([...ids('apps'), ...ids('kb')])],
    kb: [],
    recordGroups: ids('recordGroups'),
    records: ids('records'),
    ...(ids('recordsExact').length ? { recordsExact: ids('recordsExact') } : {}),
  };
}

/** The question says whether its sources were narrowed, and lists none of them: what it was limited to is not known. */
export const lostPicks = (applied: AppliedFilters | null | undefined): boolean =>
  applied?.narrowed !== undefined && !BUCKETS.some((bucket) => (applied[bucket] ?? []).some(isSelected));

/** Stands for picks that a question could not list: a source nobody can open, so nothing is asked until others are chosen. */
const CLOSED_PICK: AppliedFilterNode = {
  id: '00000000-0000-4000-8000-000000000000',
  name: '',
  nodeType: 'app',
  connector: '',
  deleted: true,
};

/** A selection without that stand-in, which is never sent nor stored. */
export const withoutClosedPick = (filters: ChatKnowledgeFilters): ChatKnowledgeFilters =>
  openSources(filters, (id) => id === CLOSED_PICK.id);

/** The question holds only sources named with @, which scoped that question and say nothing about the chat's own. */
const namesOnly = (applied: AppliedFilters): boolean => {
  const nodes = BUCKETS.flatMap((bucket) => applied[bucket] ?? []);
  return nodes.length > 0 && !nodes.some(isSelected);
};

/**
 * The stored filters a reopened chat goes on with, from those of its questions, oldest first: the latest question's.
 * In a project chat an older one that only names sources does not say what the chat was on, so the latest question
 * before it that does decides, also when that one had every source off.
 * In any other chat, one asked while no pick could be opened, or in a project the chat has left (`lostPicks`), leaves it
 * on a source nobody can open. An older question's picks don't say: some may have been taken off since.
 */
export function filtersToRestore(
  asked: ReadonlyArray<AppliedFilters | null | undefined>,
  inProject: boolean
): AppliedFilters | null | undefined {
  const latest = asked.at(-1);
  const unclear = (applied: AppliedFilters) => applied.narrowed === undefined && namesOnly(applied);
  if (!inProject && lostPicks(latest)) return { apps: [CLOSED_PICK], kb: [] };
  if (!inProject || !latest || !unclear(latest)) return latest;
  return [...asked].reverse().find((applied) => applied != null && !unclear(applied)) ?? latest;
}

/** A source deleted since a question was asked: shown and left out like any the person can't open, with no name. */
const deletedMeta = (node: AppliedFilterNode): CollectionMeta => ({
  name: '',
  nodeType: node.nodeType,
  connector: node.connector,
  ancestorIds: useChatStore.getState().collectionMetaCache[node.id]?.ancestorIds ?? [],
  unavailable: true,
  refusedAt: Date.now(),
});

/**
 * The questions of a chat read just now mark sources as deleted: a check that found one open before does not hold any
 * more, also for a question that is not the latest. Only a check made from here on can lift it (`refusedAt`).
 */
export function noteDeletedSources(asked: ReadonlyArray<AppliedFilters | null | undefined>): void {
  const { collectionMetaCache: known, setCollectionMetaCache } = useChatStore.getState();
  const gone = asked
    .flatMap((applied) => BUCKETS.flatMap((bucket) => applied?.[bucket] ?? []))
    .filter((node) => selectable(true)(node) && node.deleted === true && known[node.id]?.unavailable === false);
  if (gone.length > 0) setCollectionMetaCache(Object.fromEntries(gone.map((node) => [node.id, deletedMeta(node)])));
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
  const kept = restorable(applied, !forAgentChat && !projectId);
  // A node the viewer cannot read (no id) still counts: the chat was narrowed, only not to anything they can see.
  const narrowed = BUCKETS.some((bucket) => (applied[bucket] ?? []).some(isSelected));
  // Every list empty, on a row stored before a missing list was kept absent: those rows hold the lists below app
  // level too, which the web app never sends empty. Questions sent through the API without filters were stored
  // this way, so an agent chat reopens on the agent's own sources. The cost: an older chat in which someone
  // switched every source off reopens with them on again. A newer row's empty lists stay a choice of none.
  const legacyRow = applied.apps != null && applied.kb != null && BELOW_APP_KEYS.some((key) => applied[key] != null);
  // Only sources named with @ in that question: the chat itself was not narrowed.
  const namedOnly = namesOnly(applied);
  if (forAgentChat && !narrowed && (legacyRow || namedOnly)) {
    store.setAgentKnowledgeScope(null);
    return;
  }
  // The question says whether its project chat was narrowed. An older one that only names sources does not, and no
  // question before it did either (`filtersToRestore`): the project's own.
  if (!forAgentChat && projectId && (applied.narrowed === false || (applied.narrowed === undefined && namedOnly))) {
    store.setProjectKnowledgeScope(null);
    return;
  }
  if (forAgentChat || projectId) {
    const scope = scopeOf(applied, (bucket) => (kept[bucket] ?? []).map((node) => node.id), forAgentChat);
    if (forAgentChat) store.setAgentKnowledgeScope(scope);
    else if (projectId) store.restoreProjectKnowledgeScope(projectId, scope, undefined, applied.narrowed === true);
  } else {
    store.setFilters(filtersFromAppliedFilters(kept));
  }
  const names: Record<string, string> = {};
  const meta: Record<string, CollectionMeta> = {};
  for (const bucket of BUCKETS) {
    for (const node of kept[bucket] ?? []) {
      if (node.deleted) {
        meta[node.id] = deletedMeta(node);
        continue;
      }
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

/**
 * Put a loaded conversation's "Answer only from" filters back in its composer: from the latest question the viewer
 * asked, as it was sent. A question with none means the person had removed them. Another person's question in a
 * shared chat is never replayed, nor does it clear the viewer's own filters (`isOwnQuestion`). A slot the person
 * already changed in this session is left as it is.
 */
export function replayComposerFilters<
  M extends { _id?: string; messageType?: string; content?: unknown; appliedFilters?: AppliedFilters | null },
>(
  slotId: string,
  messages: ReadonlyArray<M>,
  isOwnQuestion: (message: M) => boolean,
): void {
  const last = [...messages]
    .reverse()
    .find((msg) => msg.messageType === 'user_query' && opensTurn(msg.content) && isOwnQuestion(msg));
  // The question's id lets a refetch (invalidateConversation) replay a newer question asked elsewhere.
  useComposerFiltersStore.getState().replay(slotId, last?.appliedFilters ?? null, last?._id ?? (last ? '' : undefined));
}

/**
 * The latest question in `messages` was asked from this device (its answer just landed): mark it replayed, so a
 * refetch of the same question does not put back a filter the person removed since. Only a newer question, asked
 * elsewhere, replays. Like the replay, it looks only at the viewer's own questions (`isOwnQuestion`).
 */
export function noteQuestionsSentHere<M extends { _id?: string; messageType?: string; content?: unknown }>(
  slotId: string,
  messages: ReadonlyArray<M>,
  isOwnQuestion: (message: M) => boolean,
): void {
  const last = [...messages]
    .reverse()
    .find((msg) => msg.messageType === 'user_query' && opensTurn(msg.content) && isOwnQuestion(msg));
  if (last?._id) useComposerFiltersStore.getState().markReplayed(slotId, last._id);
}
