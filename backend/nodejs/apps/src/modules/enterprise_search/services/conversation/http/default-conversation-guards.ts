import { NextFunction, RequestHandler, Response } from 'express';
import {
  BadRequestError,
  UnauthorizedError,
} from '../../../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../../../libs/middlewares/types';
import { callerIdentityOf } from '../../../../../libs/types/caller-identity';
import {
  CanonicalRole,
  maxRole,
  minRole,
} from '../../../../authz/domain/ladder';
import { legacyAllows } from '../../../../authz/domain/legacy';
import { projectRole } from '../../../../authz/domain/project-rules';
import { toCanonical } from '../../../../authz/domain/role-mapper';
import { AccessPath, ProjectFacts } from '../../../../authz/domain/types';
import { projectFactsOf } from '../../../../authz/loaders/project.loader';
import { IProjectAccessPort } from '../../../../authz/ports/project-access.port';
import { ProjectsFeature } from '../../../../projects/utils/projects-feature';
import { getProjectRepository } from '../../../../../libs/repositories/project';
import { toDriverId } from '../../../../../libs/repositories/mongo';
import {
  getConversationRepository,
  type ChatSessionDto,
  type ListAccess,
} from '../../../../../libs/repositories/conversation';
import { TEMPORARY_CHAT_ACTION_ERROR } from '../../../utils/temporary-chat';
import { ConversationNotFoundError } from '../domain/errors';
import { Caller, ConversationOperation, GrantedRole } from '../domain/types';
import { ScopedSession } from '../scoped-session';
import {
  ApprovalBody,
  assertApprovalAllowed,
  bindApproval,
} from './approval-binding';
import {
  conversationGrantOf,
  setConversationContext,
} from './conversation-context';
import {
  GuardKind,
  IConversationGuards,
  ListKind,
  ListScopeOptions,
  markGuard,
  resolveOption,
  RunLeaseOptions,
  ShareAdmittedChat,
  StoredChatRef,
} from './conversation-guards';

const OBJECT_ID_HEX = /^[0-9a-f]{24}$/i;

/**
 * What only the person who started the chat may do, as its owner: the owner path for these also needs the chat's
 * `initiator` to be the caller, as each operation's own lookup always required. A transfer sets both fields.
 */
const INITIATOR_OPERATIONS: Readonly<
  Record<GuardKind, ReadonlySet<ConversationOperation>>
> = {
  chat: new Set<ConversationOperation>([
    'manageSharing',
    'linkProject',
    'delete',
    'archiveSelf',
    'feedback',
  ]),
  agent: new Set<ConversationOperation>([
    'regenerate',
    'manageSharing',
    'linkProject',
  ]),
};
/** What a temporary chat refuses: it stays the owner's, off every list, and is removed only by its own purge route. */
const TEMPORARY_REFUSED: ReadonlySet<ConversationOperation> =
  new Set<ConversationOperation>([
    'manageSharing',
    'linkProject',
    'rename',
    'fork',
    'archiveSelf',
    'delete',
  ]);

/** What a grant keeps of the session: its identity and the fields access is decided on. */
const scopedSessionOf = (row: ChatSessionDto): ScopedSession => ({
  // A grant names its session by a document-store id, whichever store read it.
  _id: toDriverId(row._id),
  orgId: row.orgId,
  userId: row.userId,
  initiator: row.initiator,
  ...(row.isDeleted !== undefined && { isDeleted: row.isDeleted }),
  ...(row.isShared !== undefined && { isShared: row.isShared }),
  ...(row.sharedWith !== undefined && { sharedWith: row.sharedWith }),
  ...(row.projectId !== undefined && { projectId: row.projectId }),
  ...(row.projectVisibility !== undefined && {
    projectVisibility: row.projectVisibility,
  }),
  ...(row.isArchived !== undefined && { isArchived: row.isArchived }),
  ...(row.agentKey !== undefined && { agentKey: row.agentKey }),
  ...(row.sessionType !== undefined && { sessionType: row.sessionType }),
  ...(row.isTemporary !== undefined && { isTemporary: row.isTemporary }),
});

