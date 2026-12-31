import { Response, NextFunction } from 'express';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';
import { AppConfig } from '../../tokens_manager/config/config';
import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { handleBackendError } from '../../../libs/errors/backend-error';
import {
  BadGatewayError,
  BadRequestError,
  ForbiddenError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { BaseError, withCause } from '../../../libs/errors/base.error';
import {
  markClientSafe,
  serverFailureMessage,
} from '../../../libs/errors/reader-friendly';
import {
  withDisplayTitle,
  withoutOwnerOnlyFields,
} from '../../enterprise_search/utils/utils';
import {
  CreateProjectInput,
  ProjectService,
  UpdateProjectInput,
} from '../services/project.service';
import {
  ProjectKnowledgeBaseService,
  ProjectSharingChangedError,
} from '../services/project-kb.service';
import { assertExpected } from '../../../libs/repositories/project/expected';
import type { ProjectPatch } from '../../../libs/repositories/project/types';
import { IProject, ProjectDto, ProjectRole } from '../types/project.interfaces';
import {
  resolveCallerTeamIds,
  resolveTeamUserIds,
} from '../utils/team-membership';
import {
  assertSourcesOpen,
  sourcesToSave,
  withOpenableSourceNames,
} from '../utils/source-names';
import { toolsToSave, withVisibleTools } from '../utils/project-tools';
import { markAccess } from '../services/project-access-mark';
import {
  conversationContextOf,
  listScopeOf,
} from '../../enterprise_search/services/conversation/http/conversation-context';
import {
  getConversationRepository,
  type ConversationListSection,
} from '../../../libs/repositories/conversation';
import {
  conversationExtensions,
  ProjectSettingsExtension,
} from '../../enterprise_search/services/conversation/conversation-extensions';
import {
  PROJECT_ARCHIVED,
  PROJECT_DELETED,
  PROJECT_MEMBER_ADDED,
  PROJECT_MEMBER_REMOVED,
  PROJECT_UNARCHIVED,
  notifyProjectUsers,
  projectTeamIds,
  projectUserIds,
} from '../../notification/registry/project-events';

/** A project as the caller sees it (their own pin, their role), for JSON responses. */
function projectWithRole(
  project: ProjectDto,
  role: ProjectRole,
  userId: string,
): Omit<IProject, 'pinnedBy'> & { role: ProjectRole } {
  return { ...ProjectService.toCallerView(project, userId), role };
}

/** The projects with only the sources and tools the caller can see. */
const shownProjects = async <
  P extends Pick<
    ProjectDto,
    '_id' | 'knowledgeScope' | 'appliedFilters' | 'tools'
  >,
>(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  projects: P[],
): Promise<P[]> =>
  withVisibleTools(
    appConfig,
    req,
    await withOpenableSourceNames(appConfig, req, orgId, projects),
  );

/** `projectWithRole`, as `shownProjects` shows it. */
async function shownProject(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  project: ProjectDto,
  role: ProjectRole,
): Promise<Omit<IProject, 'pinnedBy'> & { role: ProjectRole }> {
  const [shown] = await shownProjects(appConfig, req, orgId, [project]);
  return projectWithRole(shown ?? project, role, req.user?.userId as string);
}

type ProjectRouteHandler = (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

export const createProject =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const input = req.body as CreateProjectInput;
      await assertSourcesOpen(appConfig, req, orgId, input);
      const tools =
        input.tools &&
        (await toolsToSave(
          appConfig,
          req,
          { _id: undefined, tools: [] },
          input.tools,
        ));
      const project = await ProjectService.create(orgId, userId, {
        ...input,
        ...(tools && { tools }),
      });
      res
        .status(201)
        .json({ project: projectWithRole(project, 'owner', userId) });
    } catch (error) {
      next(error);
    }
  };

/**
 * A save's source and tool lists as they are to be stored (`sourcesToSave`, `toolsToSave`), with what was read for
 * them: the store writes only while that still stands.
 */
