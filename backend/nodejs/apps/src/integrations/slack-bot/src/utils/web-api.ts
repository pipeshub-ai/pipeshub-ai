import { LogLevel, type Logger as SlackLogger } from '@slack/web-api';
import { Logger } from '../../../../libs/services/logger.service';

const log = Logger.getInstance({ service: 'Slack Web API' });
// An Error's message only: an axios failure carries its request config, Authorization header included.
const detail = (msg: unknown[]): { detail: string } => ({
  detail: msg
    .map((m) => (m instanceof Error ? m.message : String(m)))
    .join(' '),
});

/**
 * Slack client lines go through the service logger, so each carries the request id of the work in flight.
 * Debug is dropped, as the client's default level did: there it logs request bodies, message text included.
 */
const slackLogger: SlackLogger = {
  debug: () => undefined,
  info: (...msg: unknown[]) => log.info('slack.client_log', detail(msg)),
  warn: (...msg: unknown[]) => log.warn('slack.client_log', detail(msg)),
  error: (...msg: unknown[]) => log.error('slack.client_log', detail(msg)),
  setLevel: () => undefined,
  getLevel: () => LogLevel.INFO,
  setName: () => undefined,
};

/**
 * Where Slack's Web API is reached: `SLACK_API_URL` when a deployment sets it (a proxy, or the e2e lanes' scripted
 * workspace), else Slack's own. The bot and Node's own Slack messages read the same setting.
 */
export function slackClientOptions(): {
  slackApiUrl?: string;
  logger: SlackLogger;
} {
  const url = process.env.SLACK_API_URL?.trim();
  if (url === undefined || url === '') return { logger: slackLogger };
  return {
    slackApiUrl: url.endsWith('/') ? url : `${url}/`,
    logger: slackLogger,
  };
}
