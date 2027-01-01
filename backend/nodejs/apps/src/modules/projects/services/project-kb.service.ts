import {
  ConflictError,
  ForbiddenError,
  NotFoundError,
  InternalServerError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { BaseError, withCause } from '../../../libs/errors/base.error';
import { markClientSafe } from '../../../libs/errors/reader-friendly';
import { currentOrgContext } from '../../../libs/context/orgContext';
import { getRequestContext } from '../../../libs/context/request-context';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import {
  executeConnectorCommand,
  handleBackendError,
} from '../../tokens_manager/utils/connector.utils';
import { AppConfig } from '../../tokens_manager/config/config';
import { getProjectRepository } from '../../../libs/repositories/project';
import { getUserRepository } from '../../../libs/repositories/user';
import { sameSharing } from '../../../libs/repositories/project/expected';
import { Logger } from '../../../libs/services/logger.service';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { ProjectDto } from '../types/project.interfaces';
import { grantToken, markAccess, whenNotChecked } from './project-access-mark';

const logger = Logger.getInstance({ service: 'ProjectKnowledgeBase' });

type KbRole = 'OWNER' | 'WRITER' | 'READER';
/** What a project gives a team on its files. */
type TeamLevel = 'WRITER' | 'READER';
const KB_ROLE_RANK: Record<string, number> = { READER: 1, WRITER: 2, OWNER: 3 };

/** The project's sharing changed while its collection was being made. */
export class ProjectSharingChangedError extends ConflictError {
  constructor() {
    super(
      "The project's sharing changed while its file storage was being set up. Try again.",
    );
    markClientSafe(this);
  }
}

/** The collection refuses a whole request for one person it can't find, or for its last owner. */
const isRefusal = (error: unknown): error is BaseError =>
  error instanceof BaseError && error.statusCode === 400;

/** The change is stored, the access to the files is not up to date with it. The same change again finishes it. */
function filesNotUpToDate(
  project: ProjectDto,
  cause: unknown,
  kbId = project.linkedKnowledgeBaseId,
  /** Statuses the same caller can't get past by trying again. */
  refusedWith = [401, 403],
): Error {
  logger.error('Access to project files could not be brought up to date', {
    projectId: project._id,
    knowledgeBaseId: kbId,
    // The connector service's own words for a refusal; they name nobody.
    ...(cause instanceof BaseError &&
      cause.statusCode < 500 && {
        statusCode: cause.statusCode,
        reason: cause.message,
      }),
  });
  const saved =
    'The project was saved, but access to its files may not match it yet.';
  const refused =
    cause instanceof BaseError && refusedWith.includes(cause.statusCode);
  return withCause(
    markClientSafe(
      refused
        ? new ForbiddenError(
            `${saved} You can't change that access with this sign-in or token. Make the same change again with one that can.`,
          )
        : new ServiceUnavailableError(
            `${saved} Make the same change again.${
              isRefusal(cause)
                ? " If that doesn't help, check the project's members for somebody who is no longer in the workspace."
                : ''
            }`,
          ),
    ),
    cause,
  );
}

/** Deterministic id of the synthetic "every org member" team — see `ensure_all_team_with_users` (neo4j_provider.py ~6168). No lookup call needed; the id is a fixed `all_{orgId}` string. */
function allOrgTeamId(orgId: string): string {
  return `all_${orgId}`;
}

/** Whether the project's member list names the organization's team, whatever its visibility. */
function namesAllOrgTeam(project: ProjectDto): boolean {
  const id = allOrgTeamId(project.orgId);
  return project.members.some(
    (m) => m.principalType === 'team' && m.principalId === id,
  );
}

/** Hidden-collection grants. The project owner is skipped — they stay KB OWNER. */
function memberGrantBuckets(project: ProjectDto): {
  editorUserIds: string[];
  viewerUserIds: string[];
  teams: Map<string, TeamLevel>;
} {
  const editorUserIds: string[] = [];
  const viewerUserIds: string[] = [];
  const teams = new Map<string, TeamLevel>();
  for (const member of project.members) {
    if (member.principalType === 'team') {
      teams.set(
        member.principalId,
        member.role === 'editor' ? 'WRITER' : 'READER',
      );
      continue;
    }
    if (member.principalId === project.userId) {
      continue;
    }
    const bucket = member.role === 'editor' ? editorUserIds : viewerUserIds;
    bucket.push(member.principalId);
  }
  // Everybody in the organization only reads the files, also when that team is a member who may edit: the connector
  // service stores no more for it, so asking for more would never be done. Other rows say who may change them.
  if (project.visibility === 'org' || namesAllOrgTeam(project)) {
    teams.set(allOrgTeamId(project.orgId), 'READER');
  }
  return { editorUserIds, viewerUserIds, teams };
}

/** POST /api/v1/kb/ body: project owner is createdBy/OWNER. */
function hiddenKbCreateBody(
  project: ProjectDto,
  projectId: string,
): Record<string, unknown> {
  // Own grants follow the member rows only. A role that comes from a team must
  // not become an own grant: it would outlive the team's access.
  const { editorUserIds, viewerUserIds, teams } = memberGrantBuckets(project);
  const editorTeams = [...teams]
    .filter(([, level]) => level === 'WRITER')
    .map(([id]) => id);
  const body: Record<string, unknown> = {
    name: `project:${projectId}`,
    isHidden: true,
    ownerUserId: project.userId,
  };
  if (editorUserIds.length > 0) {
    body.writerUserIds = editorUserIds;
  }
  if (viewerUserIds.length > 0) {
    body.readerUserIds = viewerUserIds;
  }
  // Every team is in `teamIds`, where a team reads the files; those that may change them are named again.
  if (teams.size > 0) {
    body.teamIds = [...teams.keys()];
  }
  if (editorTeams.length > 0) {
    body.writerTeamIds = editorTeams;
  }
  return body;
}

/**
 * A grant is sent as the project's own: with a service token for the signed-in user, who must own the collection. It
 * carries the limit of the token they came with, so it reaches no collection that token doesn't.
 */
function grantHeaders(
  appConfig: AppConfig,
  headers: Record<string, string>,
): Record<string, string> {
  const { orgId, userId, kind } = currentOrgContext();
  const request = getRequestContext();
  // Without the request's own context its limit is not known.
  if (kind !== 'user' || !orgId || !userId || request?.userId !== userId) {
    throw new InternalServerError('Project files are shared by a user only');
  }
  const knowledgeLimit = request.knowledgeLimit ?? null;
  return {
    ...headers,
    authorization: grantToken(appConfig, orgId, { userId, knowledgeLimit }),
  };
}

/**
 * Owns the lifecycle and graph-permission sync of a project's hidden,
 * lazily-created linked Collection (`IProject.linkedKnowledgeBaseId`) —
 * the file store behind a project's Knowledge card, reusing the existing
 * Collections upload/index/search stack end to end. `ProjectService` stays
 * Mongo-only; this is the only place in the projects module that talks to
 * the Python `/api/v1/kb` HTTP surface.
 *
 * Every method that mutates graph permissions propagates failures instead
 * of swallowing them (a silently-failed revoke leaves a stale READER/WRITER
 * edge that this codebase has been bitten by before — see
 * `project.controller.ts`'s removed `syncFilePermissions` helper). Callers
 * that want best-effort behavior should catch explicitly at the call site.
 */
export class ProjectKnowledgeBaseService {
  private static async grantUsers(
    appConfig: AppConfig,
    headers: Record<string, string>,
    projectId: string,
    kbId: string,
    userIds: string[],
    role: KbRole,
  ): Promise<void> {
    if (userIds.length === 0) return;
    // First, or nothing would find a grant that outlives this process.
    await markAccess(projectId);
    const response = await executeConnectorCommand(
      `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
      HttpMethod.POST,
      grantHeaders(appConfig, headers),
      { userIds, teamIds: [], role, byProject: true },
      { timeoutMs: ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS },
    );
    if (response.statusCode !== 200 && response.statusCode !== 201) {
      throw handleBackendError(
        response,
        'sync project knowledge base user permissions',
      );
    }
  }

  /** False when there is no such team. */
  private static async grantTeam(
    appConfig: AppConfig,
    headers: Record<string, string>,
    projectId: string,
    kbId: string,
    teamId: string,
    role: TeamLevel,
  ): Promise<boolean> {
    await markAccess(projectId);
    const response = await executeConnectorCommand(
      `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
      HttpMethod.POST,
      grantHeaders(appConfig, headers),
      // On a project's files the role counts for a team too: what the project gives it, for every member alike.
      { userIds: [], teamIds: [teamId], role, byProject: true },
      { timeoutMs: ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS },
    );
    if (response.statusCode === 404) {
      // A deleted team stays in the member list; it must not hold up the others.
      logger.warn('A team of a project was not found and got no access', {
        knowledgeBaseId: kbId,
        teamId,
      });
      return false;
    }
    if (response.statusCode !== 200 && response.statusCode !== 201) {
      throw handleBackendError(
        response,
        'sync project knowledge base team permissions',
      );
    }
    return true;
  }

  /**
   * Lazily creates the project's hidden linked Collection on first use and
   * returns its id — a no-op returning the existing id on every call after
   * the first. Race-safe: concurrent callers (e.g. two members uploading a
   * first file at once) each create a candidate KB, but only one wins the
   * `findOneAndUpdate` guarded on the *previously read* value of
   * `linkedKnowledgeBaseId`; the loser deletes its now-orphaned KB and
   * defers to the winner's id. Self-heals a 404 (Mongo points at a KB that
   * was hard-deleted upstream) by treating it as "not linked" and
   * recreating. The new collection is shared as in `seen`, the read the
   * caller's access was checked on; when the sharing changed since, it is not
   * linked and `ProjectSharingChangedError` is thrown.
   */
  static async ensureLinkedKb(
    appConfig: AppConfig,
    headers: Record<string, string>,
    orgId: string,
    projectId: string,
    callerUserId?: string,
    seen?: ProjectDto,
  ): Promise<string> {
    const project = seen ?? (await getProjectRepository().getLive(projectId));
    // Tenant isolation defense-in-depth — callers normally reach this only
    // after `ProjectService.assertAccess`, but a caller-supplied `orgId`
    // must never be trusted to already match without a check here too.
    if (!project || project.orgId !== orgId) {
      throw new NotFoundError('Project not found');
    }

    const previousKbId = project.linkedKnowledgeBaseId ?? null;
    if (previousKbId) {
      const check = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(previousKbId)}`,
        HttpMethod.GET,
        headers,
      );
      if (check.statusCode !== 404) {
        // Collections created before ownerUserId kept the first opener as
        // OWNER/createdBy. Re-sync when that opener (or the project owner)
        // still holds OWNER so the real owner is granted and the opener can
        // later be revoked. A WRITER opener is already the post-fix shape.
        const role = (check.data as { userRole?: string } | undefined)
          ?.userRole;
        if (role === 'OWNER') {
          await this.syncMemberPermissions(
            appConfig,
            headers,
            project,
            'all',
            callerUserId,
            // The file goes in all the same; the failure is logged and tried again there.
          ).catch(() => undefined);
        }
        return previousKbId;
      }
      // While the owner's restore is open the files are still on their way back to them, and not found until then.
      const owner = await getUserRepository().getAny(orgId, project.userId);
      if (owner?.purge?.restoredAt !== undefined)
        throw new ConflictError('Another change holds this record; try again');
      // Self-heal: Mongo points at a KB that no longer exists upstream —
      // fall through and recreate, racing on the same stale value below. One the
      // caller only has no role on answers 404 as well: `replacesId` makes the
      // create refuse with 409 while the collection exists.
    }

    const createResponse = await executeConnectorCommand(
      `${appConfig.connectorBackend}/api/v1/kb/`,
      HttpMethod.POST,
      headers,
      {
        ...hiddenKbCreateBody(project, projectId),
        ...(previousKbId === null ? {} : { replacesId: previousKbId }),
      },
    );
    if (
      createResponse.statusCode !== 200 &&
      createResponse.statusCode !== 201
    ) {
      throw handleBackendError(createResponse, 'create project knowledge base');
    }
    const kbId = (createResponse.data as { id?: string } | undefined)?.id;
    if (!kbId) {
      throw new InternalServerError(
        'Knowledge base creation did not return an id',
      );
    }

    const drop = (): Promise<void> =>
      this.dropUnlinkedKb(appConfig, headers, projectId, kbId);
    const claim = (): Promise<ProjectDto | null> =>
      getProjectRepository().claimLinkedKb(
        projectId,
        previousKbId,
        kbId,
        project,
      );
    // A claim that failed may be stored with only its answer lost, and others may be uploading into the collection by
    // now. A second one waits for the first and says what is stored; when it fails too, the collection stays.
    const won = await claim().catch(claim);

    if (!won) {
      const winner = await getProjectRepository().getLive(projectId);
      const winnerKbId = winner?.linkedKnowledgeBaseId;
      if (winnerKbId === kbId) return kbId;
      // Someone else linked a KB first, or the sharing changed. Delete the
      // orphan and defer to whatever the winner actually set.
      await drop();
      if (winnerKbId && winnerKbId !== previousKbId) return winnerKbId;
      if (winner && !sameSharing(winner, project)) {
        throw new ProjectSharingChangedError();
      }
      throw new InternalServerError('Failed to link project knowledge base');
    }

    // Create already recorded the project owner as createdBy/OWNER and
    // granted current members. An editor's headers cannot share the KB
    // (only OWNER may), so do not sync here — that would 403 and leave a
    // linked collection the editor cannot finish setting up.
    return kbId;
  }

  /** Deletes a collection just made that no project links; tried twice, since it is shared like the project was. */
  private static async dropUnlinkedKb(
    appConfig: AppConfig,
    headers: Record<string, string>,
    projectId: string,
    kbId: string,
  ): Promise<void> {
    for (let attempt = 1; attempt <= 2; attempt++) {
      const status = await executeConnectorCommand(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}`,
        HttpMethod.DELETE,
        headers,
      ).then(
        (response) => response.statusCode,
        () => 0,
      );
      if (status === 200 || status === 404) return;
    }
    logger.error('An unlinked project collection could not be deleted', {
      projectId,
      knowledgeBaseId: kbId,
    });
  }

  /**
   * Everybody who holds a grant on the collection: users with their role, and teams with what the project gives
   * them (`null`: the grant names no level yet; `undefined`: the connector service is older and doesn't say).
   */
  private static async listGrants(
    appConfig: AppConfig,
    headers: Record<string, string>,
    kbId: string,
  ): Promise<{
    users: Map<string, string>;
    teams: Map<string, TeamLevel | null | undefined>;
  }> {
    const response = await executeConnectorCommand<{
      permissions?: Array<{
        id: string;
        userId?: string;
        role?: string;
        teamRole?: TeamLevel | null;
      }>;
    }>(
      `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
      HttpMethod.GET,
      headers,
      undefined,
      { timeoutMs: ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS },
    );
    if (response.statusCode !== 200) {
      throw handleBackendError(response, 'read project knowledge base access');
    }
    const permissions = response.data?.permissions ?? [];
    // The caller holds a grant, so an empty list is a read that failed.
    if (permissions.length === 0) {
      throw new InternalServerError(
        'The access of a project knowledge base could not be read',
      );
    }
    const users = new Map<string, string>();
    const teams = new Map<string, TeamLevel | null | undefined>();
    for (const p of permissions) {
      if (p.userId) users.set(p.userId, p.role ?? '');
      else teams.set(p.id, p.teamRole);
    }
    return { users, teams };
  }

  /** Reads and writes until nothing is left to change; a save that needs more is refused. */
  private static readonly SYNC_PASSES = 5;

  /**
   * Brings access to the collection to what the *stored* project says: the
   * project owner as KB `OWNER`, editor/viewer users as `WRITER`/`READER`,
   * every team member as a team PERMISSION with the same levels, and the
   * synthetic `all_{orgId}` team as `READER` when `visibility` is `'org'` or
   * that team is a member, with either role. A
   * team grant that names no level reads as `READER`; one the project says may
   * only view is written as such, so that nothing raises it later. Every other
   * grant is taken away. Call it after the project is stored: both are read
   * again after each write, so of two saves at once the one stored last
   * decides. Only a KB owner may do this; a caller who is not
   * the project owner keeps their own grant, which they need to finish. Somebody
   * whose access can't be taken away does not hold up the others.
   *
   * `gives` limits what is added, so that access somebody else is just taking
   * away is not given again by a call that has nothing to do with it: the
   * organization's only when its sharing is saved or its team is itself a
   * member, and nothing at all in the background or after a removal. Only what this call took away itself is
   * given back when the project, read again, gives it: the save that gave it
   * meanwhile found it there and sent nothing. A team listed as reading that
   * the project says may edit is raised by every call: a lowering that arrived
   * after a newer save may have left it so.
   *
   * When it fails, what the project doesn't give is taken away in the
   * background, see `project-access-mark.ts`.
   */
  static async syncMemberPermissions(
    appConfig: AppConfig,
    headers: Record<string, string>,
    project: ProjectDto,
    gives: 'all' | 'members' | 'nothing' = 'all',
    callerUserId: string = project.userId,
  ): Promise<void> {
    const owners = new Set([project.userId]);
    try {
      await this.bringAccessUpToDate(
        appConfig,
        headers,
        project,
        gives,
        callerUserId,
        owners,
      );
    } catch (error) {
      await this.checkLater(project, owners);
      throw error;
    }
  }

  /** `syncMemberPermissions` once. Adds the owners the stored project had meanwhile to `owners`. */
  private static async bringAccessUpToDate(
    appConfig: AppConfig,
    headers: Record<string, string>,
    project: ProjectDto,
    gives: 'all' | 'members' | 'nothing',
    callerUserId: string,
    owners: Set<string>,
  ): Promise<void> {
    let kbId: string | undefined;
    const taken = { users: 0, teams: 0, lowered: 0 };
    // What each was given last. The same is not given twice, as the list leaves out the grant of a deactivated
    // user; one lowered or closed since is due again when the project gives it again.
    const given = new Map<string, KbRole>();
    // Whose access this call closed or lowered.
    const reduced = new Set<string>();
    // Asked for once, also when its old grant is still listed. Any other the list lacks again lost its grant since, and
    // gets it while the project, read before and after, still names it.
    const deletedTeams = new Set<string>();
    // Given by this call, taken back when it can't finish. `raised` had access before.
    const added = {
      userIds: new Set<string>(),
      raised: new Set<string>(),
      teamIds: new Set<string>(),
      raisedTeams: new Set<string>(),
    };
    // Whose access could not be taken away or lowered in the last pass, and why.
    const left = new Map<string, BaseError>();
    /** All in one request; when that is refused, each alone. */
    const each = async (
      ids: string[],
      send: (some: string[]) => Promise<void>,
    ): Promise<void> => {
      if (ids.length === 0) return;
      try {
        await send(ids);
      } catch (error) {
        if (!isRefusal(error)) throw error;
        if (ids.length === 1) left.set(ids[0] as string, error);
        else for (const id of ids) await each([id], send);
      }
    };
    let ownerRefused: BaseError | undefined;
    try {
      // A check that read the project before this save would take away what stands already and is given now.
      if (gives !== 'nothing') await whenNotChecked(project._id);
      for (let pass = 1; pass <= this.SYNC_PASSES; pass++) {
        left.clear();
        const stored = await getProjectRepository().getLive(project._id);
        // From this read, not from `project`: the first upload may have linked
        // the collection while the change was being stored.
        const linked = stored?.linkedKnowledgeBaseId;
        // Deleted, none yet, or another one since: nothing here is its own.
        if (!stored || !linked || (kbId && linked !== kbId)) return;
        kbId = linked;
        owners.add(stored.userId);
        const has = await this.listGrants(appConfig, headers, linked);

        const { editorUserIds, viewerUserIds, teams } =
          memberGrantBuckets(stored);
        const users = new Map<string, KbRole>([
          ...viewerUserIds.map((id) => [id, 'READER'] as const),
          ...editorUserIds.map((id) => [id, 'WRITER'] as const),
          [stored.userId, 'OWNER'],
        ]);

        const above = (id: string, role: KbRole): number =>
          (KB_ROLE_RANK[has.users.get(id) ?? ''] ?? 0) -
          (KB_ROLE_RANK[role] ?? 0);
        const close = {
          userIds: [...has.users.keys()].filter(
            (id) => !users.has(id) && id !== callerUserId,
          ),
          teamIds: [...has.teams.keys()].filter((id) => !teams.has(id)),
        };
        const lower = [...users].filter(
          ([id, role]) => above(id, role) > 0 && id !== callerUserId,
        );
        const open = [...users].filter(
          ([id, role]) =>
            (gives !== 'nothing' || reduced.has(id)) &&
            above(id, role) < 0 &&
            given.get(id) !== role,
        );
        const lowerTeams = [...teams.keys()].filter((id) => {
          const level = has.teams.get(id);
          return (
            teams.get(id) === 'READER' &&
            (level === 'WRITER' ||
              (level === null && given.get(id) !== 'READER'))
          );
        });
        const openTeams = [...teams].filter(
          ([id, level]) =>
            !deletedTeams.has(id) &&
            (has.teams.has(id)
              ? level === 'WRITER' &&
                (has.teams.get(id) === 'READER' ||
                  (has.teams.get(id) === null &&
                    gives !== 'nothing' &&
                    given.get(id) !== level))
              : gives === 'all' ||
                reduced.has(id) ||
                (gives === 'members' &&
                  (id !== allOrgTeamId(stored.orgId) ||
                    namesAllOrgTeam(stored)))),
        );
        if (
          [
            close.userIds,
            close.teamIds,
            lower,
            lowerTeams,
            open,
            openTeams,
          ].every((list) => list.length === 0)
        ) {
          return;
        }

        const due = (role: KbRole): string[] =>
          open.filter(([, r]) => r === role).map(([id]) => id);
        const grant = async (ids: string[], role: KbRole): Promise<void> => {
          if (role !== 'OWNER') {
            for (const id of ids) {
              (has.users.has(id) ? added.raised : added.userIds).add(id);
            }
          }
          await this.grantUsers(
            appConfig,
            headers,
            project._id,
            linked,
            ids,
            role,
          );
          ids.forEach((id) => given.set(id, role));
        };
        // The owner first: a collection keeps one. Then less access before more.
        try {
          await grant(due('OWNER'), 'OWNER');
        } catch (error) {
          if (!isRefusal(error)) throw error;
          // The connector service doesn't know them yet, as while an account is restored. They get it
          // there, or at the next sync; the others' access is still taken away.
          ownerRefused = error;
          given.set(stored.userId, 'OWNER');
          logger.warn(
            'A project owner got no access to the project files yet',
            {
              projectId: project._id,
              knowledgeBaseId: linked,
              reason: error.message,
            },
          );
        }
        const wasOwner = (id: string): boolean => has.users.get(id) === 'OWNER';
        const closed = (ids: string[]): void => {
          for (const id of ids) {
            given.delete(id);
            reduced.add(id);
          }
        };
        const take = async (userIds: string[]): Promise<void> => {
          await this.revokeGrants(appConfig, headers, linked, {
            userIds,
            teamIds: [],
          });
          closed(userIds);
        };
        const setRole = async (ids: string[], role: KbRole): Promise<void> => {
          await this.grantUsers(
            appConfig,
            headers,
            project._id,
            linked,
            ids,
            role,
          );
          for (const id of ids) {
            given.set(id, role);
            reduced.add(id);
          }
        };
        await each(
          close.userIds.filter((id) => !wasOwner(id)),
          take,
        );
        await each(close.teamIds, async (ids) => {
          await this.revokeGrants(appConfig, headers, linked, {
            userIds: [],
            teamIds: ids,
          });
          closed(ids);
        });
        // Not as a grant: one taken away since the list was read stays away.
        const lowered = await this.setTeamLevel(
          appConfig,
          stored.orgId,
          linked,
          lowerTeams,
          'READER',
          this.REVOKE_TIMEOUT_MS,
        );
        for (const id of lowered) {
          given.set(id, 'READER');
          reduced.add(id);
        }
        await each(
          lower.map(([id]) => id).filter((id) => !wasOwner(id)),
          (ids) => setRole(ids, 'READER'),
        );
        // Former owners last and alone, and only once another owner stands: the collection keeps one.
        for (const id of close.userIds.filter(wasOwner)) {
          if (ownerRefused) left.set(id, ownerRefused);
          else await each([id], take);
        }
        for (const [id, role] of lower.filter(([who]) => wasOwner(who))) {
          if (ownerRefused) left.set(id, ownerRefused);
          else {
            await each([id], (ids) => setRole(ids, role));
          }
        }
        const done = (ids: string[]): number =>
          ids.filter((id) => !left.has(id)).length;
        taken.users += done(close.userIds);
        taken.teams += done(close.teamIds);
        taken.lowered +=
          done(lower.map(([id]) => id)) +
          lowerTeams.filter((id) => has.teams.get(id) === 'WRITER').length;
        // One the collection can't find holds up nobody else.
        await each(due('READER'), (ids) => grant(ids, 'READER'));
        await each(due('WRITER'), (ids) => grant(ids, 'WRITER'));
        for (const [id, level] of openTeams) {
          (has.teams.has(id) ? added.raisedTeams : added.teamIds).add(id);
          const exists = await this.grantTeam(
            appConfig,
            headers,
            project._id,
            linked,
            id,
            level,
          );
          given.set(id, level);
          if (!exists) deletedTeams.add(id);
        }
      }
      const [refusal] = left.values();
      throw refusal ?? new Error('The access kept changing');
    } catch (error) {
      if (kbId) {
        await this.takeBackAdded(appConfig, headers, project, kbId, added);
      }
      throw filesNotUpToDate(project, error, kbId);
    } finally {
      if (taken.users + taken.teams + taken.lowered > 0) {
        logger.info('Access to project files taken away', {
          projectId: project._id,
          knowledgeBaseId: kbId,
          ...taken,
        });
      }
    }
  }

  /**
   * After a sync that could not finish: what it added may be older than the
   * stored project. Keeps only what the project gives now. When that can't be
   * read, only those who had access before keep it. Doesn't throw; the sync's
   * own error is the answer.
   */
  private static async takeBackAdded(
    appConfig: AppConfig,
    headers: Record<string, string>,
    { _id: projectId, orgId }: ProjectDto,
    kbId: string,
    added: Record<
      'userIds' | 'raised' | 'teamIds' | 'raisedTeams',
      Set<string>
    >,
  ): Promise<void> {
    const { userIds, raised, teamIds, raisedTeams } = added;
    if (userIds.size + raised.size + teamIds.size + raisedTeams.size === 0)
      return;
    const stored = await getProjectRepository()
      .getLive(projectId)
      .catch(() => null);
    const keep = new Set<string>();
    const teamsNow = stored ? memberGrantBuckets(stored).teams : undefined;
    if (stored) {
      const now = memberGrantBuckets(stored);
      for (const id of [
        stored.userId,
        ...now.editorUserIds,
        ...now.viewerUserIds,
        ...now.teams.keys(),
      ]) {
        keep.add(id);
      }
    }
    const drop = (ids: Set<string>): string[] =>
      [...ids].filter((id) => !keep.has(id));
    // One by one: a person who is gone refuses the whole request, and must not keep the others' access.
    const people = [...drop(userIds), ...(stored ? drop(raised) : [])];
    const requests = [
      {
        userIds: [],
        teamIds: [...drop(teamIds), ...(stored ? drop(raisedTeams) : [])],
      },
      ...people.map((id) => ({ userIds: [id], teamIds: [] })),
    ];
    await this.takeBack(appConfig, headers, projectId, kbId, requests);
    // A team that keeps its access keeps only what the project gives it now; read it, when that isn't known.
    const lowerTeams = [...raisedTeams, ...(stored ? teamIds : [])].filter(
      (id) => (stored ? teamsNow?.get(id) === 'READER' : true),
    );
    let lowered: string[] = [];
    try {
      lowered = await this.setTeamLevel(
        appConfig,
        orgId,
        kbId,
        lowerTeams,
        'READER',
        this.REVOKE_TIMEOUT_MS,
      );
    } catch {
      this.notTakenBack(projectId, kbId);
    }
    await this.giveToThoseNamedMeanwhile(
      appConfig,
      headers,
      projectId,
      kbId,
      people,
      requests[0]?.teamIds ?? [],
      lowered,
    );
  }

  private static notTakenBack(projectId: string, kbId: string): void {
    logger.error('Access just given to project files could not be taken back', {
      projectId,
      knowledgeBaseId: kbId,
    });
  }

  /** Each request on its own, so that one refused holds up no other. Doesn't throw. */
  private static async takeBack(
    appConfig: AppConfig,
    headers: Record<string, string>,
    projectId: string,
    kbId: string,
    requests: Array<{ userIds: string[]; teamIds: string[] }>,
  ): Promise<void> {
    for (const body of requests) {
      try {
        await this.closeTo(appConfig, headers, kbId, body);
      } catch {
        this.notTakenBack(projectId, kbId);
      }
    }
  }

  /**
   * Of those whose access was just taken back, the ones a save stored meanwhile: that save found the access there and gave
   * none. Each alone, so that one who is refused holds up no other. The project is read again after the grants, and who it
   * gives less by then is taken off again; it ends with taking away, never with a grant that nobody compared. Noted first,
   * as every grant, so that one the project doesn't give later is taken away. Doesn't throw.
   *
   * `loweredTeams` still read the files: of them only those that may edit by now get anything.
   */
  private static async giveToThoseNamedMeanwhile(
    appConfig: AppConfig,
    headers: Record<string, string>,
    projectId: string,
    kbId: string,
    userIds: string[],
    closedTeams: string[],
    loweredTeams: string[],
  ): Promise<void> {
    const reads = new Set(loweredTeams);
    const teamIds = [...closedTeams, ...loweredTeams];
    const namedNow = async (): Promise<Map<string, KbRole>> => {
      const stored = await getProjectRepository().getLive(projectId);
      if (!stored || stored.linkedKnowledgeBaseId !== kbId) return new Map();
      const now = memberGrantBuckets(stored);
      return new Map<string, KbRole>([
        ...now.teams,
        ...now.viewerUserIds.map((id) => [id, 'READER'] as const),
        ...now.editorUserIds.map((id) => [id, 'WRITER'] as const),
        [stored.userId, 'OWNER'],
      ]);
    };
    const failed = (error: unknown): void => {
      logger.error(
        'Access to project files that a save gave meanwhile could not be given again',
        {
          projectId,
          knowledgeBaseId: kbId,
          error: error instanceof Error ? error.message : String(error),
        },
      );
    };
    const isTeam = (id: string): boolean => teamIds.includes(id);
    let due = [...userIds, ...teamIds];
    for (let pass = 1; due.length > 0 && pass <= this.SYNC_PASSES; pass++) {
      const given = new Map<string, KbRole>();
      try {
        const named = await namedNow();
        for (const id of due) {
          const role = named.get(id);
          if (!role || (role === 'READER' && reads.has(id))) continue;
          // Before it is sent: one whose answer is lost may stand.
          given.set(id, role);
          reads.delete(id);
          try {
            if (isTeam(id)) {
              await this.grantTeam(
                appConfig,
                headers,
                projectId,
                kbId,
                id,
                role === 'WRITER' ? 'WRITER' : 'READER',
              );
            } else {
              await this.grantUsers(
                appConfig,
                headers,
                projectId,
                kbId,
                [id],
                role,
              );
            }
          } catch (error) {
            if (!isRefusal(error)) throw error;
            given.delete(id);
            failed(error);
          }
        }
      } catch (error) {
        failed(error);
      }
      if (given.size === 0) return;
      // Unread, it gives nothing: access that can't be compared is not left standing.
      const now = await namedNow().catch(() => new Map<string, KbRole>());
      const rankNow = (id: string): number =>
        KB_ROLE_RANK[now.get(id) ?? ''] ?? 0;
      // Also those it gives more by now: their save's grant may have come before the one sent here.
      due = [...given]
        .filter(([id, role]) => rankNow(id) !== KB_ROLE_RANK[role])
        .map(([id]) => id);
      const less = due.filter(
        (id) => rankNow(id) < (KB_ROLE_RANK[given.get(id) ?? ''] ?? 0),
      );
      await this.takeBack(
        appConfig,
        headers,
        projectId,
        kbId,
        less.map((id) =>
          isTeam(id)
            ? { userIds: [], teamIds: [id] }
            : { userIds: [id], teamIds: [] },
        ),
      );
    }
  }

  /** After a failure that may have left more access than the project gives. Doesn't throw: that failure is the answer. */
  private static async checkLater(
    project: ProjectDto,
    owners: Set<string>,
  ): Promise<void> {
    for (const id of owners) {
      this.reconciledOwners.delete(`${project.orgId}:${id}`);
    }
    try {
      await markAccess(project._id);
    } catch {
      logger.error(
        "Access to project files is not checked again before the owner's next list of projects",
        { projectId: project._id },
      );
    }
  }

  /**
   * After a removal is stored, since a sync that was under way may have given
   * the access back. A caller who is not the project's owner, as they left or
   * the project went back to its former owner meanwhile, closes it to the
   * removed member only, never to themselves for having been the owner. A member
   * who was added again keeps the access. A caller who has no access to the
   * collection any more can't close it: that is an error, not a success.
   */
  static async closeToRemovedMember(
    appConfig: AppConfig,
    headers: Record<string, string>,
    project: ProjectDto,
    callerUserId: string,
    memberId: string,
    memberType: 'user' | 'team',
  ): Promise<void> {
    if (callerUserId === project.userId) {
      await this.syncMemberPermissions(appConfig, headers, project, 'nothing');
      return;
    }
    const owners = new Set([project.userId]);
    try {
      const stored = await getProjectRepository().getLive(project._id);
      if (stored) owners.add(stored.userId);
      const isMember = stored?.members.some(
        (m) =>
          (m.principalType === 'team') === (memberType === 'team') &&
          m.principalId === memberId,
      );
      if (isMember || stored?.userId === memberId) return;
      const kbId = (stored ?? project).linkedKnowledgeBaseId;
      if (!kbId) return;
      const isTeam = memberType === 'team';
      const body = {
        userIds: isTeam ? [] : [memberId],
        teamIds: isTeam ? [memberId] : [],
      };
      // Somebody who left has no access to read the list with, and that is what they asked for.
      const leaving = !isTeam && memberId === callerUserId;
      if (leaving) await this.revokeGrants(appConfig, headers, kbId, body);
      else await this.closeTo(appConfig, headers, kbId, body);
    } catch (error) {
      const failure = filesNotUpToDate(
        project,
        error,
        undefined,
        [401, 403, 404],
      );
      await this.checkLater(project, owners);
      throw failure;
    }
  }

  /** Collections, with the teams that may change them, whose grants were seen to name a level since this server started. */
  private static readonly levelledTeams = new Set<string>();
  /** For opening a project: the page waits for it, so it is short. Lowering in a save waits as long as any other removal. */
  private static readonly TEAM_LEVEL_TIMEOUT_MS = 3_000;
  /** The most the connectors service takes in one request (`ProjectFilesTeamLevelRequest`). */
  private static readonly TEAMS_A_REQUEST = 500;

  /**
   * Gives a team that the stored project says may edit what it is due, where its
   * grant on the files names no level yet: such a grant, made before levels were
   * stored, only reads. Anybody opening the project starts it, and it is made with
   * the service's own right for this organization, so it needs no owner who is
   * active; what it gives comes from the stored project alone. It adds no grant,
   * changes none that names a level, and leaves the organization's team alone.
   * Never throws: on a failure the team goes on reading, and the next opening
   * tries again.
   */
  static async giveTeamsTheirLevel(
    appConfig: AppConfig,
    project: ProjectDto,
  ): Promise<void> {
    const editorTeams = (p: ProjectDto): string[] =>
      [...memberGrantBuckets(p).teams]
        .filter(([, level]) => level === 'WRITER')
        .map(([id]) => id)
        .sort();
    const keyOf = (p: ProjectDto): string =>
      [p.linkedKnowledgeBaseId, ...editorTeams(p)].join(' ');
    if (
      (project.linkedKnowledgeBaseId ?? '') === '' ||
      editorTeams(project).length === 0
    )
      return;
    if (this.levelledTeams.has(keyOf(project))) return;
    try {
      // This raises a level: noted first, so that one a later save doesn't give is lowered also after a restart.
      await markAccess(project._id);
      const stored = await getProjectRepository().getLive(project._id);
      const kbId = stored?.linkedKnowledgeBaseId ?? '';
      if (!stored || kbId === '' || stored.orgId !== project.orgId) return;
      const teamIds = editorTeams(stored);
      if (teamIds.length === 0) return;
      const changed = await this.setTeamLevel(
        appConfig,
        stored.orgId,
        kbId,
        teamIds,
        'WRITER',
      );
      if (changed.length > 0) {
        // A sharing change stored meanwhile may have read the grants before this one was made.
        const now = await getProjectRepository()
          .getLive(project._id)
          .catch(() => null);
        const still = now ? editorTeams(now) : [];
        const lost = changed.filter((id) => !still.includes(id));
        if (lost.length > 0) {
          await this.setTeamLevel(
            appConfig,
            stored.orgId,
            kbId,
            lost,
            'READER',
          );
        }
        logger.info('Teams were given their access to project files', {
          projectId: project._id,
          knowledgeBaseId: kbId,
          teams: changed.length - lost.length,
        });
        if (lost.length > 0) return;
      }
      this.levelledTeams.add(keyOf(stored));
    } catch (error) {
      logger.warn('Teams of a project keep reading its files for now', {
        projectId: project._id,
        knowledgeBaseId: project.linkedKnowledgeBaseId,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }

  /** The teams whose grant it changed. */
  private static async setTeamLevel(
    appConfig: AppConfig,
    orgId: string,
    kbId: string,
    teamIds: string[],
    role: TeamLevel,
    timeoutMs = this.TEAM_LEVEL_TIMEOUT_MS,
  ): Promise<string[]> {
    const token = new AuthTokenService(
      appConfig.jwtSecret,
      appConfig.scopedJwtSecret,
    ).generateScopedToken(
      { orgId, scopes: [TokenScopes.PROJECT_FILES_LEVEL] },
      '1m',
    );
    const changed: string[] = [];
    for (let i = 0; i < teamIds.length; i += this.TEAMS_A_REQUEST) {
      const response = await executeConnectorCommand<{
        changedTeams?: string[];
      }>(
        `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/internal/team-level`,
        HttpMethod.POST,
        { authorization: `Bearer ${token}` },
        { teamIds: teamIds.slice(i, i + this.TEAMS_A_REQUEST), role },
        { timeoutMs, retries: 1 },
      );
      if (response.statusCode !== 200) {
        throw handleBackendError(
          response,
          'update team access to project files',
          { credential: 'service' },
        );
      }
      changed.push(...(response.data?.changedTeams ?? []));
    }
    return changed;
  }

  /** Owners whose projects' grants were checked since this server started. */
  private static readonly reconciledOwners = new Set<string>();

  /**
   * Takes away what the projects of the caller don't give, archived ones too, once
   * per server start. A grant left by an earlier release would otherwise stay
   * until the owner opens that project.
   */
  static async reconcileOwnedOnce(
    appConfig: AppConfig,
    headers: Record<string, string>,
    orgId: string,
    ownerId: string,
  ): Promise<void> {
    const owner = `${orgId}:${ownerId}`;
    if (this.reconciledOwners.has(owner)) return;
    this.reconciledOwners.add(owner);
    let checked = true;
    try {
      const limit = 100;
      for (let skip = 0, total = 1; skip < total; skip += limit) {
        const page = await getProjectRepository().list(orgId, ownerId, {
          scope: 'mine',
          includeArchived: true,
          teamIds: [],
          skip,
          limit,
        });
        total = page.total;
        for (const project of page.rows) {
          if (!project.linkedKnowledgeBaseId) continue;
          checked =
            (await this.bringAccessUpToDate(
              appConfig,
              headers,
              project,
              'nothing',
              ownerId,
              new Set(),
            ).then(
              () => true,
              () => false,
            )) && checked;
        }
      }
    } catch (error) {
      checked = false;
      logger.warn('Could not list the projects whose grants to check', {
        error: error instanceof Error ? error.message : String(error),
      });
    }
    // An outage or a refusal: the next list of projects tries again.
    if (!checked) this.reconciledOwners.delete(owner);
  }

  /** How long a read or a change of the access may wait on the connectors service. */
  static readonly REVOKE_TIMEOUT_MS = 30_000;

  /**
   * Takes the access away and makes sure of it: the connector service answers
   * 404 when nobody named has access, but also when the caller has none.
   */
  private static async closeTo(
    appConfig: AppConfig,
    headers: Record<string, string>,
    kbId: string,
    body: { userIds: string[]; teamIds: string[] },
  ): Promise<void> {
    if (await this.revokeGrants(appConfig, headers, kbId, body)) return;
    // Only somebody with access can read the list.
    const has = await this.listGrants(appConfig, headers, kbId);
    if (
      body.userIds.some((id) => has.users.has(id)) ||
      body.teamIds.some((id) => has.teams.has(id))
    ) {
      throw new InternalServerError(
        'The access to a project knowledge base was not taken away',
      );
    }
  }

  /** False when the connector service answers 404. */
  private static async revokeGrants(
    appConfig: AppConfig,
    headers: Record<string, string>,
    kbId: string,
    body: { userIds: string[]; teamIds: string[] },
  ): Promise<boolean> {
    if (body.userIds.length + body.teamIds.length === 0) return true;
    // Bounded: a user delete waits on this, and an unreachable connectors service must fail the delete so it can be retried.
    const response = await executeConnectorCommand(
      `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}/permissions`,
      HttpMethod.DELETE,
      grantHeaders(appConfig, headers),
      { ...body, byProject: true },
      { timeoutMs: ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS },
    );
    if (response.statusCode !== 200 && response.statusCode !== 404) {
      throw handleBackendError(
        response,
        'revoke project knowledge base permission',
      );
    }
    return response.statusCode === 200;
  }

  /** Revokes one principal's KB permission. No-op if the project has no linked KB yet, or if the principal never had a KB-level permission (upstream 404). */
  static async revokePrincipalPermission(
    appConfig: AppConfig,
    headers: Record<string, string>,
    project: ProjectDto,
    principalId: string,
    principalType: 'user' | 'team',
  ): Promise<void> {
    const kbId = project.linkedKnowledgeBaseId;
    if (!kbId) return;
    await this.revokeGrants(
      appConfig,
      headers,
      kbId,
      principalType === 'team'
        ? { userIds: [], teamIds: [principalId] }
        : { userIds: [principalId], teamIds: [] },
    );
  }

  /** Revokes the `all_{orgId}` team's READER edge before a project's `visibility` changes away from `'org'`. */
  static async revokeOrgVisibility(
    appConfig: AppConfig,
    headers: Record<string, string>,
    project: ProjectDto,
  ): Promise<void> {
    await this.revokePrincipalPermission(
      appConfig,
      headers,
      project,
      allOrgTeamId(project.orgId),
      'team',
    );
  }

  /** Deletes the project's linked KB (cascades its records/vectors upstream) — idempotent; a 404 (already gone) is treated as success so a retried `softDelete` never fails on this step. No-op without a linked KB. */
  static async deleteLinkedKb(
    appConfig: AppConfig,
    headers: Record<string, string>,
    project: ProjectDto,
  ): Promise<void> {
    const kbId = project.linkedKnowledgeBaseId;
    if (!kbId) return;
    const response = await executeConnectorCommand(
      `${appConfig.connectorBackend}/api/v1/kb/${encodeURIComponent(kbId)}`,
      HttpMethod.DELETE,
      headers,
    );
    if (response.statusCode !== 200 && response.statusCode !== 404) {
      throw handleBackendError(response, 'delete project knowledge base');
    }
  }
}

export default ProjectKnowledgeBaseService;
