import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { handleBackendError } from '../../../libs/errors/backend-error';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import type { AppConfig } from '../../tokens_manager/config/config';
import { sourceFailed } from './failed';
import type { OpenItem, PinnedItemSource } from './source';

type Config = Pick<AppConfig, 'connectorBackend'>;

/** The chat's sidebar waits for the list, so nothing is asked twice: what is late or fails is shown the next time. */
export const FILES_TIMEOUT_MS = 5_000;

const isObject = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const text = (value: unknown): string | undefined =>
  typeof value === 'string' && value !== '' ? value : undefined;

/** Files the assistant made. The connectors service holds them and decides who may open one. */
export class ArtifactsSource implements PinnedItemSource {
  readonly kind = 'artifact';

  constructor(private readonly config: () => Config) {}

  isId(id: string): boolean {
    return /^[A-Za-z0-9_-]{1,128}$/.test(id);
  }

  /** The gallery's own check, with the person's own token. */
  async look(
    req: AuthenticatedUserRequest,
    _person: unknown,
    ids: readonly string[],
  ): Promise<Map<string, OpenItem> | null> {
    try {
      const answer = await new AIServiceCommand<unknown>({
        uri: `${this.config().connectorBackend}/api/v1/artifacts/open`,
        method: HttpMethod.POST,
        headers: {
          authorization: req.headers.authorization ?? '',
          'content-type': 'application/json',
        },
        body: { artifactIds: ids },
        timeoutMs: FILES_TIMEOUT_MS,
        maxAttempts: 1,
      }).execute();
      // Any answer but this one, also that of a service without the route, says nothing about any file.
      if (answer.statusCode !== 200)
        throw handleBackendError(answer, 'check pinned files');
      const open = isObject(answer.data) ? answer.data.open : undefined;
      if (!Array.isArray(open)) throw new Error('no answer');
      const asked = new Set(ids);
      return new Map(
        open.filter(isObject).flatMap((file) => {
          const id = text(file.artifactId);
          if (id === undefined || !asked.has(id)) return [];
          const item: OpenItem = {
            title: text(file.name) ?? '',
            artifactType: text(file.artifactType),
            mimeType: text(file.mimeType),
          };
          return [[id, item] as const];
        }),
      );
    } catch (error) {
      sourceFailed('artifact', error);
      return null;
    }
  }
}
