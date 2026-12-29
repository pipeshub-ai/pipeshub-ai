/**
 * The one step every way back for a person who was removed or suspended goes through, before the write that switches the account on: what
 * the account could open in custom sources is closed in the graph, so nobody who gets the account finds what an earlier
 * person had (`libs/repositories/user/push-hold.ts`). The store refuses the write without it.
 */
import type { AppConfig } from '../../tokens_manager/config/config';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import {
  ConflictError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { getOrgRepository } from '../../../libs/repositories/org';
import { getUserRepository } from '../../../libs/repositories/user';
import type { AccountToClose } from '../../../libs/repositories/user/push-hold';
import { Logger } from '../../../libs/services/logger.service';
import { pushDoorCloseJwtGenerator } from '../../../libs/utils/createJwt';
import { executeConnectorCommand } from '../../tokens_manager/utils/connector.utils';

export const RETURN_NOT_READY =
  "The account couldn't be turned back on right now, so nothing was changed. Try again in a moment.";

export const RETURN_NOT_SUPPORTED =
  'Custom sources are not supported on ArangoDB yet. Delete the custom source, then turn the account back on.';

/** The route's own limit on one request. */
export const CLOSE_BATCH = 500;

type Config = Pick<AppConfig, 'connectorBackend' | 'scopedJwtSecret'>;

async function closeInGraph(
  config: Config,
  orgId: string,
  userIds: string[],
): Promise<void> {
  const token = pushDoorCloseJwtGenerator(orgId, config.scopedJwtSecret);
  for (let i = 0; i < userIds.length; i += CLOSE_BATCH) {
    const response = await executeConnectorCommand(
      `${config.connectorBackend}/api/v1/entity/internal/push-door/close`,
      HttpMethod.POST,
      { Authorization: `Bearer ${token}` },
      { userIds: userIds.slice(i, i + CLOSE_BATCH) },
      { timeoutMs: 30_000 },
    );
    // The only 409 of that route: the organisation has a custom source on a store they are not offered on.
    if (response.statusCode === 409)
      throw new ConflictError(RETURN_NOT_SUPPORTED, {
        reasonCode: 'not_supported_yet',
      });
    if (response.statusCode !== 200)
      throw new Error(
        `the connectors service answered ${String(response.statusCode)}`,
      );
  }
}

/** Closes the graph for these accounts of one organisation; throws when it did not answer. */
export async function closeAccounts(
  config: Config,
  orgId: string,
  due: AccountToClose[],
  marksKnown = true,
): Promise<void> {
  // Only a certain no skips the call; without a mark, or while a restore may have brought a wrong one back, the graph is asked.
  if (
    !marksKnown ||
    (await getOrgRepository().hadCustomSource(orgId)) !== false
  )
    await closeInGraph(
      config,
      orgId,
      due.map((account) => account.id),
    );
}

/**
 * The same step for people whom an older release brought back without it: they stay on and on hold, and lose what they had from custom
 * sources before. Throws when the graph did not answer; nothing is noted then, and the next pass tries again. Returns how many it closed.
 */
export async function closeAfterReturn(
  config: Config,
  orgId: string,
  marksKnown = true,
): Promise<number> {
  const users = getUserRepository();
  let closed = 0;
  let after: string | null = null;
  for (;;) {
    const due = await users.backWithoutClose(orgId, after, CLOSE_BATCH);
    const last = due.at(-1);
    if (!last) return closed;
    await closeAccounts(config, orgId, due, marksKnown);
    closed += await users.noteClosedAfterReturn(orgId, due);
    after = last.id;
  }
}

/** Throws `ServiceUnavailableError` when an account could not be closed; it is then still switched off. */
export async function closeBeforeReturn(
  config: Config,
  orgId: string,
  userIds: string[],
): Promise<void> {
  if (userIds.length === 0) return;
  try {
    const users = getUserRepository();
    const due = await users.prepareReturn(orgId, userIds);
    if (due.length === 0) return;
    await closeAccounts(config, orgId, due);
    if (!(await users.noteClosed(orgId, due)))
      throw new Error('an account changed while it was being closed');
  } catch (error) {
    Logger.getInstance().error(
      'user.return_close_failed: accounts stay switched off because the graph was not closed for them',
      {
        orgId,
        accounts: userIds.length,
        error: error instanceof Error ? error.message : String(error),
      },
    );
    if (error instanceof ConflictError) throw error;
    throw new ServiceUnavailableError(RETURN_NOT_READY, { retryAfter: '5' });
  }
}
