import { writerOf } from '../../conversation/chat-files';
import {
  getConversationRepository,
  type HarnessSessionRow,
  type NewMessage,
} from '../../conversation';
import type { Tx } from '../../uow';
import type {
  IAIModel,
  IAIResponse,
  IMessage,
  IMessagePart,
} from '../../../../modules/enterprise_search/types/conversation.interfaces';
import {
  buildAIFailureResponseMessage,
  buildAIResponseMessage,
  buildUserQueryMessage,
  classifiedFailureChange,
  REGENERATE_TAIL_MESSAGES,
  turnCardOf,
  withTurnCard,
} from '../../../../modules/enterprise_search/utils/utils';
import { storedCardForm } from '../../../utils/card-options-access';
import { CONVERSATION_STATUS } from '../../../../modules/enterprise_search/constants/constants';
import { NotFoundError } from '../../../errors/http.errors';
import type { HarnessRun } from '../../../../modules/agent-harness/domain/execution';
import type { TurnLabel } from '../../../../modules/agent-harness/domain/turn-labels';
import type { AccountedConversation } from '../../../../modules/agent-harness/domain/session-import';
import { addedMessages } from '../../../../modules/agent-harness/domain/steering';
import type {
  ConversationRef,
  ConversationStatus,
  ConversationWriter,
  RetractedTurn,
  RunTranscript,
  UserTurn,
} from '../../../../modules/agent-harness/ports/conversation-writer';
import type { StoredAnswer } from '../../../../modules/agent-harness/domain/started-actions';
import { isAnswerRow, withAsker } from './answer-rows';
import { appendAccountedPg, lockAccounted } from '../history-source/pg';
import { hasValidIds, sessionIs } from '../chat-session-repository/pg';
import {
  askerFields,
  failed,
  failureSources,
  runFailedOn,
  runFailureFields,
  senderFields,
  withHostFields,
} from './mongo';
import { hostRowFields } from '../../../../modules/agent-harness/application/host-answer-fields';

type DurableRun = Pick<
  HarnessRun,
  'orgId' | 'sessionId' | 'actorId' | 'sessionRole' | 'agentKey'
>;

/** The run's durable session, as its actor may write it; a collaborator's run writes the session admission bound it to (SS2). */
const durableSession =
  (run: DurableRun) =>
  (row: HarnessSessionRow): boolean =>
    sessionIs.live(row) &&
    sessionIs.durable(row) &&
    sessionIs.ofKind(row, run.agentKey, (key) => key !== undefined) &&
    (run.sessionRole === 'collaborator' || sessionIs.owner(row, run.actorId));

const refOf = (
  run: Pick<HarnessRun, 'orgId' | 'sessionId'>,
): ConversationRef => ({
  orgId: run.orgId,
  sessionId: run.sessionId,
});

/**
 * The durable path's conversation writer on PostgreSQL: what the MongoDB writer stores (the legacy chat API's shape:
 * the messages, their citations, the session's status and model, the history ledger), through the conversation
 * repository, in the caller's unit of work. The session row is locked first, so its checks hold to the commit.
 */
export class PgHarnessConversationWriter implements ConversationWriter<Tx> {
  async appendUserTurn(
    ref: ConversationRef,
    turn: UserTurn,
    tx: Tx,
    accounted?: AccountedConversation,
  ): Promise<string> {
    const message: NewMessage = {
      // The host's first: a field the harness writes itself is never the host's to set.
      ...((turn.hostFields ?? {}) as Partial<NewMessage>),
      ...buildUserQueryMessage(
        turn.query,
        turn.appliedFilters,
        turn.chatMode,
        turn.attachments as unknown as Parameters<
          typeof buildUserQueryMessage
        >[3],
        turn.command,
        turn.openCardReply !== undefined
          ? { openCardReply: turn.openCardReply }
          : undefined,
        undefined,
        turn.answers,
      ),
      ...(turn.filesPutBy?.length ? { filesPutBy: turn.filesPutBy } : {}),
      ...(turn.senderId !== undefined ? { senderId: turn.senderId } : {}),
    };
    const known = accounted ?? (await lockAccounted(ref, tx));
    if (known === null) {
      throw new NotFoundError(
        'Chat session not found while allocating message sequence',
      );
    }
    const [stored] = await appendAccountedPg(ref, tx, known, [message]);
    if (stored === undefined) {
      throw new NotFoundError(
        'Chat session not found while allocating message sequence',
      );
    }
    return stored._id;
  }

