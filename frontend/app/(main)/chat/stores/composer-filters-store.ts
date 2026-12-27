import { create } from 'zustand';
import { onSessionEnd } from '@/lib/api/session-cache';
import { hasAnyFilter } from '@/chat/utils/tree-selection';
import {
  type AppliedFilters,
  type AppliedPeopleClause,
  type ChatKnowledgeFilters,
  type PeopleFilterClause,
  type TurnDates,
} from '@/chat/types';

/** A person chosen in the composer: the id the server matches on and the name the chip shows. */
export interface PersonChip {
  id: string;
  name: string;
  isCurrentUser?: boolean;
}

/** Which of a source's dates the bounds are on. */
export type ComposerDateField = 'created' | 'modified';

/**
 * The date filter: one date, bounded on one or both sides (`YYYY-MM-DD`). "On" is both bounds the same day, so the
 * four modes (on, before, after, between) need no mode of their own and a stored turn gives them back as it was.
 */
export interface ComposerDate {
  field: ComposerDateField;
  after?: string;
  before?: string;
  /**
   * Bounds of a stored turn the one-field picker cannot show (the other field's dates). Kept and sent as they were
   * so a replayed or re-asked turn is never widened; any new choice of date drops them.
   */
  more?: Partial<TurnDates>;
}

/** "Answer only from": what the next questions in one conversation are limited to. */
export interface ComposerFilters {
  people: PersonChip[];
  /** Last modified by: the popover's second people field; sent as an `editor` clause. */
  modifiers: PersonChip[];
  /**
   * Stored clauses the composer has no control for (several roles, or another role). Kept and sent as they were,
   * so a replayed or re-asked turn is never widened; shown as one chip that can be cleared.
   */
  others?: AppliedPeopleClause[];
  /** Created or last modified between bounds. */
  date?: ComposerDate;
}

/** The server's limits (request-filters.ts): ids per people clause, and characters per stored label. */
export const MAX_PEOPLE_PER_CLAUSE = 20;
export const MAX_PERSON_LABEL = 200;

export const EMPTY_COMPOSER_FILTERS: ComposerFilters = Object.freeze({
  people: [],
  modifiers: [],
}) as ComposerFilters;

const NEW_CHAT_PREFIX = '__new__:';

/**
 * The key of a chat that has no slot yet, per place: the assistant, one agent or one project. Its filters move
 * to the slot the first question creates, and never reach another place's new chat.
 */
export function newChatKeyFor(ctx: { agentId?: string | null; projectId?: string | null }): string {
  if (ctx.agentId) return `${NEW_CHAT_PREFIX}agent:${ctx.agentId}`;
  if (ctx.projectId) return `${NEW_CHAT_PREFIX}project:${ctx.projectId}`;
  return `${NEW_CHAT_PREFIX}assistant`;
}

/** The assistant's new chat. */
export const NEW_CHAT_KEY = newChatKeyFor({});

export const isNewChatKey = (key: string): boolean => key.startsWith(NEW_CHAT_PREFIX);

/**
 * Whether a chat offers "Answer only from", so whether its filters may be sent: an agent only with knowledge to
 * search, the assistant outside web search and outside the search view (whose results page has its own filter row).
 * The composer and the request builder both ask this.
 */
export function composerFiltersOffered(opts: {
  isAgent: boolean;
  agentKnowledgeDefaults: ChatKnowledgeFilters | null | undefined;
  queryMode: string;
  searchMode?: boolean;
}): boolean {
  if (opts.isAgent) return hasAnyFilter(opts.agentKnowledgeDefaults);
  return opts.queryMode !== 'web-search' && !opts.searchMode;
}

/** How many chips the filters show: one per control that holds a value. */
export function composerFilterCount(f: ComposerFilters): number {
  return (
    (f.people.length ? 1 : 0) +
    (f.modifiers.length ? 1 : 0) +
    (f.others?.length ? 1 : 0) +
    (hasDate(f.date) ? 1 : 0)
  );
}