async function resolveLists(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  orgId: string,
  projectId: string,
  callerTeamIds: string[],
  {
    removeSources,
    removeTools,
    ...patch
  }: UpdateProjectInput & {
    removeSources?: string[];
    removeTools?: string[];
  },
): Promise<{
  patch: UpdateProjectInput;
  expected?: ProjectPatch;
  ignored: string[];
}> {
  if (
    !patch.knowledgeScope &&
    !patch.appliedFilters &&
    !patch.tools &&
    !removeSources?.length &&
    !removeTools?.length
  ) {
    return { patch, ignored: [] };
  }
  const { project } = await ProjectService.assertAccess(
    orgId,
    req.user?.userId as string,
    projectId,
    'editor',
    callerTeamIds,
  );
  const { changes, ignored } = await sourcesToSave(
    appConfig,
    req,
    orgId,
    project,
    {
      knowledgeScope: patch.knowledgeScope,
      appliedFilters: patch.appliedFilters,
      removeSources,
    },
  );
  const tools =
    patch.tools || removeTools?.length
      ? await toolsToSave(appConfig, req, project, patch.tools, removeTools)
      : undefined;
  return {
    patch: { ...patch, ...changes, ...(tools && { tools }) },
    expected: {
      ...(changes.knowledgeScope && { knowledgeScope: project.knowledgeScope }),
      ...(changes.appliedFilters && { appliedFilters: project.appliedFilters }),
      ...(tools && { tools: project.tools }),
    },
    ignored,
  };
}

export const listProjects =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      // ValidationMiddleware replaces req.query with the Zod-parsed/coerced
      // result, so page/limit are already numbers and includeArchived a boolean.
      const { page, limit, search, scope, includeArchived, isArchived } =
        req.query as unknown as {
          page: number;
          limit: number;
          search?: string;
          scope: 'mine' | 'shared' | 'all';
          includeArchived: boolean;
          isArchived?: boolean;
        };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const { projects, totalCount } = await ProjectService.list(
        orgId,
        userId,
        {
          page,
          limit,
          search,
          scope,
          includeArchived,
          isArchived,
          visibleConversations: listScopeOf(req),
        },
        callerTeamIds,
      );
      // In the background: it never throws, and the list must not wait for it.
      void ProjectKnowledgeBaseService.reconcileOwnedOnce(
        appConfig,
        req.headers as Record<string, string>,
        orgId,
        userId,
      );
      res.status(200).json({
        projects: await shownProjects(appConfig, req, orgId, projects),
        pagination: {
          page,
          limit,
          totalCount,
          totalPages: Math.ceil(totalCount / limit),
        },
      });
    } catch (error) {
      next(error);
    }
  };

export const getProjectById =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const { role, project } = await ProjectService.assertAccess(
        orgId,
        userId,
        projectId,
        'viewer',
        callerTeamIds,
      );
      // Before the answer: the page offers what the project says, so the files must too.
      await ProjectKnowledgeBaseService.giveTeamsTheirLevel(appConfig, project);
      // The Files area opens with the project. In the background: the owner must
      // not wait for it, and a failure is logged there.
      if (role === 'owner') {
        void ProjectKnowledgeBaseService.syncMemberPermissions(
          appConfig,
          req.headers as Record<string, string>,
          project,
          'nothing',
        ).catch(() => undefined);
      }
      res.status(200).json({
        project: await shownProject(appConfig, req, orgId, project, role),
      });
    } catch (error) {
      next(error);
    }
  };

/**
 * The save to private failed after the organization's access to the files was taken away. It is not given back here:
 * another save may have made the project private meanwhile, and a grant that lands after that one would open its files.
 * Another save may have given it back as well: the message says what may be, and what sets it right either way.
 */
function closedToOrg(error: unknown): unknown {
  // Deleted meanwhile, or the caller owns it no more: nothing here is theirs to share again.
  if (error instanceof NotFoundError || error instanceof ForbiddenError) {
    return error;
  }
  const files =
    "Your organization may not be able to open the project's files now. To set this right, limit the project to the people it's shared with, then share it with your organization again if they should open it.";
  if (error instanceof BaseError && error.statusCode < 500) {
    error.message = `${error.message} ${files}`;
    return error;
  }
  return withCause(
    markClientSafe(
      new ServiceUnavailableError(
        `The sharing change could not be completed. ${files}`,
      ),
    ),
    error,
  );
}