export interface DefaultConversationGuardsDeps {
  projects: IProjectAccessPort;
  /**
   * The caller's teams, for project membership through a team. Absent, a project is reached
   * only by direct membership.
   */
  teamIdsOf?: (req: AuthenticatedUserRequest) => Promise<string[]>;
}

const idString = (value: unknown): string | undefined => {
  if (value === null || value === undefined) return undefined;
  const text =
    typeof value === 'string'
      ? value
      : (value as { toString(): string }).toString();
  return text.length > 0 ? text : undefined;
};

/**
 * The owner-centred conversation policy: the owner may do everything; a user a chat was shared
 * with, and a member of a project the chat is shared to, may read it (a recipient may also rate
 * its answers). Every share is read-only, a team share row on the chat is ignored (a team member of its project reads it as a member), and every denial is a 404 that
 * does not tell a stranger whether the conversation exists.
 */
export class DefaultConversationGuards implements IConversationGuards {
  constructor(private readonly deps: DefaultConversationGuardsDeps) {}

  authorize(op: ConversationOperation, kind: GuardKind): RequestHandler {
    return markGuard(
      this.guard((req) => this.authorizeRequest(req, op, kind)),
      { op, kind },
    );
  }

  /**
   * The one turn precondition beyond `authorize`: an answer to an approval card is bound to an open card of the
   * sender's own run in this chat (`assertApprovalAllowed`), which names the card's row to the AI backend, or refused
   * before anything is written or run.
   */
  runLease(kind: GuardKind, options: RunLeaseOptions = {}): RequestHandler {
    const op = options.op ?? 'send';
    return markGuard(
      this.guard(async (req) => {
        if (op !== 'send') return;
        const body = (req.body ?? {}) as ApprovalBody;
        if (body.toolApproval === undefined) return;
        const { session, caller } = conversationGrantOf(req);
        const bound = await assertApprovalAllowed(
          {
            sessionId: String(session._id),
            orgId: caller.orgId,
            callerId: caller.userId,
            ownerId: session.userId.toString(),
          },
          body,
        );
        if (bound !== undefined) bindApproval(req, bound);
      }),
      { lease: true, kind },
    );
  }

  listScope(kind: ListKind, options: ListScopeOptions = {}): RequestHandler {
    return markGuard(
      this.guard(async (req) => {
        const base = this.identityOf(req);
        const includeOwned = resolveOption(options.includeOwned, req, false);
        const includeShared = resolveOption(options.includeShared, req, false);
        // The sidebar's shared list (shared only, no search, no project asked for) leaves a project's chats to that
        // project's own list: listed there too, a row would open the chat inside its project from outside it. Only for
        // the projects the caller can open: any other chat shared with them would be in no list at all.
        const query = req.query as
          { search?: unknown; projectId?: unknown } | undefined;
        const asked = Boolean(query?.search) || Boolean(query?.projectId);
        const leavesProjectChats =
          includeShared &&
          !includeOwned &&
          !asked &&
          (await ProjectsFeature.isEnabled());
        const needsProjects =
          includeShared && resolveOption(options.includeProjects, req, false);
        // A team member of a project reaches the chats shared to it, as a direct member does.
        const accessibleProjectIds = needsProjects
          ? await this.deps.projects.accessibleProjectIds({
              ...base,
              teamIds: await this.teamIdsOf(req),
            })
          : [];
        const caller: Caller = { ...base, teamIds: [] };
        const target = listTarget(kind, req.params.agentKey);
        const listAccess: ListAccess = {
          ...target,
          owned: includeOwned,
          shareRows: includeShared && options.shareRows !== 'never',
          projectIds:
            includeShared && !leavesProjectChats ? accessibleProjectIds : [],
          ...(leavesProjectChats && {
            excludedProjectIds: accessibleProjectIds,
          }),
        };
        const sharedListAccess: ListAccess | undefined =
          options.sharedWithMeList
            ? { ...target, owned: false, shareRows: true, projectIds: [] }
            : undefined;
        setConversationContext(req, {
          caller,
          listAccess,
          sharedListAccess,
          accessibleProjectIds,
        });
      }),
      { list: true, kind },
    );
  }

  caller(): RequestHandler {
    return markGuard(
      this.guard((req) => {
        const { userId, orgId } = this.identityOf(req);
        setConversationContext(req, {
          caller: { userId, orgId, teamIds: 'unresolved' },
        });
      }),
      { caller: true },
    );
  }