/** How many values are chosen: one per person in any role, however it was set. The Filters button's badge counts these. */
export function composerValueCount(f: ComposerFilters): number {
  return (
    f.people.length + f.modifiers.length + new Set((f.others ?? []).flatMap((c) => c.ids)).size + (hasDate(f.date) ? 1 : 0)
  );
}

/** A date filter that bounds anything. */
export function hasDate(d: ComposerDate | undefined): d is ComposerDate {
  return Boolean(d && (d.after || d.before));
}

// A day, or an ISO 8601 datetime with an offset: what the server accepts. A stored datetime is kept as it was, never cut
// to its day, so a replayed turn searches the same interval.
const DATE_RE = /^\d{4}-\d{2}-\d{2}(?:[Tt]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}(?::?\d{2})?))?$/;
const validDay = (v: unknown): string | undefined => (typeof v === 'string' && DATE_RE.test(v) ? v : undefined);
/** The bounds as the request's top-level fields. */
export function toApiDates(d: ComposerDate | undefined): TurnDates {
  if (!hasDate(d)) return {};
  const [afterKey, beforeKey] = d.field === 'created' ? (['createdAfter', 'createdBefore'] as const) : (['modifiedAfter', 'modifiedBefore'] as const);
  return { ...d.more, ...(d.after ? { [afterKey]: d.after } : {}), ...(d.before ? { [beforeKey]: d.before } : {}) };
}

/** A stored turn's date bounds as the composer's date. Created is the one shown when a request carried both; the other is kept in `more`. */
function dateFrom(applied: Partial<TurnDates>): ComposerDate | undefined {
  const created = { after: validDay(applied.createdAfter), before: validDay(applied.createdBefore) };
  const modified = { after: validDay(applied.modifiedAfter), before: validDay(applied.modifiedBefore) };
  const has = (b: { after?: string; before?: string }) => Boolean(b.after || b.before);
  const pick = (field: ComposerDateField, b: { after?: string; before?: string }, rest: Partial<TurnDates>): ComposerDate => ({
    field,
    ...(b.after ? { after: b.after } : {}),
    ...(b.before ? { before: b.before } : {}),
    ...(Object.keys(rest).length ? { more: rest } : {}),
  });
  if (has(created)) {
    return pick('created', created, {
      ...(modified.after ? { modifiedAfter: modified.after } : {}),
      ...(modified.before ? { modifiedBefore: modified.before } : {}),
    });
  }
  return has(modified) ? pick('modified', modified, {}) : undefined;
}

export interface ComposerApiFilters {
  /** Merged into the turn's `filters`; `dates` is sent beside `filters` by the payload builders. */
  filters: { people?: PeopleFilterClause[]; dates?: TurnDates };
}

const ids = (people: PersonChip[]) => people.slice(0, MAX_PEOPLE_PER_CLAUSE).map((p) => p.id);
const labels = (people: PersonChip[]) =>
  people.slice(0, MAX_PEOPLE_PER_CLAUSE).map((p) => p.name.slice(0, MAX_PERSON_LABEL));
const apiClause = (c: AppliedPeopleClause): PeopleFilterClause =>
  ({ roles: [...c.roles], ids: c.ids.slice(0, MAX_PEOPLE_PER_CLAUSE) }) as PeopleFilterClause;

export function toApiFilters(f: ComposerFilters): ComposerApiFilters {
  const people: PeopleFilterClause[] = [];
  if (f.people.length) people.push({ roles: ['author'], ids: ids(f.people) });
  if (f.modifiers.length) people.push({ roles: ['editor'], ids: ids(f.modifiers) });
  for (const c of f.others ?? []) people.push(apiClause(c));
  const dates = toApiDates(f.date);
  return { filters: { ...(people.length ? { people } : {}), ...(Object.keys(dates).length ? { dates } : {}) } };
}