export const updateProject =
  (
    appConfig: AppConfig,
    settings?: ProjectSettingsExtension,
  ): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const { patch, expected, ignored } = await resolveLists(
        appConfig,
        req,
        orgId,
        projectId,
        callerTeamIds,
        req.body as UpdateProjectInput,
      );
      const headers = req.headers as Record<string, string>;
      let closed = false;
      let closing: ProjectDto | undefined;
      // Narrower visibility is committed only after the org grant is gone.
      // Revoke first: a failed KB call must leave the project still org-wide.
      // Owner check here so a non-owner cannot drop the grant and then bounce
      // off update's own owner gate.
      if (patch.visibility === 'private') {
        const { role: currentRole, project: current } =
          await ProjectService.assertAccess(
            orgId,
            userId,
            projectId,
            'editor',
            callerTeamIds,
          );
        if (currentRole !== 'owner') {
          throw new ForbiddenError(
            'Only the project owner can change sharing settings',
          );
        }
        // update() refuses archived projects. Check first so a failed save
        // cannot leave the org grant already gone. The same for a list that
        // somebody else changed since it was read.
        ProjectService.assertNotArchived(current);
        if (expected) assertExpected(current, expected);
        // Noted before it is stored: the first file may link a collection meanwhile, or this server may stop.
        await markAccess(projectId);
        closing = current;
        if (current.linkedKnowledgeBaseId && current.visibility === 'org') {
          await ProjectKnowledgeBaseService.revokeOrgVisibility(
            appConfig,
            headers,
            current,
          );
          closed = true;
        }
      }
      let project: ProjectDto;
      try {
        project = await ProjectService.update(
          orgId,
          userId,
          projectId,
          patch,
          callerTeamIds,
          await settings?.forUpdate(req),
          expected,
        );
      } catch (error) {
        // It may be stored all the same, with only its answer lost. This takes away what the stored project doesn't
        // give and never gives anything; a failure is logged there, and the save's own error stays the answer.
        if (closing) {
          await ProjectKnowledgeBaseService.syncMemberPermissions(
            appConfig,
            headers,
            closing,
            'nothing',
          ).catch(() => undefined);
        }
        throw closed ? closedToOrg(error) : error;
      }
      const role = ProjectService.computeRole(
        project,
        userId,
        orgId,
        callerTeamIds,
      );
      // Now that it is stored, also when the visibility was the same before:
      // another save may have changed the access meanwhile, or left it unfinished.
      if (patch.visibility) {
        await ProjectKnowledgeBaseService.syncMemberPermissions(
          appConfig,
          headers,
          project,
        );
      }
      res.status(200).json({
        project: await shownProject(appConfig, req, orgId, project, role),
        // The ids left out because the caller can't open them, whatever the reason.
        ...(ignored.length > 0 && { ignoredSources: ignored }),
      });
    } catch (error) {
      next(error);
    }
  };

/**
 * DELETE /:projectId — deletes the linked hidden Collection *before*
 * soft-deleting the project (mirrors `ProjectService.softDelete`'s own
 * "unlink before mark-deleted" ordering): a crash between the two steps
 * leaves an active project pointing at an already-deleted KB, which
 * `ensureLinkedKb`'s self-heal recreates on next use, rather than an
 * inaccessible deleted project holding an orphaned KB forever.
 */
export const deleteProject =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const project = await ProjectService.loadForDelete(
        orgId,
        userId,
        projectId,
      );
      if (project) {
        await ProjectKnowledgeBaseService.deleteLinkedKb(
          appConfig,
          req.headers as Record<string, string>,
          project,
        );
        await ProjectService.softDelete(orgId, userId, projectId);
        void resolveTeamUserIds(req, appConfig, projectTeamIds(project)).then(
          (teamMembers) =>
            notifyProjectUsers(
              PROJECT_DELETED,
              orgId,
              project,
              [...projectUserIds(project), ...teamMembers],
              userId,
            ),
        );
      }
      res.status(200).json({ message: 'Project deleted successfully' });
    } catch (error) {
      next(error);
    }
  };

/** The janitor's purge of the token's organisation's deleted projects past the grace window. */
export const purgeDeletedProjectsInternal = async (
  req: AuthenticatedServiceRequest,
  res: Response,
  next: NextFunction,
): Promise<void> => {
  try {
    const orgId = req.tokenPayload?.orgId as string | undefined;
    if (!orgId) throw new BadRequestError('Organization ID is required');
    const body = req.body as {
      deletedBefore: number;
      deletedSince: number | null;
      limit: number;
      dryRun: boolean;
    };
    const result = await ProjectService.purgeDeleted(orgId, {
      deletedBefore: new Date(body.deletedBefore),
      deletedSince:
        body.deletedSince === null ? null : new Date(body.deletedSince),
      limit: body.limit,
      dryRun: body.dryRun,
    });
    res.status(HTTP_STATUS.OK).json(result);
  } catch (error) {
    next(error);
  }
};

