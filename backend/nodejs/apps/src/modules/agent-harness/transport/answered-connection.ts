import type { Request } from 'express';
import { DomainHttpError } from '../../../libs/errors/domain-http.error';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import { fromTheApp } from '../../../libs/middlewares/require-app-session.middleware';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { Logger } from '../../../libs/services/logger.service';
import type { ScheduleService } from '../application/schedule-service';
import type { ConnectionAccess } from '../ports/connection-access';
import {
  SCHEDULE_CONNECTIONS_HEADER,
  SCHEDULE_ID_HEADER,
  scheduledConversationOrigin,
} from './scheduled-turn-mark';

/** The card an answer was bound to, as the chat's turn guard found it, where it named a connection. */
export interface AnsweredCard {
  instanceId: string;
  source: unknown;
  readOnly: boolean;
}

/**
 * The headers to send with a chat turn about the connections its schedule holds, after keeping the one on the card
 * the person allowed; none for any other turn. Asked before the turn writes anything: it throws only when the card's
 * connection cannot be confirmed to be the one the schedule holds, so the card stays open. A failed keep does not
 * lose the person's answer.
 */
export type AnsweredConnectionKeeper = (
  req: Request,
  conversationId: string,
  card: AnsweredCard | undefined,
) => Promise<Record<string, string>>;

/** Said instead of writing through a connection that may not be the schedule's; nothing was stored. */
class AnsweredConnectionUncheckedError extends DomainHttpError {
  constructor() {
    super(
      'SCHEDULE_CONNECTION_UNCHECKED',
      "Couldn't check the connection, so nothing was done. Try again in a moment.",
      503,
    );
  }
}

let keeper: AnsweredConnectionKeeper | undefined;

/** Set where scheduling is composed. */
export const useAnsweredConnectionKeeper = (
  next: AnsweredConnectionKeeper | undefined,
): void => {
  keeper = next;
};

export const answeredConnectionHeaders: AnsweredConnectionKeeper = async (
  req,
  conversationId,
  card,
) => (keeper === undefined ? {} : keeper(req, conversationId, card));

const UNKEPT = 'schedule.connection_unkept';

/**
 * Keeps a schedule's connection when its person allows the open card in the app, in a conversation a firing of their
 * schedule made. The first one kept stays. What the schedule then holds goes with the turn, so another is refused.
 */
export const answeredConnectionKeeper =
  (
    schedules: () => Pick<ScheduleService, 'heldFor' | 'keepAnswered'>,
    connections: ConnectionAccess,
  ): AnsweredConnectionKeeper =>
  async (req, conversationId, card): Promise<Record<string, string>> => {
    const answer = (
      (req.body ?? {}) as {
        toolApproval?: { approvalId: string; decision: string };
      }
    ).toolApproval;
    const { user } = req as AuthenticatedUserRequest;
    if (
      answer?.decision !== 'allow' ||
      card === undefined ||
      card.source !== 'toolset' ||
      card.readOnly ||
      !fromTheApp(req as AuthenticatedUserRequest)
    ) {
      return {};
    }
    const logger = Logger.getInstance({ service: 'AgentHarnessSchedules' });
    const unkept = (error: unknown, scheduleId?: string): void => {
      logger.warn(UNKEPT, {
        scheduleId,
        cause: error instanceof Error ? error.name : typeof error,
      });
    };
    const mine = {
      orgId: String(user?.['orgId']),
      userId: String(user?.['userId']),
      conversationId,
    };
    let scheduleId: string;
    let firingId: string;
    let held: Record<string, string>;
    try {
      // Read from the store: the chat as the guard holds it carries no metadata.
      const chat = await getConversationRepository().findById(conversationId);
      const origin =
        chat !== null && chat.orgId === mine.orgId
          ? scheduledConversationOrigin(chat.metadata)
          : null;
      if (origin === null) {
        logger.info(UNKEPT, { conversationId, cause: 'no_schedule_origin' });
        return {};
      }
      ({ scheduleId, firingId } = origin);
      const found = await schedules().heldFor({
        ...mine,
        firingId,
        scheduleId,
      });
      if (found === null) {
        logger.info(UNKEPT, { scheduleId, cause: 'not_this_persons_firing' });
        return {};
      }
      held = found;
    } catch (error) {
      // Whether a schedule holds another connection is not known.
      unkept(error);
      throw new AnsweredConnectionUncheckedError();
    }
    const headers = (): Record<string, string> => ({
      [SCHEDULE_ID_HEADER]: scheduleId,
      [SCHEDULE_CONNECTIONS_HEADER]: JSON.stringify(held),
    });
    // The stored connection says so itself; the connectors service is not needed.
    if (Object.values(held).includes(card.instanceId)) return headers();

    let app: string | null;
    try {
      app = await connections.appOf(
        req.headers.authorization ?? '',
        card.instanceId,
      );
    } catch (error) {
      unkept(error, scheduleId);
      // It may be another connection of an app the schedule holds one of.
      if (Object.keys(held).length > 0) {
        throw new AnsweredConnectionUncheckedError();
      }
      return headers();
    }
    if (app === null) {
      logger.warn(UNKEPT, { scheduleId, cause: 'connection_not_usable' });
      return headers();
    }
    try {
      held =
        (await schedules().keepAnswered({
          ...mine,
          firingId,
          scheduleId,
          app,
          instanceId: card.instanceId,
        })) ?? held;
    } catch (error) {
      unkept(error, scheduleId);
      return headers();
    }
    if (held[app] === card.instanceId) {
      logger.info('schedule.connection_kept', {
        scheduleId,
        app,
        conversationId,
        approvalId: answer.approvalId,
      });
    } else {
      logger.info(UNKEPT, { scheduleId, app, cause: 'another_held' });
    }
    return headers();
  };
