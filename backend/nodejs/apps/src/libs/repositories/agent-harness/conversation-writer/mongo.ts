import { writerOf } from '../../conversation/chat-files';
import { asMongoTx } from '../durable-transaction/mongo';
import type { Tx } from '../../uow';
import { ClientSession, Types } from 'mongoose';
import type {
  IAIModel,
  IAIResponse,
  IMessage,
  IMessagePart,
} from '../../../../modules/enterprise_search/types/conversation.interfaces';
import {
  buildAIFailureResponseMessage,
  buildAIResponseMessage,
  buildSessionError,
  buildUserQueryMessage,
  classifiedFailureChange,
  getMessages,
  REGENERATE_TAIL_MESSAGES,
  RunFailureFields,
  turnCardOf,
  withTurnCard,
} from '../../../../modules/enterprise_search/utils/utils';
import { storedCardForm } from '../../../utils/card-options-access';
import {
  getConversationRepository,
  type DurableRows,
  type DurableRunState,
  type DurableSessionScope,
  type NewMessage,
  type NewSessionError,
} from '../../conversation';
import { durableSessionAdmits } from '../../conversation/durable-session';
import { CONVERSATION_STATUS } from '../../../../modules/enterprise_search/constants/constants';
import { NotFoundError } from '../../../errors/http.errors';
import { HarnessRun } from '../../../../modules/agent-harness/domain/execution';
import type { TurnLabel } from '../../../../modules/agent-harness/domain/turn-labels';
import type { AccountedConversation } from '../../../../modules/agent-harness/domain/session-import';
import { addedMessages } from '../../../../modules/agent-harness/domain/steering';
import { harnessLedgerAfter } from '../history-source/mongo';
import { failedOutcome } from '../../../../modules/agent-harness/projection/outcome-view';
import {
  ConversationRef,
  ConversationStatus,
  ConversationWriter,
  RetractedTurn,
  RunTranscript,
  UserTurn,
} from '../../../../modules/agent-harness/ports/conversation-writer';
import type { StoredAnswer } from '../../../../modules/agent-harness/domain/started-actions';
import { isAnswerRow, withAsker } from './answer-rows';
import { hostRowFields } from '../../../../modules/agent-harness/application/host-answer-fields';
import { pinsHistory } from '../../../../modules/agent-harness/domain/admission';

/** Who a row of a run is, when that is a collaborator: they are its sender. A row with no sender is the owner's. */
export const senderFields = (
  run: Pick<HarnessRun, 'actorId' | 'sessionRole'>,
): { senderId?: string } =>
  run.sessionRole === 'collaborator' ? { senderId: run.actorId } : {};

/**
 * Whose a failed run or a question card is, which its run's own turn does not say as an answer's does: every one names
 * who asked the run, the owner too.
 */
export const askerFields = (
  run: Pick<HarnessRun, 'actorId' | 'sessionRole'>,
): { senderId?: string; requestedBy?: string } =>
  run.sessionRole === 'collaborator'
    ? senderFields(run)
    : { requestedBy: run.actorId };

/** `message` with the fields its run's host stores on it (`hostRowFields`); unchanged for any other run. */
export const withHostFields = <M extends object>(
  run: HarnessRun,
  message: M,
): M =>
  run.turnRows === undefined && !pinsHistory(run)
    ? message
    : {
        ...message,
        ...hostRowFields(run, message as unknown as Record<string, unknown>),
      };

type FailureTranscript = Extract<RunTranscript, { kind: 'failure' }>;

/** The one mapping from a run's failure to what its error message stores, for every writer of a durable failure. */
export const runFailureFields = (
  runId: string,
  transcript: FailureTranscript,
): RunFailureFields => ({
  runId,
  errorCode: transcript.code,
  ...(transcript.servers !== undefined
    ? { errorServers: transcript.servers }
    : {}),
  ...(transcript.stop !== undefined ? { errorStop: transcript.stop } : {}),
  runOutcome: failedOutcome(transcript),
  ...(transcript.sourcesRead !== undefined
    ? { sourcesRead: transcript.sourcesRead }
    : {}),
});

/** What a failed run read and was given, as its answer would have kept them: a later turn may still be told of it. */
export const failureSources = (
  run: Pick<HarnessRun, 'sourcesGiven'>,
  transcript: FailureTranscript,
): Pick<IMessage, 'sourcesRead' | 'sourcesGiven'> => ({
  ...(transcript.sourcesRead !== undefined
    ? { sourcesRead: transcript.sourcesRead }
    : {}),
  ...(run.sourcesGiven !== undefined ? { sourcesGiven: run.sourcesGiven } : {}),
});

