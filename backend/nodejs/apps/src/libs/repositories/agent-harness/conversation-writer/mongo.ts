import { asMongoSession } from '../durable-transaction/mongo';
import type { Tx } from '../../uow';
import { MAX_CONVERSATION_ERRORS } from '../../conversation/types';
import { ClientSession, QueryFilter, Types } from 'mongoose';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../../modules/enterprise_search/schema/chat.session.message.schema';
import Citation from '../../../../modules/enterprise_search/schema/citation.schema';
import {
  IAIModel,
  IAIResponse,
  IChatSessionDocument,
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
import { MongoTx } from '../../mongo';
import type {
  CitationDto,
  NewMessage,
  NewSessionError,
} from '../../conversation/types';
import { CONVERSATION_STATUS } from '../../../../modules/enterprise_search/constants/constants';
import { NotFoundError } from '../../../errors/http.errors';
import { HarnessRun } from '../../../../modules/agent-harness/domain/execution';
import type { TurnLabel } from '../../../../modules/agent-harness/domain/turn-labels';
import type { AccountedConversation } from '../../../../modules/agent-harness/domain/session-import';
import { transactionWrites } from '../transaction-writes/mongo';
import { appendAccounted, SessionWrite } from '../history-source/mongo';
import { failedOutcome } from '../../../../modules/agent-harness/projection/outcome-view';
import {
  ConversationRef,
  ConversationStatus,
  ConversationWriter,
  RunTranscript,
  UserTurn,
} from '../../../../modules/agent-harness/ports/conversation-writer';
import { ANSWER_ROW_TYPES, isAnswerRow } from './answer-rows';
import { hostRowFields } from '../../../../modules/agent-harness/application/host-answer-fields';
import { pinsHistory } from '../../../../modules/agent-harness/domain/admission';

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
});