export const archiveProject =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const project = await ProjectService.setArchived(
        orgId,
        userId,
        projectId,
        true,
        callerTeamIds,
      );
      const role = ProjectService.computeRole(
        project,
        userId,
        orgId,
        callerTeamIds,
      );
      void resolveTeamUserIds(req, appConfig, projectTeamIds(project)).then(
        (teamMembers) =>
          notifyProjectUsers(
            PROJECT_ARCHIVED,
            orgId,
            project,
            [...projectUserIds(project), ...teamMembers],
            userId,
          ),
      );
      res.status(200).json({
        project: await shownProject(appConfig, req, orgId, project, role),
      });
    } catch (error) {
      next(error);
    }
  };

export const unarchiveProject =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const project = await ProjectService.setArchived(
        orgId,
        userId,
        projectId,
        false,
        callerTeamIds,
      );
      const role = ProjectService.computeRole(
        project,
        userId,
        orgId,
        callerTeamIds,
      );
      void resolveTeamUserIds(req, appConfig, projectTeamIds(project)).then(
        (teamMembers) =>
          notifyProjectUsers(
            PROJECT_UNARCHIVED,
            orgId,
            project,
            [...projectUserIds(project), ...teamMembers],
            userId,
          ),
      );
      res.status(200).json({
        project: await shownProject(appConfig, req, orgId, project, role),
      });
    } catch (error) {
      next(error);
    }
  };

export const pinProject =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const project = await ProjectService.setPinned(
        orgId,
        userId,
        projectId,
        true,
        callerTeamIds,
      );
      const role = ProjectService.computeRole(
        project,
        userId,
        orgId,
        callerTeamIds,
      );
      res.status(200).json({
        project: await shownProject(appConfig, req, orgId, project, role),
      });
    } catch (error) {
      next(error);
    }
  };

export const unpinProject =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const project = await ProjectService.setPinned(
        orgId,
        userId,
        projectId,
        false,
        callerTeamIds,
      );
      const role = ProjectService.computeRole(
        project,
        userId,
        orgId,
        callerTeamIds,
      );
      res.status(200).json({
        project: await shownProject(appConfig, req, orgId, project, role),
      });
    } catch (error) {
      next(error);
    }
  };

/**
 * GET /:projectId/conversations — chat + agent sessions in this project that
 * the caller may see: rows they own, rows shared with them by name, and rows
 * with `projectVisibility: 'project'`, as the conversation guard's list filter
 * lets them.
 * Access to the project is asserted first; another member's private chat is
 * listed only for the people it is shared with.
 */
export const getProjectConversations =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const lists = conversationExtensions().lists;
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      await ProjectService.assertAccess(
        orgId,
        userId,
        projectId,
        'viewer',
        callerTeamIds,
      );

      const { page, limit, section } = req.query as unknown as {
        page: number;
        limit: number;
        section?: ConversationListSection;
      };
      const skip = (page - 1) * limit;

      const ctx = conversationContextOf(req);
      const { rows: conversations, total: totalCount } =
        await getConversationRepository().listConversations({
          orgId,
          userId,
          scope: listScopeOf(req),
          // As the spec says and the main list does: an archived chat is in Archived chats, not the project's lists.
          archived: 'no',
          projectFilter: { kind: 'project', id: projectId },
          ...(section && { section }),
          sort: { lastActivityAt: -1, _id: -1 },
          skip,
          limit,
          countCap: 0,
          editionSelect: lists.select(ctx),
        });

      const [access, decorate] = await Promise.all([
        lists.accessViews(ctx, conversations),
        lists.rowDecorator(ctx, conversations),
      ]);
      const viewOf = (id: unknown): ReturnType<typeof access.get> =>
        access.get(String(id));
      res.status(200).json({
        conversations: conversations.map((row) => {
          const view = viewOf(row._id);
          return decorate({
            ...lists.redactRecipients(
              ctx,
              withDisplayTitle(
                row.userId === userId
                  ? conversationExtensions().views.viewRunFailures(row, userId)
                  : withoutOwnerOnlyFields(row),
                row,
                userId,
              ),
            ),
            ...(view && { access: view }),
          });
        }),
        pagination: {
          page,
          limit,
          totalCount,
          totalPages: Math.ceil(totalCount / limit),
        },
      });
    } catch (error) {
      next(error);
    }
  };