/** The `appliedFilters` fields a turn stores so its chips can be shown and replayed. */
export function toAppliedFilters(
  f: ComposerFilters,
): Pick<AppliedFilters, 'people' | 'createdAfter' | 'createdBefore' | 'modifiedAfter' | 'modifiedBefore'> {
  const people: AppliedPeopleClause[] = [];
  if (f.people.length) people.push({ roles: ['author'], ids: ids(f.people), labels: labels(f.people) });
  if (f.modifiers.length) people.push({ roles: ['editor'], ids: ids(f.modifiers), labels: labels(f.modifiers) });
  for (const c of f.others ?? []) {
    people.push({
      ...apiClause(c),
      labels: (c.labels ?? []).slice(0, MAX_PEOPLE_PER_CLAUSE).map((l) => l.slice(0, MAX_PERSON_LABEL)),
    } as AppliedPeopleClause);
  }
  return { ...(people.length ? { people } : {}), ...toApiDates(f.date) };
}

/** Does a stored turn carry composer filters (people or dates)? */
export function hasComposerApplied(applied: Partial<AppliedFilters> | null | undefined): boolean {
  return Boolean(applied?.people?.length) || dateFrom(applied ?? {}) !== undefined;
}

function chipsFrom(clauses: AppliedPeopleClause[] | undefined, role: string): PersonChip[] {
  const out: PersonChip[] = [];
  const seen = new Set<string>();
  for (const clause of Array.isArray(clauses) ? clauses : []) {
    if (!Array.isArray(clause?.roles) || clause.roles.length !== 1 || clause.roles[0] !== role) continue;
    (Array.isArray(clause.ids) ? clause.ids : []).forEach((id, i) => {
      if (typeof id !== 'string' || !id || seen.has(id)) return;
      seen.add(id);
      const label = Array.isArray(clause.labels) ? clause.labels[i] : undefined;
      // No stored name: the chip says so in words; an internal id is never shown as a name.
      out.push({ id, name: typeof label === 'string' ? label.slice(0, MAX_PERSON_LABEL) : '' });
    });
  }
  return out;
}

/** Stored clauses with several roles or another role, kept as they are (strings only, server limits). */
function otherClauses(clauses: AppliedPeopleClause[] | undefined): AppliedPeopleClause[] {
  const out: AppliedPeopleClause[] = [];
  for (const clause of Array.isArray(clauses) ? clauses : []) {
    const roles = Array.isArray(clause?.roles) ? clause.roles.filter((r): r is string => typeof r === 'string' && r !== '') : [];
    if (roles.length === 0) continue;
    if (roles.length === 1 && (roles[0] === 'author' || roles[0] === 'editor')) continue;
    const clauseIds = (Array.isArray(clause.ids) ? clause.ids : []).filter((id): id is string => typeof id === 'string' && id !== '');
    if (clauseIds.length === 0) continue;
    const clauseLabels = Array.isArray(clause.labels)
      ? clause.labels.map((l) => (typeof l === 'string' ? l.slice(0, MAX_PERSON_LABEL) : ''))
      : undefined;
    out.push({ roles, ids: clauseIds.slice(0, MAX_PEOPLE_PER_CLAUSE), labels: clauseLabels ?? [] });
  }
  return out;
}

/** A stored turn's filters as composer state. Values the composer does not know are dropped. */
export function fromAppliedFilters(applied: Partial<AppliedFilters> | null | undefined): ComposerFilters {
  if (!applied) return EMPTY_COMPOSER_FILTERS;
  return {
    people: chipsFrom(applied.people, 'author'),
    modifiers: chipsFrom(applied.people, 'editor'),
    ...(otherClauses(applied.people).length ? { others: otherClauses(applied.people) } : {}),
    ...(dateFrom(applied) ? { date: dateFrom(applied) } : {}),
  };
}