/**
 * The durable path's conversation writer on MongoDB: what the legacy stream stored for a turn (the messages, their
 * citations, the session's status and model, the history ledger), through the conversation repository, in the
 * caller's transaction.
 */
export class HarnessConversationWriter implements ConversationWriter<Tx> {
  async appendUserTurn(
    ref: ConversationRef,
    turn: UserTurn,
    txHandle: Tx | ClientSession,
    accounted?: AccountedConversation,
  ): Promise<string> {
    const messageId = new Types.ObjectId();
    const message = {
      // The host's first: a field the harness writes itself is never the host's to set.
      ...(turn.hostFields ?? {}),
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
      _id: messageId,
      ...(turn.senderId !== undefined
        ? { senderId: new Types.ObjectId(turn.senderId) }
        : {}),
    } as unknown as NewMessage;
    const appended = await getConversationRepository().appendDurableRows(
      ref,
      [message],
      {
        ledgerAfter: harnessLedgerAfter,
        ...(accounted !== undefined ? { accounted } : {}),
      },
      asMongoTx(txHandle),
    );
    if (appended === null) {
      throw new NotFoundError(
        'Chat session not found while allocating message sequence',
      );
    }
    return messageId.toString();
  }

  async findAnswer(
    ref: ConversationRef,
    answerId: string,
    txHandle: Tx | ClientSession,
  ): Promise<StoredAnswer | null> {
    if (!Types.ObjectId.isValid(answerId)) return null;
    const found = await getConversationRepository().findMessage(
      ref.sessionId,
      ref.orgId,
      answerId,
      asMongoTx(txHandle),
    );
    return found != null && isAnswerRow(found.messageType)
      ? withAsker(ref, found, asMongoTx(txHandle))
      : null;
  }

  async retractLastAnswer(
    ref: ConversationRef,
    answerId: string,
    txHandle: Tx | ClientSession,
  ): Promise<RetractedTurn | null> {
    const tx = asMongoTx(txHandle);
    if (!Types.ObjectId.isValid(answerId)) return null;
    const tail = (await getMessages(
      ref.sessionId,
      {
        orgId: ref.orgId,
        limit: REGENERATE_TAIL_MESSAGES,
        sort: -1,
        withSenders: true,
      },
      tx,
    )) as Array<IMessage & { _id: Types.ObjectId | string; seq: number }>;
    const answerAt = tail.findIndex((m) => isAnswerRow(m.messageType));
    if (answerAt < 0 || String(tail[answerAt]?._id) !== answerId) return null;
    const question = tail
      .slice(answerAt + 1)
      .find((m) => m.messageType === 'user_query');
    if (question === undefined) return null;
    // Read before the row goes: the question is written again below everything, as a new row of whoever asks now.
    const filesPutBy = question.attachments?.length
      ? await getConversationRepository().whoPutQuestionFiles(
          ref.orgId,
          ref.sessionId,
          String(question._id),
          tx,
        )
      : undefined;
    // The tail is newest first, so every row from the question on is in it.
    await getConversationRepository().deleteMessages(
      tail.filter((m) => m.seq >= question.seq).map((m) => String(m._id)),
      ref.orgId,
      tx,
      ref.sessionId,
    );
    const askedBy = writerOf(question);
    return {
      questionId: String(question._id),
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
      added: addedMessages(tail[answerAt]?.parts),
    };
  }

  async runSessionExists(run: HarnessRun): Promise<boolean> {
    const row = await getConversationRepository().findHarnessSession(
      run.sessionId,
      run.orgId,
    );
    return row !== null && durableSessionAdmits(row, scopeOf(run));
  }