export const listProjectMembers =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const members = await ProjectService.listMembers(
        orgId,
        userId,
        projectId,
        callerTeamIds,
      );
      res.status(200).json({ members });
    } catch (error) {
      next(error);
    }
  };

/**
 * True when `teamId` names a team that exists in this org's graph (Python `entity/team/{id}`), false only on a 404.
 * Any other answer is not "Team not found": it is mapped like every upstream answer (`handleBackendError`), so a 403
 * (a token without `team:read`), a 401 or a 429 (with its Retry-After) keeps its status, a 5xx is a 502
 * (`upstream_5xx`), a non-JSON 2xx answer (a proxy's page) is a 502, and no answer is a 503 / 504.
 */
async function teamExists(
  appConfig: AppConfig,
  req: AuthenticatedUserRequest,
  teamId: string,
): Promise<boolean> {
  const command = new AIServiceCommand<unknown>({
    uri: `${appConfig.connectorBackend}/api/v1/entity/team/${encodeURIComponent(teamId)}`,
    method: HttpMethod.GET,
    headers: req.headers as Record<string, string>,
  });
  let response: Awaited<ReturnType<typeof command.execute>>;
  try {
    response = await command.execute();
  } catch (error) {
    // The body's own text never travels: JSON.parse quotes it.
    if (error instanceof SyntaxError) {
      throw markClientSafe(
        new BadGatewayError(serverFailureMessage('check the team')),
      );
    }
    throw error;
  }
  if (response.statusCode === HTTP_STATUS.OK) return true;
  if (response.statusCode === HTTP_STATUS.NOT_FOUND) return false;
  throw handleBackendError(response, 'check the team');
}

/**
 * PUT /:projectId/members — a `user` member must be a live user of this org
 * and a `team` member a team in this org's graph. Users are checked in the
 * store, not through the IAM API with the caller's token: an OAuth token or PAT
 * with project:write but no user:read made every user look missing.
 */
export const upsertProjectMembers =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const { members } = req.body as {
        members: Array<{
          principalId: string;
          principalType?: 'user' | 'team';
          role: 'viewer' | 'editor';
        }>;
      };

      const userIds = members
        .filter((member) => member.principalType !== 'team')
        .map((member) => member.principalId);
      const existingUserIds = await ProjectService.findExistingUserIds(
        orgId,
        userIds,
      );
      const missingUserId = userIds.find((id) => !existingUserIds.has(id));
      if (missingUserId) {
        throw new BadRequestError(`User not found: ${missingUserId}`);
      }
      await Promise.all(
        members
          .filter((member) => member.principalType === 'team')
          .map(async (member) => {
            if (!(await teamExists(appConfig, req, member.principalId))) {
              throw new BadRequestError(
                `Team not found: ${member.principalId}`,
              );
            }
          }),
      );

      const had = new Set<string>();
      const project = await ProjectService.upsertMembers(
        orgId,
        userId,
        projectId,
        members,
        async (previous) => {
          for (const m of previous)
            had.add(`${m.principalType ?? 'user'}:${String(m.principalId)}`);
          // A role may be lowered: noted before it is stored, as the files follow only after.
          await markAccess(projectId);
        },
      );
      await ProjectKnowledgeBaseService.syncMemberPermissions(
        appConfig,
        req.headers as Record<string, string>,
        project,
        'members',
      );

      const added = members.filter(
        (m) => !had.has(`${m.principalType ?? 'user'}:${m.principalId}`),
      );
      void resolveTeamUserIds(
        req,
        appConfig,
        added
          .filter((m) => m.principalType === 'team')
          .map((m) => m.principalId),
      ).then((teamMembers) =>
        notifyProjectUsers(
          PROJECT_MEMBER_ADDED,
          orgId,
          project,
          [
            ...added
              .filter((m) => m.principalType !== 'team')
              .map((m) => m.principalId),
            ...teamMembers,
          ],
          userId,
        ),
      );
      res.status(200).json({
        members: await ProjectService.withMemberNames(orgId, project.members),
      });
    } catch (error) {
      next(error);
    }
  };

