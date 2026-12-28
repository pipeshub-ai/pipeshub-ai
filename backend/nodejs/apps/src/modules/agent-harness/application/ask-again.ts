import { BadRequestError } from '../../../libs/errors/http.errors';
import { HarnessNotFoundError } from '../domain/errors';
import type { HarnessRun } from '../domain/execution';
import type { TurnRole } from '../domain/session-roles';
import type { StoredAnswer, StoredStep } from '../domain/started-actions';
import { addedMessages } from '../domain/steering';

/** Why an answer that messages were added to is not generated again, as the person who tries is told. */
export const addedMessagesRefusal = (own: boolean): BadRequestError =>
  new BadRequestError(
    own
      ? "You added messages while this answer was being written, so it can't be generated again. Ask a new question instead."
      : "Someone else added messages while this answer was being written, so you can't generate it again. Ask a new question instead.",
  );

/** Whether an answer holds a message that another person added, as a copy of their answer says of it. */
export const addedByAnother = (
  parts: readonly StoredStep[] | null | undefined,
  actorId: string,
): boolean =>
  (parts ?? []).some(
    ({ type, askedBy }) =>
      type === 'user_input' && askedBy !== undefined && askedBy !== actorId,
  );

/**
 * Who may generate `answer` again, asked before anything is removed. Someone the chat is shared with: only an answer
 * they asked for, any other is not found, as the chat's route says it. The owner: anyone's, but never with messages
 * another person added, since only who asked for an answer adds to it and they would be sent in the owner's name. A
 * copy of someone else's answer is the owner's own and names them on their messages.
 * A run before `harnessMajor` 2 can't be given added messages at all.
 */
export function assertMayAskAgain(
  answer: StoredAnswer,
  by: Pick<HarnessRun, 'actorId' | 'harnessMajor'> & {
    ownerId: string;
    role: TurnRole;
  },
): void {
  const own = (answer.askedBy ?? by.ownerId) === by.actorId;
  if (!own && by.role === 'collaborator') throw new HarnessNotFoundError();
  if (addedByAnother(answer.parts, by.actorId))
    throw addedMessagesRefusal(false);
  if (
    addedMessages(answer.parts).length > 0 &&
    (!own || by.harnessMajor !== 2)
  ) {
    throw addedMessagesRefusal(own);
  }
}