  async saveRunTranscript(
    run: HarnessRun,
    transcript: RunTranscript,
    txHandle: Tx | ClientSession,
  ): Promise<boolean> {
    if (transcript.kind === 'failure') {
      return this.append(
        run,
        txHandle,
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
      txHandle,
      questions,
      transcript.label,
    );
  }

  async saveCompletedConversation(
    run: HarnessRun,
    completion: Record<string, unknown>,
    txHandle: Tx | ClientSession,
  ): Promise<boolean> {
    return this.saveAnswer(run, completion, txHandle, []);
  }

  /**
   * What the legacy stream's save stored for an answer (its citations, the
   * answer, the session's status and model), in one read and one write of
   * the session (PERF-E2); the answer carries its run, its collaborator and
   * its label from the start.
   */
  private async saveAnswer(
    run: HarnessRun,
    completion: Record<string, unknown>,
    txHandle: Tx | ClientSession,
    questions: IMessage[],
    label?: TurnLabel,
  ): Promise<boolean> {
    const data = completion as unknown as IAIResponse;
    // A completion is the engine's record, not a checked IAIResponse: it may carry no citations.
    const recorded: { citations?: IAIResponse['citations'] } = data;
    const modelInfo = run.input?.model as IAIModel | undefined;
    const change = classifiedFailureChange(data);
    const failure =
      change.status === CONVERSATION_STATUS.FAILED
        ? runFailedOn(run, change.failReason, change.appendError)
        : {};
    return this.append(
      run,
      txHandle,
      {
        citations: (recorded.citations ?? []).map((citation) => ({
          content: citation.content,
          chunkIndex: citation.chunkIndex,
          citationType: citation.citationType,
          metadata: { ...citation.metadata, orgId: run.orgId },
        })),
        // The answer refers to its citations by id; they are saved with it, in the same transaction.
        build: (citations) =>
          [
            ...questions,
            answerOf(
              run,
              data,
              citations,
              modelInfo,
              label,
              turnCardOf(questions),
            ),
          ] as unknown as NewMessage[],
      },
      {
        ...(modelInfo !== undefined ? { modelInfo } : {}),
        lastActivityAt: Date.now(),
        status: change.status,
        ...failure,
      },
    );
  }

  /** False when the run's durable session no longer exists for its actor. */
  private async append(
    run: HarnessRun,
    txHandle: Tx | ClientSession,
    rows: DurableRows | Array<IMessage | NewMessage>,
    state: DurableRunState,
  ): Promise<boolean> {
    return (
      (await getConversationRepository().appendDurableRows(
        { sessionId: run.sessionId, orgId: run.orgId },
        rows as DurableRows,
        { scope: scopeOf(run), ledgerAfter: harnessLedgerAfter, state },
        asMongoTx(txHandle),
      )) !== null
    );
  }

  async setConversationStatus(
    run: Pick<HarnessRun, 'orgId' | 'sessionId' | 'actorId' | 'sessionRole'>,
    status: ConversationStatus,
    now: number,
    txHandle: Tx | ClientSession,
  ): Promise<void> {
    const tx = asMongoTx(txHandle);
    const repo = getConversationRepository();
    const row = await repo.findHarnessSession(run.sessionId, run.orgId, {}, tx);
    if (
      row === null ||
      !(
        run.sessionRole === 'collaborator' || row.session.userId === run.actorId
      )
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

/** The durable session the run may write. */
const scopeOf = (
  run: Pick<HarnessRun, 'actorId' | 'sessionRole' | 'agentKey'>,
): DurableSessionScope => ({
  actorId: run.actorId,
  collaborator: run.sessionRole === 'collaborator',
  ...(run.agentKey !== undefined ? { agentKey: run.agentKey } : {}),
});

/** The answer row as the legacy stream's save stored it, naming its saved citations by id. */
const answerOf = (
  run: HarnessRun,
  data: IAIResponse,
  citations: ReadonlyArray<{ _id: string }>,
  modelInfo: IAIModel | undefined,
  label: TurnLabel | undefined,
  card: unknown,
): IMessage => {
  // The card the turn asked goes on its answer too, so the answer read alone still has it.
  const answer = withTurnCard(
    buildAIResponseMessage({ data, statusCode: 200 }, citations, modelInfo),
    card,
  );
  // An answer classified as a failure is stored as an `error` answer and carries its run too (LC2FIX).
  if (answer.messageType === 'bot_response' || answer.messageType === 'error') {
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
  return answer;
};

/**
 * A run's failure on its session, as the legacy writer records a turn's (`persistFailedTurn`): who asked the run, so
 * `Failed` is said to them alone; and, only for the owner's own run, its reason and its `conversationErrors` entry,
 * which names who asked it and is kept with the session's newest. Why a run failed can quote what it read, so a
 * collaborator's reason stays on its error message, whose reader check decides who sees it.
 */
export const runFailedOn = (
  run: HarnessRun,
  reason: string | null | undefined,
  error: NewSessionError | undefined,
): DurableRunState => {
  if (run.sessionRole === 'collaborator') {
    return { failedRunBy: run.actorId };
  }
  return {
    failedRunBy: run.actorId,
    ...(typeof reason === 'string' ? { failReason: reason } : {}),
    ...(error !== undefined
      ? { appendError: { ...error, requestedBy: run.actorId } }
      : {}),
  };
};

/** What marking a conversation failed sets on it (markConversationFailed). */
export const failed = (
  run: HarnessRun,
  reason: string,
  code: string,
): DurableRunState => ({
  status: CONVERSATION_STATUS.FAILED,
  lastActivityAt: Date.now(),
  ...runFailedOn(run, reason, buildSessionError(reason, code)),
});