interface ComposerFiltersStore {
  /** Per conversation slot (a `newChatKeyFor` key for a chat with no slot yet). */
  bySlot: Record<string, ComposerFilters>;
  /** The new-chat key of the place the composer is in (assistant, agent or project). */
  newChatKey: string;
  /** Per slot: why the server refused the date filter on the last send, until the date changes or is cleared. */
  dateRefused: Record<string, string>;
  markDateRefused: (key: string, message: string) => void;
  /** The latest question each slot was replayed from, so a refetch with a newer one replays again. */
  replayedFrom: Record<string, string>;
  setNewChatContext: (ctx: { agentId?: string | null; projectId?: string | null }) => void;
  setOthers: (key: string, others: AppliedPeopleClause[]) => void;
  get: (key: string) => ComposerFilters;
  setPeople: (key: string, people: PersonChip[]) => void;
  setModifiers: (key: string, people: PersonChip[]) => void;
  /** `undefined` removes the date filter. */
  setDate: (key: string, date: ComposerDate | undefined) => void;
  clear: (key: string) => void;
  /** The first question of a new chat made slot `slotId`: the current place's new-chat filters go with it. */
  adoptNewChat: (slotId: string) => void;
  /** Opening a new chat from another conversation or place starts it with no filters. */
  onActiveKeyChange: (prev: string, next: string) => void;
  /**
   * Fill a conversation from its latest question. Once per question: changes the person makes are kept until a
   * refetch brings a newer question (`questionId`), which is replayed then.
   */
  replay: (key: string, applied: Partial<AppliedFilters> | null | undefined, questionId?: string) => void;
  /** A question asked from this device: treat it as replayed, so its refetch keeps the person's later changes. */
  markReplayed: (key: string, questionId: string) => void;
  /** Drop the filters of slots that no longer exist (evicted or closed). New-chat entries stay. */
  prune: (liveSlotIds: ReadonlySet<string>) => void;
  /** Forget everything: the session ended. */
  reset: () => void;
}

const omit = (o: Record<string, string>, key: string): Record<string, string> => {
  const { [key]: _gone, ...rest } = o;
  return rest;
};

