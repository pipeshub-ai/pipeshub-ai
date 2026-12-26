import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { handleBackendError } from '../../../libs/errors/backend-error';
import { withCause } from '../../../libs/errors/base.error';
import {
  BadGatewayError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { markClientSafe } from '../../../libs/errors/reader-friendly';
import {
  getProjectRepository,
  type ProjectDto,
} from '../../../libs/repositories/project';
import {
  getUserRepository,
  type UserPurgeState,
} from '../../../libs/repositories/user';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { Logger } from '../../../libs/services/logger.service';
import { markAccess } from '../../projects/services/project-access-mark';
import { ProjectService } from '../../projects/services/project.service';
import type { AppConfig } from '../../tokens_manager/config/config';
import { ownedProjects } from './user-lifecycle.service';

const PATH = '/api/v1/entity/internal/project-access';
const TIMEOUT_MS = 60_000;
const TOKEN_TTL = '5m';

export const PROJECT_FILE_ACCESS_NOT_ENDED =
  "We couldn't update this person's access to project files just now. Please try again in a moment.";

type ServiceConfig = Pick<
  AppConfig,
  'connectorBackend' | 'jwtSecret' | 'scopedJwtSecret'
>;

/** Their own access to one collection: the role of the grant (null: none) and whether they were a member of it. */
export interface TakenAccess {
  id: string;
  role: string | null;
  listed: boolean;
}

/** What one project gives a person on its collection. */
interface Given {
  projectId: string;
  role: 'owner' | 'WRITER' | 'READER';
}

/**
 * A person's own access to the hidden collections that hold projects' files. The connectors service takes it on a
 * service token for the person's organisation, so it never depends on what the administrator may open. Each throws
 * unless all of it is done (a connectors service without the route included): the caller stops and can be asked again.
 */
export class ProjectFileAccessService {
  /**
   * Before an account is removed, and again once it is: all but the collections of the projects they own, or handed over
   * with this removal. Those are for the hand-over, which records them for a restore. What it took, for `giveBack`.
   */
  static async endForRemoval(
    config: ServiceConfig,
    orgId: string,
    userId: string,
  ): Promise<TakenAccess[]> {
    return this.end(config, orgId, userId, { restore: false }, async () => {
      const owned = await ownedProjects(orgId, userId);
      // Read after the owned ones: a project handed over meanwhile is then in one of the two.
      const account = await getUserRepository().getAny(orgId, userId);
      // Also while a restore is open: the projects may still be the heir's.
      const handedOver =
        account?.isDeleted || account?.purge?.restoredAt !== undefined
          ? (account.purge?.handedOverProjects ?? [])
          : [];
      if (handedOver.length === 0) return owned;
      return [
        ...owned,
        ...(await getProjectRepository().listWithLinkedKb(orgId, handedOver)),
      ];
    });
  }

  /** The projects a live person owns or is listed in now: what their own access to project files comes from. */
  private static async projectsOf(
    orgId: string,
    userId: string,
  ): Promise<ProjectDto[]> {
    return [
      ...(await ownedProjects(orgId, userId)),
      ...(await ProjectService.findProjectsWithLinkedKbForUser(orgId, userId)),
    ];
  }

  /** What the projects a live person owns or is listed in give them now, by collection: `owner` for their own. */
  private static async givenNow(
    orgId: string,
    userId: string,
  ): Promise<Map<string, Given>> {
    const given = new Map<string, Given>();
    for (const project of await this.projectsOf(orgId, userId)) {
      const role = project.members.find(
        (m) => m.principalType === 'user' && m.principalId === userId,
      )?.role;
      const kbId = project.linkedKnowledgeBaseId;
      if (!kbId) continue;
      const projectId = project._id;
      if (project.userId === userId)
        given.set(kbId, { projectId, role: 'owner' });
      else if (role)
        given.set(kbId, {
          projectId,
          role: role === 'editor' ? 'WRITER' : 'READER',
        });
    }
    return given;
  }

  /**
   * After a removal that failed: while the account is still there it has again what `endForRemoval` took, as far as the
   * projects they own or are listed in give it now, and in the role they give now. Undefined `taken` is an answer that
   * never came: then what the projects they are a member of give them. Never throws: the caller is answering the
   * failure that came first. False: it could not be given back.
   * Each project is marked before (`markAccess`): when this process ends before its own check, the task's still comes.
   */
  static async giveBack(
    config: ServiceConfig,
    orgId: string,
    userId: string,
    taken: TakenAccess[] | undefined,
  ): Promise<boolean> {
    const gone = async (): Promise<boolean> =>
      (await getUserRepository().getAny(orgId, userId))?.isDeleted ?? true;
    try {
      if (taken?.length === 0 || (await gone())) return true;
      const given = await this.givenNow(orgId, userId);
      const all: TakenAccess[] = [];
      if (taken) {
        for (const access of taken) {
          const role = given.get(access.id)?.role;
          if (role === 'owner' || (role && access.role === null))
            all.push(access);
          else if (role) all.push({ ...access, role });
        }
      } else {
        for (const [id, { role }] of given)
          if (role !== 'owner') all.push({ id, role, listed: false });
      }
      const back: TakenAccess[] = [];
      for (const access of all) {
        const projectId = given.get(access.id)?.projectId;
        // Deleted since it was read: it gives nothing any more.
        if (
          projectId === undefined ||
          (await getProjectRepository().accessMark(projectId)) === undefined
        )
          continue;
        await markAccess(projectId);
        back.push(access);
      }
      if (back.length === 0) return true;
      let again: TakenAccess[];
      let removed = false;
      try {
        await this.call(config, orgId, 'give-back', { userId, taken: back });
        // Removed by another delete meanwhile. One that removes them later ends the access itself.
        removed = await gone();
        if (removed) {
          await this.endForRemoval(config, orgId, userId);
          return true;
        }
        // They left a project or have another role there since it was read: that goes again, and what is given now comes.
        // Not seen: somebody being taken out of a project right now, whose access goes before the list is saved.
        const now = await this.givenNow(orgId, userId);
        const changed = back.filter(
          ({ id }) => now.get(id)?.role !== given.get(id)?.role,
        );
        if (changed.length === 0) return true;
        again = await this.takeAgain(config, orgId, userId, changed);
      } catch (error) {
        // Not known whether it was given, or whether they still have it: it goes again, and the caller says so.
        // An owner still here keeps theirs: they would be locked out of their own project.
        const others = back.filter(
          ({ id }) => removed || given.get(id)?.role !== 'owner',
        );
        if (others.length > 0)
          await this.takeAgain(config, orgId, userId, others);
        throw error;
      }
      return await this.giveBack(config, orgId, userId, again);
    } catch (error) {
      Logger.getInstance().error(
        'Project file access of a failed removal not given back',
        { orgId, userId, error },
      );
      return false;
    }
  }

  /**
   * Takes back what was just given, by name: a project they joined or created meanwhile is not touched. A connectors
   * service from before `only` refuses the call, so the access stays as given and the caller says that it may not be right.
   */
  private static async takeAgain(
    config: ServiceConfig,
    orgId: string,
    userId: string,
    given: TakenAccess[],
  ): Promise<TakenAccess[]> {
    const only = given.map(({ id }) => id);
    const body = { userId, keep: [], only, restore: false };
    return (
      await this.call<{ taken: TakenAccess[] }>(config, orgId, 'end', body)
    ).taken;
  }

  /**
   * Before a removed account comes back: whatever no project of theirs backs. Left alone are the projects they own or
   * are listed in now, and those the restore gives back (`giveBackProjects`: the heir still owns them). `readAt` is
   * from before the account was read as removed: another invite may have restored it since, and what it was given after
   * that stays.
   */
  static async endForRestore(
    config: ServiceConfig,
    orgId: string,
    userId: string,
    purge: UserPurgeState | undefined,
    readAt: number,
  ): Promise<void> {
    const what = { restore: true, givenBefore: readAt };
    await this.end(config, orgId, userId, what, async () => {
      const projects = getProjectRepository();
      const kept: ProjectDto[] = [];
      // Before the owned ones are read: a project given back meanwhile is then in one of the two.
      const heirUserId = purge?.heirUserId;
      for (const id of heirUserId ? (purge.handedOverProjects ?? []) : []) {
        const project = await projects.getLive(id);
        if (project?.orgId === orgId && project.userId === heirUserId)
          kept.push(project);
      }
      return [...kept, ...(await this.projectsOf(orgId, userId))];
    });
  }

  private static async end(
    config: ServiceConfig,
    orgId: string,
    userId: string,
    what: { restore: boolean; givenBefore?: number },
    keptProjects: () => Promise<
      Array<Pick<ProjectDto, 'linkedKnowledgeBaseId'>>
    >,
  ): Promise<TakenAccess[]> {
    try {
      const keep = (await keptProjects()).flatMap((project) =>
        project.linkedKnowledgeBaseId ? [project.linkedKnowledgeBaseId] : [],
      );
      const { taken } = await this.call<{ taken: TakenAccess[] }>(
        config,
        orgId,
        'end',
        { userId, keep: [...new Set(keep)], ...what },
      );
      return taken;
    } catch (error) {
      // Our token was refused: trying again doesn't help.
      if (error instanceof BadGatewayError) throw error;
      throw markClientSafe(
        withCause(
          new ServiceUnavailableError(PROJECT_FILE_ACCESS_NOT_ENDED),
          error,
        ),
      );
    }
  }

  private static async call<T>(
    config: ServiceConfig,
    orgId: string,
    step: 'end' | 'give-back',
    body: Record<string, unknown>,
  ): Promise<T> {
    const token = new AuthTokenService(
      config.jwtSecret,
      config.scopedJwtSecret,
    ).generateScopedToken(
      { orgId, scopes: [TokenScopes.PRINCIPAL_ERASE] },
      TOKEN_TTL,
    );
    const response = await new AIServiceCommand<T>({
      uri: `${config.connectorBackend}${PATH}/${step}`,
      method: HttpMethod.POST,
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
      },
      body,
      timeoutMs: TIMEOUT_MS,
    }).execute();
    if (response.statusCode === 401 || response.statusCode === 403) {
      throw handleBackendError(
        response,
        "update this person's access to project files",
        { credential: 'service' },
      );
    }
    if (response.statusCode !== 200 || !response.data) {
      throw new Error(
        `Project file access (${step}) answered ${String(response.statusCode)}`,
      );
    }
    return response.data;
  }
}
