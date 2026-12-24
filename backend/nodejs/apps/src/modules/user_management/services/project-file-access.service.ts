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
import type { UserPurgeState } from '../../../libs/repositories/user';
import { AuthTokenService } from '../../../libs/services/authtoken.service';
import { ProjectService } from '../../projects/services/project.service';
import type { AppConfig } from '../../tokens_manager/config/config';
import { ownedProjects } from './user-lifecycle.service';

const END_PATH = '/api/v1/entity/internal/project-access/end';
const TIMEOUT_MS = 60_000;
const TOKEN_TTL = '5m';

export const PROJECT_FILE_ACCESS_NOT_ENDED =
  "We couldn't update this person's access to project files just now. Please try again in a moment.";

type ServiceConfig = Pick<
  AppConfig,
  'connectorBackend' | 'jwtSecret' | 'scopedJwtSecret'
>;

/**
 * A person's own access to the hidden collections that hold projects' files. The connectors service takes it on a
 * service token for the person's organisation, so it never depends on what the administrator may open. Both throw
 * unless all of it is gone (a connectors service without the route included): the caller stops and can be asked again.
 */
export class ProjectFileAccessService {
  /**
   * Before an account is removed: all but the collections of the projects they own, which the hand-over takes. Asked
   * again after the hand-over it finds them the heir's, so only a restore changes what the hand-over recorded.
   */
  static async endForRemoval(
    config: ServiceConfig,
    orgId: string,
    userId: string,
  ): Promise<void> {
    await this.end(config, orgId, userId, false, () =>
      ownedProjects(orgId, userId),
    );
  }

  /**
   * Before a removed account comes back: whatever no project of theirs backs. Left alone are the projects they own or
   * are listed in now, and those the restore gives back (`giveBackProjects`: the heir still owns them).
   */
  static async endForRestore(
    config: ServiceConfig,
    orgId: string,
    userId: string,
    purge: UserPurgeState | undefined,
  ): Promise<void> {
    await this.end(config, orgId, userId, true, async () => {
      const projects = getProjectRepository();
      const kept = [
        ...(await ownedProjects(orgId, userId)),
        ...(await ProjectService.findProjectsWithLinkedKbForUser(
          orgId,
          userId,
        )),
      ];
      const heirUserId = purge?.heirUserId;
      for (const id of heirUserId ? (purge.handedOverProjects ?? []) : []) {
        const project = await projects.getLive(id);
        if (project?.orgId === orgId && project.userId === heirUserId)
          kept.push(project);
      }
      return kept;
    });
  }

  private static async end(
    config: ServiceConfig,
    orgId: string,
    userId: string,
    restore: boolean,
    keptProjects: () => Promise<ProjectDto[]>,
  ): Promise<void> {
    try {
      const keep = (await keptProjects()).flatMap((project) =>
        project.linkedKnowledgeBaseId ? [project.linkedKnowledgeBaseId] : [],
      );
      const token = new AuthTokenService(
        config.jwtSecret,
        config.scopedJwtSecret,
      ).generateScopedToken(
        { orgId, scopes: [TokenScopes.PRINCIPAL_ERASE] },
        TOKEN_TTL,
      );
      const response = await new AIServiceCommand<unknown>({
        uri: `${config.connectorBackend}${END_PATH}`,
        method: HttpMethod.POST,
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
        },
        body: { userId, keep: [...new Set(keep)], restore },
        timeoutMs: TIMEOUT_MS,
      }).execute();
      if (response.statusCode === 401 || response.statusCode === 403) {
        throw handleBackendError(
          response,
          "update this person's access to project files",
          { credential: 'service' },
        );
      }
      if (response.statusCode !== 200) {
        throw new Error(
          `Ending project file access answered ${String(response.statusCode)}`,
        );
      }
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
}