export const useComposerFiltersStore = create<ComposerFiltersStore>((set, get) => {
  const patch = (key: string, p: Partial<ComposerFilters>) =>
    set((s) => ({ bySlot: { ...s.bySlot, [key]: { ...(s.bySlot[key] ?? EMPTY_COMPOSER_FILTERS), ...p } } }));
  const without = (key: string) => (s: { bySlot: Record<string, ComposerFilters> }) => {
    const { [key]: _dropped, ...rest } = s.bySlot;
    return rest;
  };
  return {
    bySlot: {},
    newChatKey: NEW_CHAT_KEY,
    replayedFrom: {},
    dateRefused: {},
    markDateRefused: (key, message) => set((s) => ({ dateRefused: { ...s.dateRefused, [key]: message } })),
    setNewChatContext: (ctx) => {
      const next = newChatKeyFor(ctx);
      if (get().newChatKey !== next) set({ newChatKey: next });
    },
    setOthers: (key, others) => patch(key, { others: [...others] }),
    get: (key) => get().bySlot[key] ?? EMPTY_COMPOSER_FILTERS,
    setPeople: (key, people) => patch(key, { people: [...people] }),
    setModifiers: (key, modifiers) => patch(key, { modifiers: [...modifiers] }),
    setDate: (key, date) => {
      patch(key, { date: hasDate(date) ? { ...date } : undefined });
      // A new or removed date is a new attempt: the old refusal no longer applies.
      if (get().dateRefused[key]) set((s) => ({ dateRefused: omit(s.dateRefused, key) }));
    },
    clear: (key) => set((s) => ({ bySlot: without(key)(s), dateRefused: omit(s.dateRefused, key) })),
    adoptNewChat: (slotId) =>
      set((s) => {
        const from = s.newChatKey;
        const pending = s.bySlot[from];
        // The refusal of the new chat's date goes with the new chat: a refusal is about the date it answered, and the slot's own comes with the send.
        const dateRefused = omit(s.dateRefused, from);
        if (!pending || s.bySlot[slotId]) return { bySlot: without(from)(s), dateRefused };
        return { bySlot: { ...without(from)(s), [slotId]: pending }, dateRefused };
      }),
    onActiveKeyChange: (prev, next) => {
      if (prev !== next && isNewChatKey(next)) set((s) => ({ bySlot: without(next)(s), dateRefused: omit(s.dateRefused, next) }));
    },
    replay: (key, applied, questionId) => {
      const s = get();
      const seen = s.replayedFrom[key];
      if (s.bySlot[key] && (questionId === undefined || seen === undefined || seen === questionId)) {
        if (questionId !== undefined && seen === undefined) set({ replayedFrom: { ...s.replayedFrom, [key]: questionId } });
        return;
      }
      set({
        bySlot: { ...s.bySlot, [key]: fromAppliedFilters(applied) },
        // A refusal is about the date it answered: the restored question's filters start a new attempt.
        dateRefused: omit(s.dateRefused, key),
        ...(questionId !== undefined ? { replayedFrom: { ...s.replayedFrom, [key]: questionId } } : {}),
      });
    },
    markReplayed: (key, questionId) =>
      set((s) => (s.replayedFrom[key] === questionId ? s : { replayedFrom: { ...s.replayedFrom, [key]: questionId } })),
    prune: (live) =>
      set((s) => {
        const stale = Object.keys(s.bySlot).filter((k) => !isNewChatKey(k) && !live.has(k));
        const staleReplay = Object.keys(s.replayedFrom).filter((k) => !live.has(k));
        const staleRefused = Object.keys(s.dateRefused).filter((k) => !isNewChatKey(k) && !live.has(k));
        if (stale.length === 0 && staleReplay.length === 0 && staleRefused.length === 0) return s;
        const bySlot = { ...s.bySlot };
        for (const k of stale) delete bySlot[k];
        const replayedFrom = { ...s.replayedFrom };
        for (const k of staleReplay) delete replayedFrom[k];
        const dateRefused = { ...s.dateRefused };
        for (const k of staleRefused) delete dateRefused[k];
        return { bySlot, replayedFrom, dateRefused };
      }),
    reset: () => set({ bySlot: {}, newChatKey: NEW_CHAT_KEY, replayedFrom: {}, dateRefused: {} }),
  };
});

// Electron signs out without a page load: one person's chosen people must never reach the next person.
onSessionEnd(() => useComposerFiltersStore.getState().reset());

/** The key the active composer reads: its slot, or the current place's new chat. */
export const composerKeyFor = (activeSlotId: string | null | undefined): string =>
  activeSlotId || useComposerFiltersStore.getState().newChatKey;

/**
 * A request rebuilt from a stored turn ("ask again"): that turn's people, not what the composer holds now. A turn
 * without them is sent without them.
 */
export function withTurnComposerFilters<R extends { filters: { people?: PeopleFilterClause[]; dates?: TurnDates } }>(
  request: R,
  applied: Partial<AppliedFilters> | null | undefined,
): R {
  const turn = turnComposerScope(applied);
  const { people: _people, dates: _dates, ...placeFilters } = request.filters;
  return { ...request, filters: { ...placeFilters, ...turn?.filters } } as R;
}

/** A sent question's people as Ask again, Regenerate and an edit re-send them. Null when the question had none. */
export function turnComposerScope(
  applied: Partial<AppliedFilters> | null | undefined,
): { filters: ComposerApiFilters['filters'] } | null {
  const turn = toApiFilters(fromAppliedFilters(applied));
  return turn.filters.people || turn.filters.dates ? { filters: turn.filters } : null;
}
