import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { Logger } from '../../../libs/services/logger.service';
import {
  ConnectionAccess,
  ConnectionUncheckedError,
} from '../ports/connection-access';

// Half of what a chat waits for the whole create: a slow answer must fail it here, not after the schedule is made.
const CHECK_TIMEOUT_MS = 5_000;

/** Logged with the status or the error's name only: never the credential. */
const unchecked = (cause: string): ConnectionUncheckedError => {
  Logger.getInstance({ service: 'AgentHarnessSchedules' }).warn(
    'schedule.connection_unchecked',
    { cause },
  );
  return new ConnectionUncheckedError(cause);
};

/** The app a connection is of, as the query service's run names it. */
const appName = (toolsetType: string): string =>
  toolsetType.toLowerCase().replace(/[ _]/g, '');

/**
 * Asks the connector service, which keeps the connections (`GET /api/v1/toolsets/instances/{id}`: an org connection,
 * or the caller's own), with the person's own credential. Only its 404 says the person may not use one. Anything else
 * (not reachable, actions switched off) is no answer about the connection: it rejects with `ConnectionUncheckedError`.
 */
export class HttpConnectionAccess implements ConnectionAccess {
  constructor(private readonly connectorBackend: () => string) {}

  async usable(
    authorization: string,
    app: string,
    instanceId: string,
  ): Promise<boolean> {
    return (await this.appOf(authorization, instanceId)) === app;
  }

  async appOf(
    authorization: string,
    instanceId: string,
  ): Promise<string | null> {
    // Dot segments would be resolved away and ask about another path.
    if (instanceId === '.' || instanceId === '..') return null;
    let response;
    try {
      response = await new AIServiceCommand({
        uri: `${this.connectorBackend()}/api/v1/toolsets/instances/${encodeURIComponent(instanceId)}`,
        method: HttpMethod.GET,
        headers: {
          Authorization: authorization,
          'Content-Type': 'application/json',
        },
        timeoutMs: CHECK_TIMEOUT_MS,
        maxAttempts: 2,
      }).execute();
    } catch (error) {
      throw unchecked(error instanceof Error ? error.name : typeof error);
    }
    if (response.statusCode === 404) return null;
    if (response.statusCode !== 200) {
      throw unchecked(`status ${String(response.statusCode)}`);
    }
    const toolsetType = (
      response.data as { instance?: { toolsetType?: unknown } } | null
    )?.instance?.toolsetType;
    return typeof toolsetType === 'string' ? appName(toolsetType) : null;
  }
}
