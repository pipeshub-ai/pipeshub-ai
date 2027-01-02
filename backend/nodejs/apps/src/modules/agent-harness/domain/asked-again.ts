import type { RetractedQuestion, UserTurn } from '../ports/conversation-writer';
import { notLastAnswer, type AdmitRunCommand } from './admission';
import { keepsTypedOnly } from './commands';
import type { RunInputSnapshot } from './execution';

/**
 * The turn and the run input a regenerate asks its stored question with, never the browser's copy of it. Another
 * person's question is asked only as it was made ready for whoever asks now (`AdmitRunCommand.regenerate.asked`);
 * one that was not, or a question other than the one made ready, is refused.
 */
export function turnAskedAgain(
  command: Pick<
    AdmitRunCommand,
    'actorId' | 'input' | 'regenerate' | 'cardAnswersRead'
  >,
  { questionId, askedBy, ...stored }: RetractedQuestion,
  ownerId: string,
): { turn: UserTurn; input: RunInputSnapshot } {
  const asked = command.regenerate?.asked;
  if (
    asked === undefined
      ? (askedBy ?? ownerId) !== command.actorId
      : asked.questionId !== questionId
  )
    throw notLastAnswer();
  const { appliedFilters: _stored, filesPutBy, ...rest } = stored;
  const files = new Set(asked?.attachments.map((file) => file.recordId));
  const keptFiles = filesPutBy?.filter((file) => files.has(file.recordId));
  const question: UserTurn =
    asked === undefined
      ? stored
      : {
          ...rest,
          query: asked.query,
          attachments: asked.attachments,
          ...(asked.appliedFilters !== undefined
            ? { appliedFilters: asked.appliedFilters }
            : {}),
          ...(keptFiles?.length ? { filesPutBy: keptFiles } : {}),
        };
  const expanded = command.regenerate?.query;
  // A card reply's ids are the stored ones too: checked again against the cards as stored now. Only while a live
  // worker reads them (`cardAnswersRead`, decided as for a new reply): else the run would need a feature none serves.
  const { cardAnswers: _browserAnswers, ...asSent } = command.input;
  return {
    turn: { ...question, chatMode: command.input.model.chatMode },
    input: {
      ...asSent,
      ...(question.answers !== undefined && command.cardAnswersRead === true
        ? { cardAnswers: question.answers }
        : {}),
      // A `/review` message keeps only what was typed: the route expanded it again (LC2FIX), from the stored words.
      query:
        keepsTypedOnly(question.command) &&
        expanded !== undefined &&
        question.query === stored.query
          ? expanded
          : question.query,
      attachments: question.attachments,
      ...(question.command !== undefined ? { command: question.command } : {}),
      ...(question.appliedFilters !== undefined
        ? { appliedFilters: question.appliedFilters }
        : {}),
    },
  };
}

/** The records a question asked again names: what its asker brought to the agent with it (`brought`), before the rest. */
export function withAskedAgainSources(
  command: Pick<AdmitRunCommand, 'agentKey' | 'historySources'>,
  brought: readonly string[],
): Pick<AdmitRunCommand, 'historySources'> {
  const { agentKey, historySources = [] } = command;
  if (agentKey === undefined || agentKey === '') return command;
  return { historySources: [...new Set([...brought, ...historySources])] };
}