/**
 * Closes the project's files to a member. Also when nothing was removed now: a
 * repeat by the owner or by the member themselves finishes an earlier removal.
 */
async function closeFilesToRemoved(
  appConfig: AppConfig,
  headers: Record<string, string>,
  { project, removed }: { project: ProjectDto; removed: boolean },
  userId: string,
  memberId: string,
  memberType: 'user' | 'team',
): Promise<void> {
  const isLeaving = memberType === 'user' && memberId === userId;
  if (!removed && project.userId !== userId && !isLeaving) return;
  await ProjectKnowledgeBaseService.closeToRemovedMember(
    appConfig,
    headers,
    project,
    userId,
    memberId,
    memberType,
  );
}

/**
 * DELETE /:projectId/members/:memberUserId — the owner removes a member, or a
 * member removes themselves to leave. `removed` is false when nothing matched.
 */
export const removeProjectMember =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId, memberUserId } = req.params as {
        projectId: string;
        memberUserId: string;
      };
      const { principalType } = req.query as {
        principalType?: 'user' | 'team';
      };
      const effectivePrincipalType = principalType ?? 'user';
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      const headers = req.headers as Record<string, string>;
      // When the removal can't be saved after the files were closed, the access is not given back here: another removal
      // may have finished meanwhile. Removing them again finishes it; saving their role again gives the access back.
      const { project, removed } = await ProjectService.removeMember(
        orgId,
        userId,
        projectId,
        memberUserId,
        effectivePrincipalType,
        callerTeamIds,
        async (matched) => {
          await ProjectKnowledgeBaseService.revokePrincipalPermission(
            appConfig,
            headers,
            matched,
            memberUserId,
            effectivePrincipalType,
          );
        },
      );
      // Before anyone is told.
      await closeFilesToRemoved(
        appConfig,
        headers,
        { project, removed },
        userId,
        memberUserId,
        effectivePrincipalType,
      );

      // An org-visible project stays readable by everyone, so nobody lost it.
      if (removed && project.visibility !== 'org') {
        let unsure = false;
        void Promise.all([
          effectivePrincipalType === 'team'
            ? resolveTeamUserIds(req, appConfig, [memberUserId])
            : Promise.resolve([memberUserId]),
          resolveTeamUserIds(req, appConfig, projectTeamIds(project), () => {
            unsure = true;
          }),
        ]).then(([gone, throughTeams]) => {
          // Someone may still reach it through a team that could not be listed: better silent than wrong.
          if (unsure) return undefined;
          const still = new Set([
            ...projectUserIds(project),
            ...throughTeams,
            project.userId,
          ]);
          return notifyProjectUsers(
            PROJECT_MEMBER_REMOVED,
            orgId,
            project,
            gone.filter((id) => !still.has(id)),
            userId,
          );
        });
      }
      res.status(200).json({
        members: await ProjectService.withMemberNames(orgId, project.members),
        removed,
      });
    } catch (error) {
      next(error);
    }
  };

/**
 * POST /:projectId/knowledge-base — lazily creates (or returns) the
 * project's hidden linked Collection. Editor-or-above: the Files card lets
 * editors upload, and the first upload is what normally triggers this.
 */
export const ensureProjectKnowledgeBase =
  (appConfig: AppConfig): ProjectRouteHandler =>
  async (req, res, next): Promise<void> => {
    try {
      const userId = req.user?.userId as string;
      const orgId = req.user?.orgId as string;
      const { projectId } = req.params as { projectId: string };
      const callerTeamIds = await resolveCallerTeamIds(req, appConfig);
      let kbId: string | undefined;
      for (let attempt = 1; !kbId; attempt++) {
        const { project } = await ProjectService.assertAccess(
          orgId,
          userId,
          projectId,
          'editor',
          callerTeamIds,
        );
        ProjectService.assertNotArchived(project);
        try {
          kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(
            appConfig,
            req.headers as Record<string, string>,
            orgId,
            projectId,
            userId,
            project,
          );
        } catch (error) {
          const again = error instanceof ProjectSharingChangedError;
          if (!again || attempt === 3) throw error;
        }
      }
      res.status(200).json({ kbId });
    } catch (error) {
      next(error);
    }
  };