  async findAnswer(
    ref: ConversationRef,
    answerId: string,
    tx: Tx,
  ): Promise<StoredAnswer | null> {
    if (!hasValidIds(answerId)) return null;
    const found = await getConversationRepository().findMessage(
      ref.sessionId,
      ref.orgId,
      answerId,
      tx,
    );
    return found != null && isAnswerRow(found.messageType)
      ? withAsker(ref, found, tx)
      : null;
  }

  async retractLastAnswer(
    ref: ConversationRef,
    answerId: string,
    tx: Tx,
  ): Promise<RetractedTurn | null> {
    if (!hasValidIds(answerId)) return null;
    const repo = getConversationRepository();
    const tail = (
      await repo.listMessages(
        ref.sessionId,
        {
          orgId: ref.orgId,
          limit: REGENERATE_TAIL_MESSAGES,
          order: 'desc',
          withSenders: true,
        },
        tx,
      )
    ).map((row) => row.dto);
    const answerAt = tail.findIndex((m) => isAnswerRow(m.messageType));
    if (answerAt < 0 || tail[answerAt]?._id !== answerId) return null;
    const question = tail
      .slice(answerAt + 1)
      .find((m) => m.messageType === 'user_query');
    if (question === undefined) return null;
    // Read before the row goes: the question is written again below everything, as a new row of whoever asks now.
    const filesPutBy = question.attachments?.length
      ? await repo.whoPutQuestionFiles(
          ref.orgId,
          ref.sessionId,
          question._id,
          tx,
        )
      : undefined;
    // The tail is newest first, so every row from the question on is in it.
    await repo.deleteMessages(
      tail.filter((m) => m.seq >= question.seq).map((m) => m._id),
      ref.orgId,
      tx,
      ref.sessionId,
    );
    const askedBy = writerOf(question);
    return {
      questionId: question._id,
      ...(askedBy !== null ? { askedBy } : {}),
      query: question.content,
      ...(question.appliedFilters !== undefined
        ? {
            appliedFilters: question.appliedFilters as unknown as Record<
              string,
              unknown
            >,
          }
        : {}),
      chatMode: question.modelInfo?.chatMode ?? '',
      attachments: (question.attachments ?? []) as unknown as Array<
        Record<string, unknown>
      >,
      ...(filesPutBy ? { filesPutBy } : {}),
      ...(question.command ? { command: question.command } : {}),
      // Asked again, a card reply keeps the option ids it was checked and saved with.
      ...(question.answers?.length ? { answers: question.answers } : {}),
      // And the open-card decision it was stored with: asked again after its card expired, it is still the card's reply.
      ...(typeof question.openCardReply === 'boolean'
        ? { openCardReply: question.openCardReply }
        : {}),
      added: addedMessages(tail[answerAt].parts),
    };
  }

  async runSessionExists(run: HarnessRun): Promise<boolean> {
    const row = await getConversationRepository().findHarnessSession(
      run.sessionId,
      run.orgId,
    );
    return row !== null && durableSession(run)(row);
  }

  async saveRunTranscript(
    run: HarnessRun,
    transcript: RunTranscript,
    tx: Tx,
  ): Promise<boolean> {
    if (transcript.kind === 'failure') {
      const accounted = await lockAccounted(
        refOf(run),
        tx,
        durableSession(run),
      );
      if (accounted === null) return false;
      await appendAccountedPg(
        refOf(run),
        tx,
        accounted,
        [
          withHostFields(run, {
            ...buildAIFailureResponseMessage(
              transcript.message,
              transcript.parts as IMessagePart[] | undefined,
              runFailureFields(run.runId, transcript),
            ),
            ...askerFields(run),
            ...failureSources(run, transcript),
          }),
        ],
        failed(run, transcript.message, transcript.code),
      );
      return true;
    }
    // The legacy stream persisted each question card before the answer.
    const questions = transcript.questions.map((question) =>
      withHostFields(run, {
        messageType: 'tool_call',
        content: '',
        tools: [
          {
            toolName: 'ask_user_question',
            // Stored with no text taken from a record.
            toolResult: storedCardForm(question.toolData),
          },
        ],
        createdAt: new Date(),
        updatedAt: new Date(),
        ...askerFields(run),
      } as unknown as IMessage),
    );
    return this.saveAnswer(
      run,
      transcript.completion,
      tx,
      questions,
      transcript.label,
    );
  }