  readersAmong(
    chat: StoredChatRef,
    userIds: readonly string[],
    teamIds?: ReadonlyMap<string, readonly string[]>,
  ): Promise<string[]> {
    return readersByDefaultRule(
      chat,
      userIds,
      (session) => this.projectOf(session),
      teamIds,
    );
  }

  admittedByShare(
    chat: ShareAdmittedChat,
    userIds: readonly string[],
  ): readonly string[] {
    return admittedByDefaultShare(chat, userIds);
  }

  private guard(
    run: (req: AuthenticatedUserRequest) => void | Promise<void>,
  ): RequestHandler {
    return async (
      req: AuthenticatedUserRequest,
      _res: Response,
      next: NextFunction,
    ): Promise<void> => {
      try {
        await run(req);
        next();
      } catch (error) {
        next(error);
      }
    };
  }

  private async authorizeRequest(
    req: AuthenticatedUserRequest,
    op: ConversationOperation,
    kind: GuardKind,
  ): Promise<void> {
    const { userId, orgId } = this.identityOf(req);
    const id = req.params.conversationId;
    const agentKey = kind === 'agent' ? req.params.agentKey : undefined;
    if (id === undefined || !OBJECT_ID_HEX.test(id)) {
      throw new ConversationNotFoundError();
    }
    if (kind === 'agent' && (agentKey ?? '') === '') {
      throw new ConversationNotFoundError();
    }
    const row = await getConversationRepository().findLive(
      kind === 'chat'
        ? { kind: 'chat' }
        : { kind: 'agent', agentKey: agentKey as string },
      id,
      orgId,
    );
    if (!row) {
      throw new ConversationNotFoundError();
    }
    const session = scopedSessionOf(row);
    const project = await this.projectOf(session);
    // Teams count only toward the chat's project; a team share row on the chat grants nothing here.
    const teamIds =
      project !== null && session.projectVisibility === 'project'
        ? await this.teamIdsOf(req)
        : [];

    const startedIt = session.initiator?.toString() === userId;
    const via = accessPaths(session, project, {
      userId,
      orgId,
      teamIds,
    }).filter(
      (path) =>
        path.type !== 'owner' ||
        startedIt ||
        !INITIATOR_OPERATIONS[kind].has(op),
    );
    if (!legacyAllows(kind, op, via)) {
      throw new ConversationNotFoundError();
    }
    // After the access check, so a stranger still cannot tell a temporary chat from a missing one.
    if (session.isTemporary === true && TEMPORARY_REFUSED.has(op)) {
      throw new BadRequestError(TEMPORARY_CHAT_ACTION_ERROR);
    }
    const caller: Caller = { userId, orgId, teamIds: 'unresolved' };
    setConversationContext(req, {
      caller,
      grant: {
        session,
        role: grantedRole(maxRole(...via.map((p) => p.role))),
        via,
        caller,
      },
    });
  }

  /** Resolved only when some project of the org has a team member, as the chat lists did. */
  private async teamIdsOf(req: AuthenticatedUserRequest): Promise<string[]> {
    if (!this.deps.teamIdsOf) return [];
    const { orgId } = this.identityOf(req);
    return (await this.deps.projects.orgHasTeamMembers?.(orgId))
      ? this.deps.teamIdsOf(req)
      : [];
  }

  private async projectOf(
    session: ScopedSession,
  ): Promise<ProjectFacts | null> {
    if (!session.projectId) {
      return null;
    }
    const project = await getProjectRepository().getLive(
      session.projectId.toString(),
    );
    return project && project.orgId === session.orgId.toString()
      ? projectFactsOf(project)
      : null;
  }

  private identityOf(req: AuthenticatedUserRequest): {
    userId: string;
    orgId: string;
  } {
    const { userId, orgId } = callerIdentityOf(req);
    if (userId === '' || orgId === '') {
      throw new UnauthorizedError('Authentication required');
    }
    return { userId, orgId };
  }
}