export class HarnessConversationWriter implements ConversationWriter<Tx> {
  async appendUserTurn(
    ref: ConversationRef,
    turn: UserTurn,
    txHandle: Tx | ClientSession,
    accounted?: AccountedConversation,
  ): Promise<string> {
    const tx = asMongoSession(txHandle);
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
        turn.answers,
      ),
      _id: messageId,
      ...(turn.senderId !== undefined
        ? { senderId: new Types.ObjectId(turn.senderId) }
        : {}),
    };
    const appended = await appendAccounted(
      { _id: ref.sessionId, orgId: ref.orgId },
      tx,
      [message],
      {},
      accounted !== undefined ? { ref, accounted } : undefined,
    );
    if (appended === null) {
      throw new NotFoundError(
        'Chat session not found while allocating message sequence',
      );
    }
    return messageId.toString();
  }

  async hasAnswer(
    ref: ConversationRef,
    answerId: string,
    txHandle: Tx | ClientSession,
  ): Promise<boolean> {
    const tx = asMongoSession(txHandle);
    if (!Types.ObjectId.isValid(answerId)) return false;
    const found = await ChatSessionMessage.exists({
      _id: answerId,
      sessionId: ref.sessionId,
      orgId: ref.orgId,
      messageType: { $in: [...ANSWER_ROW_TYPES] },
    }).session(tx);
    return found !== null;
  }

  async retractLastAnswer(
    ref: ConversationRef,
    answerId: string,
    txHandle: Tx | ClientSession,
  ): Promise<UserTurn | null> {
    const tx = asMongoSession(txHandle);
    if (!Types.ObjectId.isValid(answerId)) return null;
    const tail = (await getMessages(
      ref.sessionId,
      { orgId: ref.orgId, limit: REGENERATE_TAIL_MESSAGES, sort: -1 },
      new MongoTx(tx),
    )) as Array<IMessage & { _id: Types.ObjectId; seq: number }>;
    const answerAt = tail.findIndex((m) => isAnswerRow(m.messageType));
    if (answerAt < 0 || String(tail[answerAt]?._id) !== answerId) return null;
    const question = tail
      .slice(answerAt + 1)
      .find((m) => m.messageType === 'user_query');
    if (question === undefined) return null;
    // row-writer-exempt: the harness's own rows: a durable turn asked again drops its old ones, and the session's ledger, not a row stamp, accounts for them
    await ChatSessionMessage.deleteMany(
      {
        sessionId: ref.sessionId,
        orgId: ref.orgId,
        seq: { $gte: question.seq },
      },
      { session: tx },
    );
    return {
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
      ...(question.command ? { command: question.command } : {}),
      // Asked again, a card reply keeps the option ids it was checked and saved with.
      ...(question.answers?.length ? { answers: question.answers } : {}),
    };
  }

  async runSessionExists(run: HarnessRun): Promise<boolean> {
    return (await ChatSession.exists(durableSession(run))) !== null;
  }

  async saveRunTranscript(
    run: HarnessRun,
    transcript: RunTranscript,
    txHandle: Tx | ClientSession,
  ): Promise<boolean> {
    const tx = asMongoSession(txHandle);
    if (transcript.kind === 'failure') {
      return this.append(
        run,
        tx,
        [
          withHostFields(
            run,
            buildAIFailureResponseMessage(
              transcript.message,
              transcript.parts as IMessagePart[] | undefined,
              runFailureFields(run.runId, transcript),
            ),
          ),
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

  async saveCompletedConversation(
    run: HarnessRun,
    completion: Record<string, unknown>,
    txHandle: Tx | ClientSession,
  ): Promise<boolean> {
    const tx = asMongoSession(txHandle);
    return this.saveAnswer(run, completion, tx, []);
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
    const tx = asMongoSession(txHandle);
    const data = completion as unknown as IAIResponse;
    // A completion is the engine's record, not a checked IAIResponse: it may carry no citations.
    const recorded: { citations?: IAIResponse['citations'] } = data;
    const modelInfo = run.input?.model as IAIModel | undefined;
    const citations = (recorded.citations ?? []).map(
      (citation) =>
        new Citation({
          content: citation.content,
          chunkIndex: citation.chunkIndex,
          citationType: citation.citationType,
          metadata: { ...citation.metadata, orgId: run.orgId },
        }),
    );
    // The card the turn asked goes on its answer too, so the answer read alone still has it.
    const answer = withTurnCard(
      buildAIResponseMessage(
        { data, statusCode: 200 },
        // The answer refers to its citations by id; the documents are saved below, in the same transaction.
        citations.map((citation) => citationDto(citation)),
        modelInfo,
      ),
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
        ...(run.sessionRole === 'collaborator'
          ? { senderId: new Types.ObjectId(run.actorId) }
          : {}),
        ...(label !== undefined ? { label } : {}),
        // Its run was given what earlier turns' tools returned: shown to its asker alone.
        ...(run.earlierResults === true ? { earlierResults: true } : {}),
      });
      // A turn whose host pinned it: the host's fields, as its own routes store them.
      Object.assign(
        answer,
        hostRowFields(run, answer as unknown as Record<string, unknown>, label),
      );
    }
    const change = classifiedFailureChange(data);
    const failure =
      change.status === CONVERSATION_STATUS.FAILED
        ? runFailedOn(run, change.failReason, change.appendError)
        : {};
    const appended = await this.append(run, tx, [...questions, answer], {
      $set: {
        ...modelFields(modelInfo),
        lastActivityAt: Date.now(),
        status: change.status,
        ...failure.$set,
      },
      ...(failure.$push !== undefined ? { $push: failure.$push } : {}),
    });
    if (appended && citations.length > 0) {
      // Alone (MongoDB before 8), each is saved as the legacy save saved it.
      await transactionWrites.insert(tx, Citation, citations, () =>
        Promise.all(
          citations.map((citation) => citation.save({ session: tx })),
        ),
      );
    }
    return appended;
  }

  /** False when the run's durable session no longer exists for its actor. */
  private async append(
    run: HarnessRun,
    txHandle: Tx | ClientSession,
    messages: Array<IMessage | NewMessage>,
    write: SessionWrite,
  ): Promise<boolean> {
    const tx = asMongoSession(txHandle);
    return (
      (await appendAccounted(durableSession(run), tx, messages, write)) !== null
    );
  }

  async setConversationStatus(
    run: Pick<HarnessRun, 'orgId' | 'sessionId' | 'actorId' | 'sessionRole'>,
    status: ConversationStatus,
    now: number,
    txHandle: Tx | ClientSession,
  ): Promise<void> {
    const tx = asMongoSession(txHandle);
    await ChatSession.updateOne(
      {
        _id: run.sessionId,
        orgId: run.orgId,
        ...(run.sessionRole === 'collaborator' ? {} : { userId: run.actorId }),
      },
      { $set: { status, lastActivityAt: now } },
      { session: tx },
    );
  }
}

/** The run's durable session, as its actor may write it. */
const durableSession = (
  run: HarnessRun,
): QueryFilter<IChatSessionDocument> => ({
  _id: run.sessionId,
  orgId: run.orgId,
  // A collaborator's run writes the session admission bound it to (SS2).
  ...(run.sessionRole === 'collaborator' ? {} : { userId: run.actorId }),
  ...(run.agentKey !== undefined
    ? { agentKey: run.agentKey, sessionType: 'agent' }
    : { sessionType: 'chat' }),
  harnessVersion: 'durable-v1',
  isDeleted: false,
});

const MODEL_FIELDS: Array<keyof IAIModel> = [
  'modelKey',
  'modelName',
  'modelProvider',
  'chatMode',
  'modelFriendlyName',
  'reasoningEffort',
];

/** The run's model on the session, field by field, as the legacy save sets it. */
const modelFields = (model?: IAIModel): Record<string, unknown> =>
  Object.fromEntries(
    MODEL_FIELDS.flatMap((field) => {
      const value = model?.[field];
      return value == null ? [] : [[`modelInfo.${field}`, value]];
    }),
  );

/**
 * A run's failure on its session, as the legacy writer records a turn's (`persistFailedTurn`): who asked the run, so
 * `Failed` is said to them alone; and, only for the owner's own run, its reason and its `conversationErrors` entry,
 * which names who asked it and is kept with the session's newest. Why a run failed can quote what it read, so a
 * collaborator's reason stays on its error message, whose reader check decides who sees it.
 */
const runFailedOn = (
  run: HarnessRun,
  reason: string | null | undefined,
  error: NewSessionError | undefined,
): SessionWrite => {
  const asker = new Types.ObjectId(run.actorId);
  if (run.sessionRole === 'collaborator') {
    return { $set: { failedRunBy: asker } };
  }
  return {
    $set: {
      failedRunBy: asker,
      ...(typeof reason === 'string' ? { failReason: reason } : {}),
    },
    ...(error !== undefined
      ? {
          $push: {
            conversationErrors: {
              $each: [{ ...error, timestamp: new Date(), requestedBy: asker }],
              $slice: -MAX_CONVERSATION_ERRORS,
            },
          },
        }
      : {}),
  };
};

/** What marking a conversation failed sets on it (markConversationFailed). */
const failed = (
  run: HarnessRun,
  reason: string,
  code: string,
): SessionWrite => {
  const failure = runFailedOn(run, reason, buildSessionError(reason, code));
  return {
    $set: {
      status: CONVERSATION_STATUS.FAILED,
      lastActivityAt: Date.now(),
      ...failure.$set,
    },
    ...(failure.$push !== undefined ? { $push: failure.$push } : {}),
  };
};

const citationDto = (citation: InstanceType<typeof Citation>): CitationDto => ({
  _id: String(citation._id),
  content: citation.content,
  chunkIndex: citation.chunkIndex,
  citationType: citation.citationType,
  metadata: { ...citation.metadata },
});
