import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { isHiddenSource } from '@/chat/project-types';
import { chatSwitches, inNoProject, useChatStore } from '@/chat/store';
import type { AppliedFilterNode, AppliedFilters, ChatKnowledgeFilters, CollectionMeta } from '@/chat/types';
import { getCurrentUserId } from '@/chat/utils/current-user-id';
import { lostPicks, resendApplied } from '@/chat/utils/restore-applied-filters';
import { hasAnyFilter, openSources, SELECTION_KEYS } from '@/chat/utils/tree-selection';

type Lists = Partial<Record<(typeof SELECTION_KEYS)[number], readonly unknown[]>>;
type MetaCache = Readonly<Record<string, CollectionMeta | undefined>>;
type ChatState = ReturnType<typeof useChatStore.getState>;

const agentInAddress = (): string | null =>
  typeof window === 'undefined' ? null : new URLSearchParams(window.location.search).get('agentId')?.trim() || null;

/**
 * Whether the chat asks in the sources picked in its composer: no agent's chat and no project's, which narrow their
 * own sources.
 */
export function isPlainChat(
  state: Pick<ChatState, 'activeSlotId' | 'slots' | 'projectScope' | 'activeProjectId'>,
  slotId = state.activeSlotId,
  agentId: string | null | undefined = agentInAddress()
): boolean {
  const slot = slotId ? state.slots[slotId] : undefined;
  if (agentId || slot?.threadAgentId) return false;
  return inNoProject(slot) || (!slot?.projectId && !state.projectScope && !state.activeProjectId);
}

/** Which chat is open and for whom, a new one of the assistant's, an agent's or a project's too: to tell, after a wait, if it still is. */
export const openChatNow = (): string => {
  const { activeSlotId, activeProjectId } = useChatStore.getState();
  return [getCurrentUserId(), activeSlotId, activeProjectId, agentInAddress()].join('|');
};

/**
 * A selection without the sources a lookup said the person can't open, nor those a stored question marks as deleted,
 * unless a check since found them open (`unavailable: false`).
 * The same object when all can be opened.
 */
export const withoutClosedSources = <T extends Lists>(filters: T, meta: MetaCache): T =>
  openSources(
    filters,
    (id, item) =>
      isHiddenSource(id) || (meta[id]?.unavailable ?? (item as Partial<AppliedFilterNode>).deleted) === true
  );

/** Whether something is picked and none of it can be opened: a request without it would search everything. */
export const nothingOpenIn = (filters: Lists, meta: MetaCache): boolean =>
  hasAnyFilter(filters) && !hasAnyFilter(withoutClosedSources(filters, meta));

/**
 * Whether a question of a plain chat looks in none of its sources, so a closed one doesn't hold it up: web search, and
 * agent mode with internal search off, read as the question is sent (`chatSwitches`). The other modes don't send that
 * switch and search whatever it says.
 */
export const looksInNoSource = (state: ChatState, slotId = state.activeSlotId): boolean =>
  state.settings.queryMode === 'web-search' ||
  (state.settings.queryMode === 'agent' &&
    !chatSwitches(state, slotId ? state.slots[slotId] : undefined).internalSearch);

/** `nothingOpenIn` for what the composer of a plain chat has picked. */
export const picksAreClosed = (state: ChatState, slotId = state.activeSlotId): boolean =>
  (state.settings.mode === 'search' || !looksInNoSource(state, slotId)) &&
  nothingOpenIn(state.settings.filters, state.collectionMetaCache);

/** None of the sources picked in the composer, or stored with the question, can be opened. */
export const nothingOpenText = (which: 'picked' | 'question'): string =>
  which === 'picked' ? i18n.t('chat.nothingOpen.picked') : i18n.t('chat.nothingOpen.question');

let linesShown = 0;

/** The composer shows `nothingOpenText('picked')` under its box from now on, until the returned function is called. */
export const nothingOpenLineShown = (): (() => void) => {
  linesShown += 1;
  return () => {
    linesShown -= 1;
  };
};

/** Says why nothing was sent, unless the line under the box says it already. */
export const sayNothingOpen = (which: 'picked' | 'question'): void => {
  if (which === 'picked' && linesShown > 0) return;
  toast.info(nothingOpenText(which));
};

/**
 * Whether a plain chat's answer can't be asked for again, and says so: no source of its question (`asked`, else what
 * the composer has picked) can be opened any more, and without them it would look in everything.
 */
export function refusesToAskAgain(slotId: string, asked?: ChatKnowledgeFilters): boolean {
  const state = useChatStore.getState();
  if (!isPlainChat(state, slotId) || looksInNoSource(state, slotId)) return false;
  if (!nothingOpenIn(asked ?? state.settings.filters, state.collectionMetaCache)) return false;
  sayNothingOpen(asked ? 'question' : 'picked');
  return true;
}

/** Without the `deleted` mark of a source found open since: the question asked again would carry it on. */
const withoutMarks = (turn: AppliedFilters): AppliedFilters => {
  if (!SELECTION_KEYS.some((key) => turn[key]?.some((node) => node.deleted))) return turn;
  const next: AppliedFilters = { ...turn };
  for (const key of SELECTION_KEYS) {
    if (next[key]) next[key] = next[key].map(({ deleted: _deleted, ...node }) => node);
  }
  return next;
};

/** No source is picked in it: only ones named with @, or none. */
const noPicks = (turn: AppliedFilters): boolean => lostPicks({ ...turn, narrowed: true });

/**
 * The scope a stored question of a plain chat is asked again with: its own, without the sources the person can't open
 * any more, else what the composer has picked. With nothing left it is null and the person is told to choose: the
 * question is never widened to everything without them. One that could not list its picks goes the same way. One that
 * goes with none of its picks left says so (`narrowed`), so the chat opens limited again.
 */
export function openTurnScope(
  turn: AppliedFilters,
  noSource = looksInNoSource(useChatStore.getState())
): AppliedFilters | null {
  const { collectionMetaCache: meta, collectionNamesCache: names, settings } = useChatStore.getState();
  // One shown without its id can't be named or sent, so it is closed too.
  const open = withoutMarks(resendApplied(withoutClosedSources(turn, meta)));
  // It looks in no source, so there is nothing to widen.
  if ((!hasAnyFilter(turn) && !lostPicks(turn)) || hasAnyFilter(open) || noSource)
    return !noPicks(turn) && noPicks(open) ? { ...open, narrowed: true } : open;
  const picks = withoutClosedSources(settings.filters, meta);
  if (!hasAnyFilter(picks)) {
    sayNothingOpen('question');
    return null;
  }
  // The picks say it themselves.
  const { narrowed: _narrowed, ...rest } = open;
  const next: AppliedFilters = rest;
  for (const key of SELECTION_KEYS) {
    const ids = picks[key];
    if (!ids?.length) continue;
    next[key] = ids.map(
      (id): AppliedFilterNode => ({
        id,
        name: meta[id]?.name || names[id] || id,
        nodeType: meta[id]?.nodeType ?? '',
        connector: meta[id]?.connector ?? '',
        ...(meta[id]?.extension ? { extension: meta[id].extension } : {}),
        ...(meta[id]?.mimeType ? { mimeType: meta[id].mimeType } : {}),
      })
    );
  }
  return next;
}
