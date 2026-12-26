import {
  BadRequestError,
  ForbiddenError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { idOf, isValidId } from '../../../libs/repositories/ids';
import { getProjectRepository } from '../../../libs/repositories/project';
import { Logger } from '../../../libs/services/logger.service';
import { AppConfig } from '../../tokens_manager/config/config';
import { ProjectDto } from '../../projects/types/project.interfaces';
import { ProjectService } from '../../projects/services/project.service';
import { resolveCallerTeamIds } from '../../projects/utils/team-membership';
import { isSourceHandle } from '../../projects/utils/saved-source-names';
import { ProjectsFeature } from '../../projects/utils/projects-feature';
import { markScopeDenied } from '../../../libs/middlewares/agent-call-hooks';
import {
  chosenFiltersOf,
  projectSearchCarriedIdsOf,
  type ProjectSearchSelectionKey,
} from './stored-scope';
import type { ChatTarget } from './ai-chat-payload';

const logger = Logger.getInstance({ service: 'ProjectContext' });

/** Sentinel accepted by `?projectId=` query params to mean "no project". */
export const PROJECT_ID_UNASSIGNED = 'unassigned';

/**
 * Everything in a project uses only the assistant with the project's knowledge, so an agent chat never goes in one:
 * not by a move, a visibility change, a first send or a fork. Taking one out (unlink) stays allowed.
 */
export const AGENT_CHAT_NOT_IN_PROJECT_MESSAGE =
  "Agent chats can't go in a project. Start a new chat in the project instead.";

export const agentChatNotInProjectError = (): ForbiddenError =>
  new ForbiddenError(AGENT_CHAT_NOT_IN_PROJECT_MESSAGE);

export interface ResolvedProjectLink {
  projectId?: string;
  projectVisibility?: 'private' | 'project';
  project?: ProjectDto;
}

/** Who is asking, for the project access checks a chat makes. */
export interface ProjectCaller {
  /** Graph team ids, fetched only when a chat actually involves a project. */
  resolveTeamIds: () => Promise<string[]>;
  /** The scopes of an OAuth token or PAT; undefined for a session token, which is not scope-limited. */
  oauthScopes?: string[];
  /** Called when the call is refused for a missing scope, so the call's audit row says so. */
  onScopeDenied?: () => void;
}

type TokenFields = { isOAuth?: boolean; oauthScopes?: string[] };

export function projectCallerFromRequest(
  req: AuthenticatedUserRequest,
  appConfig: AppConfig,
): ProjectCaller {
  const user = req.user as TokenFields | undefined;
  return {
    resolveTeamIds: () => resolveCallerTeamIds(req, appConfig),
    oauthScopes: user?.isOAuth === true ? (user.oauthScopes ?? []) : undefined,
    onScopeDenied: () => markScopeDenied(req),
  };
}

/**
 * Projects whose shared chats the caller may read. Teams are resolved only
 * when the org has a project shared with a team, so the common case adds no
 * call to the connector service on every chat list.
 */
export async function accessibleProjectIdsFor(
  orgId: string,
  userId: string,
  caller?: ProjectCaller,
): Promise<string[]> {
  const teamIds =
    caller && (await ProjectService.orgHasTeamMembers(orgId))
      ? await caller.resolveTeamIds()
      : [];
  return ProjectService.getAccessibleProjectIds(orgId, userId, teamIds);
}

/**
 * A chat in a project reads the project's instructions, scope and files, so
 * an OAuth token or PAT needs project:read for it, as for GET /projects/:id.
 * conversation:chat alone used to reach all of it.
 */
function assertProjectReadScope(caller: ProjectCaller | undefined): void {
  const scopes = caller?.oauthScopes;
  if (caller && scopes && !scopes.includes(OAuthScopeNames.PROJECT_READ)) {
    caller.onScopeDenied?.();
    throw new ForbiddenError(
      `Insufficient scope. Required: ${OAuthScopeNames.PROJECT_READ}`,
    );
  }
}

/**
 * Validates an inbound `projectId` (if present in the request body) against
 * the caller's access and resolves the `projectVisibility` to persist on a
 * *new* chat/agent session. An explicit `projectVisibility` in the body
 * wins; otherwise it defaults from the project's `chatSharing` setting
 * ('members' -> 'project', anything else -> 'private' — see plan's "Chats
 * in shared projects are private by default" decision).
 *
 * Returns `{}` (no-op) when the caller didn't supply a projectId — the
 * common, non-project chat path is untouched. An agent's first send with a
 * projectId is refused: agent chats never go in a project.
 */
export async function resolveProjectLink(
  target: Pick<ChatTarget, 'kind'>,
  orgId: string,
  userId: string,
  body: Record<string, unknown>,
  caller?: ProjectCaller,
): Promise<ResolvedProjectLink> {
  const projectId =
    typeof body.projectId === 'string' ? body.projectId : undefined;
  if (!projectId) {
    return {};
  }
  if (target.kind === 'agent') {
    throw agentChatNotInProjectError();
  }
  await ProjectsFeature.assertEnabled();
  assertProjectReadScope(caller);
  const { project } = await ProjectService.assertAccess(
    orgId,
    userId,
    projectId,
    'viewer',
    caller ? await caller.resolveTeamIds() : [],
  );
  ProjectService.assertNotArchived(project);
  const projectVisibility = newChatProjectVisibility(
    body.projectVisibility,
    project.chatSharing,
  );
  return { projectId, projectVisibility, project };
}

/**
 * Who a chat a first send starts in a project is visible to: the visibility the send asks for, else the project's
 * default (`chatSharing: 'members'` shows its new chats to the project).
 */
export const newChatProjectVisibility = (
  requested: unknown,
  chatSharing: unknown,
): 'private' | 'project' =>
  requested === 'project' || requested === 'private'
    ? requested
    : chatSharing === 'members'
      ? 'project'
      : 'private';

/**
 * The visibility of a chat moved into a project: a move keeps the setting, not the readers. It stays visible to the
 * project only when it was visible to the one it is in now and that project is live (`currentProjectLive`); its
 * project readers are then the target's members. A private chat, a chat in no project, or one marked visible to a
 * project that is gone grants no one through a project, so it moves in private, whatever the target's default for
 * new chats.
 */
export const movedChatProjectVisibility = (
  chat: {
    projectId?: unknown;
    projectVisibility?: unknown;
  },
  currentProjectLive: boolean,
): 'private' | 'project' =>
  currentProjectLive &&
  chat.projectId != null &&
  chat.projectVisibility === 'project'
    ? 'project'
    : 'private';

/**
 * {@link movedChatProjectVisibility} with the chat's current project looked up, for the move and anything that
 * previews it. Live means not deleted and of the chat's org, as the read checks load it; an archived project counts,
 * because its members still read the chats visible to it. A failed read is passed on, never read as a gone project.
 */
export async function resolveMovedChatProjectVisibility(
  orgId: string,
  chat: {
    projectId?: { toString(): string } | null;
    projectVisibility?: unknown;
  },
): Promise<'private' | 'project'> {
  const projectId = chat.projectId?.toString() ?? '';
  const live =
    chat.projectVisibility === 'project' &&
    isValidId(projectId) &&
    (await getProjectRepository().getLive(projectId))?.orgId === orgId;
  return movedChatProjectVisibility(chat, live);
}

/** Reads a string-id array off an unknown `filters`/`tools` payload value. Anything else (missing, non-array, non-string entries) reads as "not provided". */
function readIdArray(value: unknown): string[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value.filter((v): v is string => typeof v === 'string');
}

/**
 * Narrows one request-supplied list to a project's allowed set: an absent
 * request list means "the caller didn't narrow this turn" and falls back to
 * the *whole* project set (the composer's default, fully-selected state); a
 * list that was sent is intersected with the project set so the caller can
 * only deselect, never add beyond what the project allows. An empty list is
 * everything deselected.
 */
function narrowToProjectScope(
  requested: string[] | undefined,
  projectSet: string[],
): string[] {
  if (!requested) return projectSet;
  const allowed = new Set(projectSet);
  return requested.filter((id) => allowed.has(id));
}

/** Filter keys that select below app level (record groups, folders, records). */
const SELECTION_FILTER_KEYS = ['recordGroups', 'records', 'recordsExact'];

/**
 * Enforces a project's *explicit* scope on an outgoing AI payload, in
 * place — a project chat may only reach the connectors/toolsets/KBs/MCPs
 * the project itself lists, and only ever *narrows* what the per-turn
 * request already carried, never adds to it (see the class doc's
 * "Narrowing only" rule). Call this *after* `assignToolsToPayload` at each
 * call site so `aiPayload.tools` already reflects the request when this
 * runs — this function is the one that gets the final say on both
 * `filters` and `tools` for a project-scoped turn:
 *  - `projectInstructions` — set whenever the project has instructions
 *    (additive; never touches `filters`/agent identity — see prompt_builder.py),
 *    with `projectId`, the project they came from: an answer given them is
 *    labelled with that project, so only people who can open it read the answer.
 *  - `filters.apps`/`filters.kb` — `requested ∩ project.knowledgeScope`,
 *    falling back to the *whole* project set only when the request named no
 *    source at all; once it names one, an empty dimension stays empty (the
 *    caller deselected it). `noSources` (the caller turned every project
 *    source off) names none and wants none. `filters.kb` additionally
 *    always includes the project's own hidden linked Collection id, once it
 *    exists.
 *  - `filters.recordGroups`/`filters.records` — what the request selected
 *    below app level, or, for a request that selected nothing at all, what
 *    the project itself lists there. Either way `allowedFilters` carries the
 *    project's whole scope, because only Python can tell whether a selected
 *    node lies inside it.
 *  - `strictScope: true` — tells `get_accessible_virtual_record_ids`
 *    (Python) to return *no* records for an empty effective scope instead
 *    of falling back to "search everything the user can access" (see
 *    `ChatQuery.strictScope` in chatbot.py/agent.py).
 *  - `tools` — `requested ∩ project.tools`; the whole project set only when
 *    the request carried no list. Unlike the sources, an empty list is every
 *    tool turned off, as outside a project. Agent mode only; `chatbot.py`'s
 *    `ChatQuery` has no `tools` field so plain chat mode silently ignores it.
 *
 * Without a `project` it only keeps an asked-for strict scope, and no source for `noSources`, so call sites can call this
 * unconditionally after resolving (or not) a project link. `noSources` is `asksNoSources`'s answer.
 */
export function applyProjectScope(
  aiPayload: Record<string, unknown>,
  project: ProjectDto | undefined,
  noSources = false,
): void {
  if (!project) {
    // What was asked within a project stays so when the project can't be loaded.
    const { strictScope } = (aiPayload.filters ?? {}) as {
      strictScope?: unknown;
    };
    if (noSources || strictScope === true) aiPayload.strictScope = true;
    // A list left out would be filled with every source by the assistant's agent; one sent empty stays empty.
    if (noSources)
      aiPayload.filters = {
        ...((aiPayload.filters ?? {}) as Record<string, unknown>),
        apps: [],
        kb: [],
      };
    return;
  }
  const context = ProjectService.buildContext(project);

  if (context.instructions) {
    aiPayload.projectInstructions = context.instructions;
    // As text: a project read from the store may carry its id as an ObjectId.
    aiPayload.projectId = idOf(context.projectId);
  }

  const requestedFilters =
    aiPayload.filters && typeof aiPayload.filters === 'object'
      ? { ...(aiPayload.filters as Record<string, unknown>) }
      : {};
  delete requestedFilters.apps;
  delete requestedFilters.kb;
  // A stand-in for a source the caller can't open finds nothing: it counts as selected, and is not sent on.
  for (const key of SELECTION_FILTER_KEYS) {
    const ids = readIdArray(requestedFilters[key]);
    if (ids?.some(isSourceHandle))
      requestedFilters[key] = ids.filter((id) => !isSourceHandle(id));
  }

  const projectApps = context.knowledgeScope?.apps ?? [];
  const projectKb = context.knowledgeScope?.kb ?? [];
  const projectBelowApps = {
    recordGroups: context.knowledgeScope?.recordGroups ?? [],
    records: context.knowledgeScope?.records ?? [],
  };
  // A selection below app level is the whole scope of the turn: an empty
  // apps/kb list then means none of them, not the whole project. Ids
  // added for a build's own search narrow the turn; they select nothing.
  // Read as the stored scope reads it (the whole filters), on a copy the view cannot change.
  const chosen = chosenFiltersOf(
    Object.fromEntries(
      Object.entries(
        (aiPayload.filters as Record<string, unknown> | undefined) ?? {},
      ).map(([key, value]) => [
        key,
        Array.isArray(value) ? (value as unknown[]).slice() : value,
      ]),
    ),
  );
  // An entry that is no id still counts as a choice: it selects nothing, never everything.
  const names = (list: unknown): boolean =>
    Array.isArray(list) && list.length > 0;
  const hasSelection = SELECTION_FILTER_KEYS.some((key) => names(chosen[key]));
  // Ids sent on below app level, chosen or added, still get the project bound to be checked against.
  const forwardsBelowApps = SELECTION_FILTER_KEYS.some(
    (key) => (readIdArray(requestedFilters[key])?.length ?? 0) > 0,
  );
  const requested = aiPayload.filters as Record<string, unknown> | undefined;
  const requestedApps = readIdArray(requested?.apps);
  const requestedKb = readIdArray(requested?.kb);
  // Once the request names any source, an empty dimension is one the caller
  // deselected (only a Collection, or only a connector): it stays empty.
  // Only a request naming nothing at all is the whole project.
  const namesSources =
    noSources || hasSelection || names(requested?.apps) || names(requested?.kb);
  const narrow = (
    requested: string[] | undefined,
    projectSet: string[],
  ): string[] =>
    namesSources
      ? (requested ?? []).filter((id) => projectSet.includes(id))
      : projectSet;
  // A collection may be sent under `apps` like any other app.
  const collectionsUnderApps = (requestedApps ?? []).filter((id) =>
    projectKb.includes(id),
  );
  const effectiveApps = narrow(requestedApps, projectApps);
  const effectiveKb = narrow(
    collectionsUnderApps.length > 0
      ? [...(requestedKb ?? []), ...collectionsUnderApps]
      : requestedKb,
    projectKb,
  );
  const kbIds = new Set(effectiveKb);
  if (context.linkedKnowledgeBaseId) {
    kbIds.add(context.linkedKnowledgeBaseId);
  }
  // A request that selected nothing is the whole project, including what the
  // project lists below app level.
  const requestedNothing = !namesSources;
  const belowApps = requestedNothing
    ? Object.fromEntries(
        // A list the request still carries (ids a build added) joins the project's, which is searched too.
        Object.entries(projectBelowApps)
          .filter(([, ids]) => ids.length > 0)
          .map(([key, ids]) => [
            key,
            [
              ...new Set([
                ...(readIdArray(requestedFilters[key]) ?? []),
                ...ids,
              ]),
            ],
          ]),
      )
    : {};
  if (forwardsBelowApps || Object.keys(belowApps).length > 0) {
    aiPayload.allowedFilters = {
      apps: [
        ...projectApps,
        ...projectKb,
        ...(context.linkedKnowledgeBaseId
          ? [context.linkedKnowledgeBaseId]
          : []),
      ],
      ...projectBelowApps,
    };
  }

  aiPayload.filters = {
    ...requestedFilters,
    ...belowApps,
    apps: effectiveApps,
    kb: Array.from(kbIds),
  };
  aiPayload.strictScope = true;

  aiPayload.tools = narrowToProjectScope(
    readIdArray(aiPayload.tools)?.map(bareToolFullName),
    Array.from(new Set((context.tools ?? []).map(bareToolFullName))),
  );
}

/** As the search service words a selection with nothing to search (`selection_scope.py`). */
export const SELECTION_EMPTY_MESSAGE =
  'Nothing in your selection is available to search. The items may have been removed, or you may no longer have access to them.';

/** Whether a request picks stand-ins and no source the project lists. */
function selectsOnlyStandIns(
  filters: Record<string, unknown>,
  listed: ReadonlySet<string>,
): boolean {
  const picked = SELECTION_FILTER_KEYS.flatMap(
    (key) => readIdArray(filters[key]) ?? [],
  );
  return (
    picked.some(isSourceHandle) &&
    !picked.some((id) => listed.has(id)) &&
    !readIdArray(filters.apps)?.length &&
    !readIdArray(filters.kb)?.length
  );
}

/**
 * The filters a search run inside a project sends to the AI service: the
 * project's sources, narrowed by what the request selected, worked out by
 * `applyProjectScope` as for a chat in the project (the linked Collection is
 * always searched; requested filters only narrow, never widen).
 *
 * Two things differ from a chat, because the search route reads only
 * `filters`:
 *  - `strictScope` goes inside the filters, as `chatbot.py` puts it there for
 *    a chat, so a project with no sources searches nothing rather than
 *    everything the user can read.
 *  - The search route takes no project bound (`allowedFilters`), so only the
 *    AI service's chat path could tell whether a folder or record lies inside
 *    the project. A record group, folder or record the request selects is kept
 *    only when the project lists that id itself; any other is dropped here, so
 *    it can never reach past the project. A request left with no selection
 *    then searches the whole project, as a chat that selected nothing does.
 *    One that selected only sources the caller can't open (their stand-ins)
 *    is refused before anything is searched.
 *    Ids an edition added for its own search and names with
 *    `registerProjectSearchCarriedIds` (its search service removes them before
 *    retrieval) are kept as sent; by default there are none.
 */
export function projectSearchFilters(
  filters: unknown,
  project: ProjectDto,
  noSources = false,
): Record<string, unknown> {
  const given =
    typeof filters === 'object' && filters !== null && !Array.isArray(filters)
      ? (filters as Record<string, unknown>)
      : {};
  const scope = ProjectService.buildContext(project).knowledgeScope;
  const listed = new Set([
    ...(scope?.recordGroups ?? []),
    ...(scope?.records ?? []),
  ]);
  // Ids an edition added for its own search, which its search service removes before retrieval: kept, so
  // that search keeps its list. They are no selection, so the project scope is worked out without them and
  // they are added back after it. Every other id is narrowed to what the project lists.
  const carried = projectSearchCarriedIdsOf(given);
  const kept: Record<string, string[]> = {};
  if (selectsOnlyStandIns(given, listed)) {
    // The list, empty: nothing found, not a failure, as for any search that found nothing.
    throw new NotFoundError(SELECTION_EMPTY_MESSAGE, { accessNotices: [] });
  }
  const requested = Object.fromEntries(
    Object.entries(given).flatMap(([key, value]) => {
      if (!SELECTION_FILTER_KEYS.includes(key)) return [[key, value]];
      const keep = new Set(carried[key as ProjectSearchSelectionKey] ?? []);
      const ids = readIdArray(value) ?? [];
      const own = ids.filter((id) => keep.has(id));
      if (own.length > 0) kept[key] = own;
      const selected = ids.filter((id) => !keep.has(id) && listed.has(id));
      return selected.length > 0 ? [[key, selected]] : [];
    }),
  );
  const payload: Record<string, unknown> = { filters: requested };
  applyProjectScope(payload, project, noSources);
  const out = { ...(payload.filters as Record<string, unknown>) };
  for (const [key, ids] of Object.entries(kept)) {
    out[key] = [...new Set([...ids, ...(readIdArray(out[key]) ?? [])])];
  }
  return { ...out, strictScope: true };
}

/**
 * The composer keys tools as `${instanceId}:${fullName}` for per-instance selection but
 * ships the bare `fullName`, which is also what Python matches on. Older projects persisted
 * the prefixed key; normalising both sides keeps them comparable.
 */
export function bareToolFullName(key: string): string {
  const colon = key.indexOf(':');
  return colon >= 0 ? key.slice(colon + 1) : key;
}

/**
 * Whether a turn is asked with every project source turned off (`noSources`). The flag counts for a chat in a project,
 * also one that can't be loaded, and for a question marked as narrowed in a project (`appliedFilters.narrowed`): the
 * chat may have left it since, and none must not become everything. Elsewhere it is ignored.
 */
export const asksNoSources = (
  noSources: unknown,
  inProject: boolean,
  appliedFilters: unknown,
): boolean =>
  noSources === true &&
  (inProject ||
    (appliedFilters as { narrowed?: unknown } | null | undefined)?.narrowed ===
      true);

/**
 * Loads the project for an *existing* session's `projectId` (follow-up
 * turns never trust a client-supplied projectId — see plan's "projectId on
 * follow-up requests is ignored; the session row is the source of truth").
 * Returns undefined for a plain (non-project) session or if the linked
 * project was hard-deleted from under it — either way the chat should keep
 * working without project context rather than failing the turn.
 *
 * When the chat's owner has lost access to its project (removed as a
 * member, or the project made private), the chat is unlinked from the
 * project before the turn runs. Otherwise their new messages kept landing in
 * a chat the project's members can still read.
 */
export async function loadProjectForSession(
  orgId: string,
  userId: string,
  projectId: { toString(): string } | string | undefined,
  options: {
    caller?: ProjectCaller;
    conversationId?: { toString(): string } | string;
  } = {},
): Promise<ProjectDto | undefined> {
  if (!projectId) return undefined;
  // With Projects off the chat carries on without project context; the link
  // is kept, so turning Projects back on restores it.
  if (!(await ProjectsFeature.isEnabled())) return undefined;
  assertProjectReadScope(options.caller);
  try {
    const { project } = await ProjectService.assertAccess(
      orgId,
      userId,
      projectId.toString(),
      'viewer',
      options.caller ? await options.caller.resolveTeamIds() : [],
    );
    return project;
  } catch (error) {
    if (
      error instanceof NotFoundError ||
      error instanceof ForbiddenError ||
      error instanceof BadRequestError
    ) {
      if (options.conversationId && isValidId(projectId.toString())) {
        await unlinkFromProject(orgId, options.conversationId, projectId);
      }
      return undefined;
    }
    throw error;
  }
}

async function unlinkFromProject(
  orgId: string,
  conversationId: { toString(): string } | string,
  projectId: { toString(): string } | string,
): Promise<void> {
  // A failed team lookup reads as "in no teams", which would wrongly unlink a
  // chat whose owner has access through a team, so such projects are left alone.
  // A deleted project already had its chats unlinked by its delete.
  const stillRestricted = await getProjectRepository().isLiveWithoutTeamMembers(
    projectId.toString(),
  );
  if (!stillRestricted) return;
  // Guarded on the same projectId so a chat moved elsewhere meanwhile stays put.
  await getConversationRepository().unlinkFromProject(
    orgId,
    conversationId.toString(),
    projectId.toString(),
  );
  logger.info('Unlinked a chat from a project its owner can no longer access', {
    conversationId: conversationId.toString(),
    projectId: projectId.toString(),
  });
}