  saveCompletedConversation(
    run: HarnessRun,
    completion: Record<string, unknown>,
    tx: Tx,
  ): Promise<boolean> {
    return this.saveAnswer(run, completion, tx, []);
  }

  /** The answer with its citations (saved first: the answer refers to them by id), the session's status and model. */
  private async saveAnswer(
    run: HarnessRun,
    completion: Record<string, unknown>,
    tx: Tx,
    questions: IMessage[],
    label?: TurnLabel,
  ): Promise<boolean> {
    const accounted = await lockAccounted(refOf(run), tx, durableSession(run));
    if (accounted === null) return false;
    const data = completion as unknown as IAIResponse;
    // A completion is the engine's record, not a checked IAIResponse: it may carry no citations.
    const recorded: { citations?: IAIResponse['citations'] } = data;
    const modelInfo = run.input?.model as IAIModel | undefined;
    const citations = await getConversationRepository().createCitations(
      (recorded.citations ?? []).map((citation) => ({
        content: citation.content,
        chunkIndex: citation.chunkIndex,
        citationType: citation.citationType,
        metadata: { ...citation.metadata, orgId: run.orgId },
      })),
      tx,
    );
    // The card the turn asked goes on its answer too, so the answer read alone still has it.
    const answer = withTurnCard(
      buildAIResponseMessage({ data, statusCode: 200 }, citations, modelInfo),
      turnCardOf(questions),
    );
    // An answer classified as a failure is stored as an `error` answer and carries its run too (LC2FIX).
    if (
      answer.messageType === 'bot_response' ||
      answer.messageType === 'error'
    ) {
      Object.assign(answer, {
        runId: run.runId,
        // The answer is the collaborator's turn too: history read for anyone else stubs it.
        ...(answer.messageType === 'error'
          ? askerFields(run)
          : senderFields(run)),
        ...(label !== undefined ? { label } : {}),
        // Its run was given what earlier turns' tools returned: shown to its asker alone.
        ...(run.earlierResults === true ? { earlierResults: true } : {}),
        // What the earlier answers its run was given used: it is judged by them too.
        ...(run.sourcesGiven !== undefined
          ? { sourcesGiven: run.sourcesGiven }
          : {}),
      });
      // A turn whose host pinned it: the host's fields, as its own routes store them.
      Object.assign(
        answer,
        hostRowFields(run, answer as unknown as Record<string, unknown>, label),
      );
    }
    const change = classifiedFailureChange(data);
    await appendAccountedPg(
      refOf(run),
      tx,
      accounted,
      [...questions, answer] as Array<IMessage | NewMessage>,
      {
        ...(modelInfo !== undefined ? { modelInfo } : {}),
        lastActivityAt: Date.now(),
        status: change.status,
        ...(change.status === CONVERSATION_STATUS.FAILED
          ? runFailedOn(run, change.failReason, change.appendError)
          : {}),
      },
    );
    return true;
  }

  async setConversationStatus(
    run: Pick<HarnessRun, 'orgId' | 'sessionId' | 'actorId' | 'sessionRole'>,
    status: ConversationStatus,
    now: number,
    tx: Tx,
  ): Promise<void> {
    const repo = getConversationRepository();
    const row = await repo.findHarnessSession(
      run.sessionId,
      run.orgId,
      { forUpdate: true },
      tx,
    );
    if (
      row === null ||
      !(run.sessionRole === 'collaborator' || sessionIs.owner(row, run.actorId))
    ) {
      return;
    }
    await repo.setHarnessFields(
      run.sessionId,
      run.orgId,
      { status, lastActivityAt: now },
      tx,
    );
  }
}