/** Under the default rule a share row admits, except on an agent chat its owner archived. */
export function admittedByDefaultShare(
  chat: ShareAdmittedChat,
  userIds: readonly string[],
): readonly string[] {
  const agentChat = chat.agentKey !== undefined && chat.agentKey !== null;
  return agentChat && chat.isArchived === true ? [] : userIds;
}

/**
 * Of `userIds`, those the read routes of this policy let read the stored chat now: one read of the chat and at most
 * one of its project for all of them, through `projectOf` (none given, the project is not read). Teams are not
 * resolved here: someone who reaches a project-readable chat only through a team of its project is left out unless
 * `teamIds` names their teams, and hears of it on their next list read, which is the safe side.
 */
export async function readersByDefaultRule(
  chat: StoredChatRef,
  userIds: readonly string[],
  projectOf?: (session: ScopedSession) => Promise<ProjectFacts | null>,
  teamIds?: ReadonlyMap<string, readonly string[]>,
): Promise<string[]> {
  const wanted = [...new Set(userIds)].filter((id) => OBJECT_ID_HEX.test(id));
  const agentKey = chat.agentKey ?? '';
  if (wanted.length === 0 || !OBJECT_ID_HEX.test(chat.conversationId)) {
    return [];
  }
  const kind: GuardKind = agentKey === '' ? 'chat' : 'agent';
  const row = await getConversationRepository().findLive(
    kind === 'chat' ? { kind: 'chat' } : { kind: 'agent', agentKey },
    chat.conversationId,
    chat.orgId,
  );
  if (!row) return [];
  const session = scopedSessionOf(row);
  // Only a project-readable chat is read through its project.
  const project =
    session.projectVisibility === 'project' && projectOf
      ? await projectOf(session)
      : null;
  return wanted.filter((userId) =>
    legacyAllows(
      kind,
      'read',
      accessPaths(session, project, {
        userId,
        orgId: chat.orgId,
        teamIds: teamIds?.get(userId) ?? [],
      }),
    ),
  );
}

const grantedRole = (role: CanonicalRole): GrantedRole =>
  role === 'owner' ? 'owner' : 'read';

/** Every path to the conversation, each capped at read: the owner, a user share row, and the chat's project. */
export function accessPaths(
  session: ScopedSession,
  project: ProjectFacts | null,
  caller: { userId: string; orgId: string; teamIds: readonly string[] },
): AccessPath[] {
  if (session.orgId.toString() !== caller.orgId) {
    return [];
  }
  const paths: AccessPath[] = [];
  const ownerId = session.userId.toString();
  if (ownerId === caller.userId) {
    paths.push({ type: 'owner', ref: ownerId, role: 'owner' });
  }
  // The owner archiving an agent chat takes it away from the people it was shared with,
  // and archiving any chat takes it away from the project's members.
  const archived = session.isArchived === true;
  // A share row grants only while the chat is shared: `isShared` alone, or a row alone, is not enough.
  const sharedRowsCount =
    session.isShared === true &&
    // an agent chat by its kind, or by its agent where an older row has no kind
    !(
      archived &&
      (session.sessionType === 'agent' || session.agentKey !== undefined)
    );
  for (const row of sharedRowsCount ? (session.sharedWith ?? []) : []) {
    const rowUserId = idString(row.userId);
    if (rowUserId !== undefined && rowUserId === caller.userId) {
      paths.push({
        type: 'direct',
        ref: caller.userId,
        role: minRole(
          toCanonical('chat', row.accessLevel === 'write' ? 'write' : 'read'),
          'viewer',
        ),
      });
    }
  }
  const projectId = session.projectId?.toString();
  if (
    session.projectVisibility === 'project' &&
    projectId &&
    project &&
    !archived
  ) {
    const role = minRole(projectRole(project, caller), 'viewer');
    if (role !== 'none') {
      paths.push({ type: 'project', ref: projectId, role });
    }
  }
  return paths.filter((p) => p.role !== 'none');
}

/** The kind of chats a list reaches; an agent list names its agent. */
function listTarget(
  kind: ListKind,
  agentKey: string | undefined,
): Pick<ListAccess, 'kind' | 'agentKey'> {
  if (kind !== 'agent') return { kind };
  if (agentKey === undefined || agentKey === '') {
    throw new Error('An agent list needs an agentKey');
  }
  return { kind, agentKey };
}
