import { ChatSessionMessage } from '../../../../modules/enterprise_search/schema/chat.session.message.schema';
import { idOperator } from '../../id-filter-guard/mongo';
import { mongoTx } from '../durable-transaction/mongo';
import { asMongoSession } from '../durable-transaction/mongo';
import type { Tx } from '../../uow';
import { canonicalJson } from '../../../../modules/agent-harness/contracts/canonical-json';
import { admittedRunKind } from '../../../../modules/agent-harness/domain/run-kind';
import { answerChoiceUsed } from '../../../../modules/agent-harness/domain/followups';
import {
  AnsweredRun,
  answeredRunFrom,
} from '../../../../modules/agent-harness/domain/answered-run';
import mongoose, { ClientSession, Types } from 'mongoose';
import {
  idsMayAnswerACard,
  STORED_CARD_OPTIONS,
  storedHistoryCardReply,
} from '../../../utils/card-options-access';
import {
  admittedOpenCardReply,
  runHistoryTurns,
  storedHistoryTurns,
  withCheckedCardAnswers,
} from './history-turns';
import {
  DURABLE_TRANSACTION_OPTIONS,
  durableCommits,
} from '../durable-transaction/mongo';
import {
  createInTransaction,
  transactionWrites,
} from '../transaction-writes/mongo';
import { MongoTime, mongoServerTime } from '../time/mongo';
import {
  HarnessConflictError,
  HarnessNotFoundError,
  HarnessUnavailableError,
} from '../../../../modules/agent-harness/domain/errors';
import {
  AdmissionIdentity,
  admissionScopeKey,
  AdmitRunCommand,
  RunAdmissionResult,
  RunAdmissionStore,
  notLastAnswer,
  assertPinCurrent,
  rootRunDocument,
  sourcesGivenAsRead,
  rootRunRequirements,
  withAnswersOnlyHistory,
  withPinnedHistory,
  pinnedTurnConflicts,
  withoutWithheldHistory,
  sessionJournalFeatures,
  durableSessionOrigin,
  durableSessionTitle,
} from '../../../../modules/agent-harness/domain/admission';
import { MongoHeadRevisions } from '../../../../modules/control-plane';
import { pinnedHarnessMajor } from '../../../../modules/agent-harness/domain/rollout';
import {
  turnAskedAgain,
  withAskedAgainSources,
} from '../../../../modules/agent-harness/domain/asked-again';
import {
  CompactRequest,
  CompactRequests,
  withCompact,
} from '../../../../modules/agent-harness/domain/compact-requests';
import {
  admittedJournalAppend,
  HarnessRun,
  nodeAppend,
} from '../../../../modules/agent-harness/domain/execution';
import {
  assertReferencesChecked,
  inputQueuedEvent,
  noRunToSteer,
  queuedAgain,
  steeringConflict,
  steeringFeatures,
  assertSteeredByActor,
  steeringRefusal,
  type AddedMessage,
} from '../../../../modules/agent-harness/domain/steering';
import {
  JournalPreparer,
  JournalStore,
  validatingPreparer,
} from '../../../../modules/agent-harness/ports/journal-store';
import { withFeatureExpr } from '../worker-compat-expr/mongo';
import { MongoJournalStore } from '../journal/mongo';
import {
  ChatSessionRepository,
  SessionBinding,
} from '../../../../modules/agent-harness/ports/chat-session-repository';
import type { TurnRole } from '../../../../modules/agent-harness/domain/session-roles';
import {
  MAX_OWN_RUNS,
  writtenByOthers,
  withoutSandboxCommands,
  RunAudience,
  runAudience,
} from '../../../../modules/agent-harness/domain/session-audience';
import { givesEarlierResults } from '../../../../modules/enterprise_search/utils/earlier-turns';
import {
  LabelledTurn,
  MAX_VISIBLE_RUNS,
  parseTurnLabel,
} from '../../../../modules/agent-harness/domain/turn-labels';
import {
  NextRunEraser,
  NextRunOutcome,
  NextRunQueue,
  NextRunRecord,
  queuedNextRun,
  assertSteerable,
  waitsAsNextRun,
  withoutInput,
} from '../../../../modules/agent-harness/domain/next-runs';
import {
  PINNED_HISTORY_FEATURE,
  principalRefFor,
} from '../../../../modules/agent-harness/domain/run-spec';
import {
  ConversationWriter,
  RetractedQuestion,
  UserTurn,
} from '../../../../modules/agent-harness/ports/conversation-writer';
import type { StoredAnswer } from '../../../../modules/agent-harness/domain/started-actions';
import { assertMayAskAgain } from '../../../../modules/agent-harness/application/ask-again';
import { refuseRepeatedAction } from '../../../../modules/agent-harness/application/started-actions';
import { runExists } from '../execution/mongo';
import { HistorySource } from '../../../../modules/agent-harness/ports/history-source';
import {
  AccountedConversation,
  EMPTY_LEDGER,
  ImportPlan,
  planSessionImport,
  SessionImportSummary,
  historyEvents,
} from '../../../../modules/agent-harness/domain/session-import';
import { SessionImportContent } from '../../../../modules/agent-harness/application/session-import-content';
import { RunHistoryContent } from '../../../../modules/agent-harness/application/run-history-content';
import {
  RunInputSeal,
  UNSEALED_RUN_INPUT,
} from '../../../../modules/agent-harness/application/run-input-seal';
import { DispatchOutbox } from '../../../../modules/agent-harness/ports/dispatch-outbox';
import {
  actorRefusal,
  ADMISSION_QUOTAS,
  cappedQuotas,
  AdmissionQuotas,
  assertHeldQuotas,
  QUOTA_ACTIVE_STATUSES,
  runsAhead,
} from '../../../../modules/agent-harness/domain/admission-quotas';
import {
  AdmissionQuotaHold,
  AdmissionQuotaMetrics,
  MongoAdmissionQuotaLedger,
  TwinInFlight,
} from '../admission-quota-ledger/mongo';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from '../../../../modules/agent-harness/application/harness-log';
import {
  AgentAdmissionReceiptModel,
  AgentEventCounterModel,
  AgentEventModel,
  AgentNextRunModel,
  AgentRunModel,
  runFromDocument,
} from '../execution/schema/execution.schema';
import { envFlag } from '../../../utils/env-flags';
import { RunKeyDigest } from '../../../../modules/agent-harness/domain/run-key-digest';
import { platformRunKeyDigest } from '../../../../modules/agent-harness/adapters/crypto/platform-run-key-digest';
import {
  appliedScopeOf,
  broughtWithQuestion,
} from '../../../../modules/enterprise_search/utils/stored-scope';

const activeSessionKey = (orgId: string, sessionId: string): string =>
  JSON.stringify([orgId, sessionId]);

function isDuplicateKeyError(error: unknown): boolean {
  return (
    typeof error === 'object' &&
    error !== null &&
    'code' in error &&
    error.code === 11000
  );
}

export interface MongoRunAdmissionStoreOptions {
  sessions: ChatSessionRepository<Tx>;
  history: HistorySource<Tx>;
  conversations: ConversationWriter<Tx>;
  dispatches: DispatchOutbox<Tx>;
  transactionsAvailable?: boolean;
  time?: MongoTime;
  journal?: JournalStore<Tx>;
  quotas?: AdmissionQuotas;
  journals?: JournalPreparer;
  importContent?: SessionImportContent;
  /** Where a run's history is kept by reference (QA22-F2); inline when omitted. */
  historyContent?: RunHistoryContent;
  /** Seals the run's query in its document and receipt (LCFIX); kept in plaintext when omitted. */
  inputs?: RunInputSeal;
  runKeys?: RunKeyDigest;
  logger?: HarnessLogger;
  quotaMetrics?: AdmissionQuotaMetrics;
}

/** The head rows an admission holds its pin to: stateless point reads. */
const HEADS = new MongoHeadRevisions();
/** How long the server looks for an answer the chat's own runs did not make; unanswered, no turn of others is given. */
const OTHER_ANSWERS_READ_MS = 5_000;

/**
 * Mongo-specific unit of work for the complete public admission boundary.
 * ChatSession, user message, run, initial event, dispatch outbox row, and receipt
 * are committed in one transaction; application code sees only RunAdmissionStore.
 */
/** The command a queued next turn keeps: no claim hold, which its own admission decides. */
const withoutClaimHold = ({
  claimHoldMs: _hold,
  ...command
}: AdmitRunCommand): AdmitRunCommand => command;

export class MongoRunAdmissionStore
  implements RunAdmissionStore, NextRunQueue, NextRunEraser, CompactRequests
{
  private readonly sessions: ChatSessionRepository<Tx>;
  private readonly history: HistorySource<Tx>;
  private readonly conversations: ConversationWriter<Tx>;
  private readonly dispatches: DispatchOutbox<Tx>;
  private readonly transactionsAvailable: boolean;
  private readonly time: MongoTime;
  private readonly journal: JournalStore<Tx>;
  private readonly quotas: AdmissionQuotas;
  private readonly journals: JournalPreparer;
  private readonly importContent: SessionImportContent;
  private readonly historyContent: RunHistoryContent;
  private readonly inputs: RunInputSeal;
  private readonly runKeys: RunKeyDigest;
  private readonly logger: HarnessLogger;
  private readonly quotaLedger = new MongoAdmissionQuotaLedger();
  private readonly quotaMetrics: AdmissionQuotaMetrics | undefined;

  constructor(options: MongoRunAdmissionStoreOptions) {
    this.sessions = options.sessions;
    this.history = options.history;
    this.conversations = options.conversations;
    this.dispatches = options.dispatches;
    this.transactionsAvailable =
      options.transactionsAvailable ?? envFlag('REPLICA_SET_AVAILABLE');
    this.time = options.time ?? mongoServerTime;
    this.journal = options.journal ?? new MongoJournalStore(this.time);
    this.quotas = options.quotas ?? ADMISSION_QUOTAS;
    this.journals = options.journals ?? validatingPreparer;
    this.importContent =
      options.importContent ?? new SessionImportContent(null, null);
    this.historyContent =
      options.historyContent ?? new RunHistoryContent(null, null);
    this.inputs = options.inputs ?? UNSEALED_RUN_INPUT;
    this.runKeys = options.runKeys ?? platformRunKeyDigest();
    this.logger = options.logger ?? silentHarnessLogger;
    this.quotaMetrics = options.quotaMetrics;
  }

  async admit(
    command: AdmitRunCommand,
    callerNow: number,
  ): Promise<RunAdmissionResult> {
    if (!this.transactionsAvailable) {
      throw new HarnessUnavailableError(
        'Durable agent runs require MongoDB replica-set transactions',
      );
    }
    if (
      ![command.orgId, command.actorId].every((value) =>
        Types.ObjectId.isValid(value),
      )
    ) {
      throw new HarnessNotFoundError();
    }
    if (
      command.sessionId !== null &&
      !Types.ObjectId.isValid(command.sessionId)
    ) {
      throw new HarnessNotFoundError();
    }
    // The caller chose a duration; timestamps and the deadline are anchored on
    // DB time so a skewed Node clock cannot shorten or stretch the run.
    const now = await this.time.read();
    const absoluteDeadlineAt = now + (command.absoluteDeadlineAt - callerNow);
    if (absoluteDeadlineAt <= now) {
      throw new HarnessConflictError(
        'DEADLINE_EXCEEDED',
        'Run deadline must be in the future',
      );
    }

    const scopeKey = admissionScopeKey(command);
    const sessionId = command.sessionId ?? new Types.ObjectId().toString();
    const role: TurnRole =
      command.asCollaborator === true ? 'collaborator' : 'owner';
    const mongoSession = await mongoose.startSession();
    const hold = new AdmissionQuotaHold(
      this.quotaLedger,
      cappedQuotas(this.quotas, command.quotaCaps),
      { ...command, admission: scopeKey },
      this.quotaMetrics,
    );
    try {
      let result: RunAdmissionResult | undefined;
      let createdSession: RunAdmissionResult['createdSession'];
      const attempt = async (): Promise<void> => {
        durableCommits.begin(mongoSession);
        createdSession = undefined;
        const previous = await AgentAdmissionReceiptModel.findOne({ scopeKey })
          .session(mongoSession)
          .lean();
        if (previous) {
          result = await this.readReceipt(
            previous.payloadHash,
            previous.result,
            command.payloadHash,
          );
          return;
        }

        if (command.steerOnly === true && command.sessionId === null) {
          throw noRunToSteer();
        }
        if (command.regenerate !== undefined && command.sessionId === null) {
          throw notLastAnswer();
        }
        let previousConversations: Array<Record<string, unknown>> = [];
        // The turns as stored, before the sender's history stubbed others' (decides text typed after their card).
        let storedTurns: Array<Record<string, unknown>> = [];
        let sourcesGiven = command.sourcesGiven;
        let imported: ImportPlan | null = null;
        let binding: SessionBinding | null = null;
        let replaced: StoredAnswer | null = null;
        // The session's counters and ledger as this transaction leaves them: the turn's write needs no read of it.
        let accounted: AccountedConversation = {
          lastSeq: 0,
          ledger: EMPTY_LEDGER,
          rev: 0,
        };
        const sessionScope = {
          orgId: command.orgId,
          actorId: command.actorId,
          sessionId,
          ...(command.agentKey !== undefined
            ? { agentKey: command.agentKey }
            : {}),
        };
        if (command.sessionId === null) {
          createdSession = { title: durableSessionTitle(command) };
          await this.sessions.createDurableSession(
            {
              ...sessionScope,
              title: createdSession.title,
              model: command.input.model,
              now,
              ...(command.trigger !== undefined
                ? { origin: durableSessionOrigin(command) }
                : {}),
            },
            mongoTx(mongoSession),
          );
        } else {
          binding = await this.sessions.bindDurableSession(
            sessionScope,
            now,
            mongoTx(mongoSession),
            role,
          );
          if (binding === null) throw new HarnessNotFoundError();
          accounted = binding.accounted;
          if (command.regenerate !== undefined) {
            replaced = await this.conversations.findAnswer(
              { orgId: command.orgId, sessionId },
              command.regenerate.messageId,
              mongoTx(mongoSession),
            );
            if (replaced === null) throw new HarnessNotFoundError();
            assertMayAskAgain(replaced, {
              actorId: command.actorId,
              harnessMajor: command.harnessMajor,
              ownerId: binding.ownerId,
              role,
            });
          }
          const active = await AgentRunModel.findOne({
            activeSessionKey: activeSessionKey(command.orgId, sessionId),
          })
            .session(mongoSession)
            .lean();
          if (active) {
            const activeRun = runFromDocument(active);
            // A `/run` is one at a time per chat (SLASH3): never steered into a reply, never queued behind one. Nor is a turn
            // whose host pinned its earlier turns: a steer or a queued next run would not carry them.
            if (
              command.nextRunId !== undefined ||
              command.regenerate !== undefined ||
              pinnedTurnConflicts(activeRun, command) ||
              command.input.sandboxCommand !== undefined ||
              // A re-answer from a pick runs as its own run: steered, its pick would be lost.
              command.input.answerChoice !== undefined
            ) {
              throw new HarnessConflictError(
                'RUN_ACTIVE',
                'The session already has an active root run',
                undefined,
                activeRun.runId,
              );
            }
            assertSteerable(activeRun, command);
            result = waitsAsNextRun(activeRun, command)
              ? await this.enqueueNextRun(
                  { ...withoutWithheldHistory(command), absoluteDeadlineAt },
                  activeRun,
                  now,
                  mongoSession,
                  hold,
                )
              : await this.steer(
                  command,
                  active as unknown as Record<string, unknown>,
                  now,
                  mongoSession,
                  hold,
                );
            await createInTransaction(
              mongoSession,
              AgentAdmissionReceiptModel,
              [
                {
                  scopeKey,
                  payloadHash: command.payloadHash,
                  result: {
                    ...result,
                    run: await this.inputs.seal(result.run),
                  },
                  createdAt: now,
                },
              ],
            );
            return;
          }
          if (command.steerOnly === true) throw noRunToSteer();
        }
        const answerChoice = command.input.answerChoice;
        if (answerChoice !== undefined) {
          // Marked in this transaction: a refusal below takes it back, and a retry under the same key replays above.
          const marked = await AgentRunModel.updateOne(
            {
              orgId: command.orgId,
              sessionId,
              actorId: command.actorId,
              status: 'completed',
              answerChoicePicked: { $exists: false },
              'answerChoices.id': answerChoice.blockId,
            },
            { $set: { answerChoicePicked: answerChoice.blockId } },
            { session: mongoSession },
          );
          if (marked.modifiedCount !== 1) throw answerChoiceUsed();
        }
        // A refusal throws and aborts the transaction: nothing is written.
        await this.enforceQuotas(command, hold, now, mongoSession);
        let audience: RunAudience | null = null;
        // The history as stored, options of records included: read only to check a card reply's ids.
        let cardTurns: Array<Record<string, unknown>> | undefined;
        // Present once a run was admitted here; it also says what the
        // session's stream holds that this run will fold (SS1).
        const sessionCounter =
          command.sessionId === null
            ? null
            : await AgentEventCounterModel.findOne({
                orgId: command.orgId,
                sessionId,
              })
                .session(mongoSession)
                .lean();
        let input = command.input;
        let named: Pick<AdmitRunCommand, 'historySources'> = command;
        let turn: UserTurn = {
          query: command.input.query,
          ...appliedScopeOf(command.input),
          chatMode: command.input.model.chatMode,
          attachments: command.input.attachments,
          // Said on the question itself: a chat can change hands, and its rows then do not say whose they were.
          filesPutBy: command.input.attachments.map(({ recordId }) => ({
            recordId: String(recordId),
            userId: command.actorId,
          })),
          ...(command.input.command !== undefined
            ? { command: command.input.command }
            : {}),
        };
        let added: AddedMessage[] = [];
        // The question a regenerate asks again, as stored: its open-card decision is kept, not made again.
        let askedAgain: RetractedQuestion | undefined;
        if (command.regenerate !== undefined && replaced !== null) {
          await refuseRepeatedAction<Tx>(
            {
              hasRun: runExists,
              readRun: (...read) => this.journal.readRun(...read),
            },
            command.orgId,
            replaced,
            mongoTx(mongoSession),
          );
          const retracted = await this.conversations.retractLastAnswer(
            { orgId: command.orgId, sessionId },
            command.regenerate.messageId,
            mongoTx(mongoSession),
          );
          if (retracted === null) throw notLastAnswer();
          const { added: messages, ...asked } = retracted;
          askedAgain = asked;
          added = messages;
          ({ turn, input } = turnAskedAgain(
            command,
            asked,
            (binding as SessionBinding).ownerId,
          ));
          named = withAskedAgainSources(command, broughtWithQuestion(turn));
        }
        if (command.sessionId !== null) {
          // Capture history inside the admission transaction, before the new
          // user message is appended. The worker therefore receives the same
          // authoritative transcript shape as the legacy stream and never
          // trusts a browser-supplied history array.
          const { ownerId, neverHandedOver } = binding as SessionBinding;
          const ref = {
            orgId: command.orgId,
            sessionId,
            ownerId,
            neverHandedOver,
          };
          const history = await this.history.read(
            ref,
            mongoTx(mongoSession),
            accounted,
          );
          sourcesGiven = sourcesGivenAsRead(command, history.messages);
          audience = await this.audienceOf(
            command,
            role,
            binding as SessionBinding,
            sessionCounter?.actors ?? [],
            writtenByOthers(
              history.messages.flatMap((m) => m.turns),
              command.actorId,
              ownerId,
            ),
            mongoSession,
          );
          const sender =
            audience === null
              ? null
              : {
                  senderRef: principalRefFor(command.actorId),
                  ownerRef: audience.ownerRef,
                };
          const { readByOthers } = binding as SessionBinding;
          storedTurns = storedHistoryTurns(history);
          previousConversations = runHistoryTurns(
            history,
            sender,
            readByOthers,
          );
          // The run's history withholds every option that names a record, so a reply's ids are checked against the
          // cards as stored, in the turns this person's history holds.
          // Ids the worker does not read, and a regenerate's stored ones, are read the same way.
          if (
            input.cardAnswers !== undefined ||
            command.withheldCardAnswers !== undefined ||
            turn.answers !== undefined
          ) {
            cardTurns = runHistoryTurns(
              await this.history.read(
                ref,
                mongoTx(mongoSession),
                accounted,
                STORED_CARD_OPTIONS,
              ),
              sender,
              readByOthers,
            );
          }
          // A v1 run has no journal to import into (v1 is failed on claim).
          if (command.harnessMajor === 2) {
            // Whether a run was ever admitted here, not whether the stream has
            // events: a share journals onto a session that never ran (SS1).
            const planned = planSessionImport(history, sessionCounter !== null);
            imported = planned.plan;
            // Saved with the user's turn, in its one write of the session.
            accounted = {
              ...accounted,
              lastSeq: history.lastSeq,
              ledger: planned.ledger,
            };
          }
        }

        // A card reply's option ids count only as far as they check against the cards this person's history showed:
        // the run gets those, the user's message keeps them, and ids the client made up reach neither.
        const sentCardAnswers =
          input.cardAnswers ??
          (askedAgain === undefined ? command.withheldCardAnswers : turn.answers);
        ({ input, turn } = withCheckedCardAnswers(
          input,
          turn,
          cardTurns ?? [],
          idsMayAnswerACard(
            input.query,
            admittedOpenCardReply(
              previousConversations,
              input.query,
              now,
              askedAgain,
              storedTurns,
            ),
          ),
          askedAgain === undefined ? command.withheldCardAnswers : undefined,
        ));
        // After a card of records the reply is stored, and read by the run, as the ids its turn keeps say it, read by the
        // worker or not: never a client's text.
        const replyText = storedHistoryCardReply(
          cardTurns ?? previousConversations,
          input.query,
          sentCardAnswers,
          turn.answers,
        );
        if (replyText !== input.query) {
          input = { ...input, query: replyText };
          turn = { ...turn, query: replyText };
        }
        // Text typed after a card is the card's answer or a request of its own as of now, the run's admission: kept with
        // the message, so every later read agrees with the run (which decides it as of the same time).
        const open = admittedOpenCardReply(
          previousConversations,
          input.query,
          now,
          askedAgain,
          storedTurns,
        );
        if (open !== undefined) turn = { ...turn, openCardReply: open };

        // The host chose the earlier turns this run's model is given: exactly those, as it shaped them, in a new
        // conversation too. An existing session's history is still read above, so its journal imports what it holds.
        if (command.pinnedHistory !== undefined) {
          previousConversations = withoutSandboxCommands(
            structuredClone([...command.pinnedHistory]),
          );
        }

        if (command.sessionId !== null && sessionCounter?.compactRequest) {
          // The person's /compact waiting on the session (SLASH2 C2): this run takes it, in this transaction.
          input = withCompact(
            input,
            command.harnessMajor,
            sessionCounter.compactRequest,
            command.pinnedHistory !== undefined,
          );
          if (input.compact !== undefined) {
            await AgentEventCounterModel.updateOne(
              { orgId: command.orgId, sessionId },
              { $unset: { compactRequest: 1 } },
              { session: mongoSession },
            );
          }
        }

        const userMessageKey = await this.conversations.appendUserTurn(
          { orgId: command.orgId, sessionId },
          {
            ...turn,
            ...(role === 'collaborator' ? { senderId: command.actorId } : {}),
            ...(command.pinnedHistory !== undefined
              ? {
                  // The run that answers it, as the classic loop names it on a question: who asks while it runs is read from it.
                  hostFields: {
                    ...(command.turnRows?.question ?? {}),
                    runId: command.runId,
                  },
                }
              : {}),
          },
          mongoTx(mongoSession),
          accounted,
        );

        const run: HarnessRun & { activeSessionKey: string } = {
          ...rootRunDocument(command, {
            sessionId,
            userMessageKey,
            idempotencyKey: this.runKeys.digest(
              command.orgId,
              command.idempotencyKey,
            ),
            absoluteDeadlineAt,
            input: structuredClone(input),
            now,
          }),
          activeSessionKey: activeSessionKey(command.orgId, sessionId),
          ...(sourcesGiven !== undefined ? { sourcesGiven } : {}),
          ...(audience !== null ? { sessionRole: audience.sessionRole } : {}),
          // Given what earlier turns' tools returned (a chat nobody else reads, or turns its host pinned so): its answer is marked so.
          // A turn whose host pinned it stores the host's fields on its answer too.
          ...(givesEarlierResults(previousConversations)
            ? { earlierResults: true as const }
            : {}),
          ...(command.pinnedHistory !== undefined &&
          (command.turnRows?.answer !== undefined ||
            command.turnRows?.basis !== undefined)
            ? {
                turnRows: {
                  ...(command.turnRows.answer !== undefined
                    ? { answer: structuredClone(command.turnRows.answer) }
                    : {}),
                  ...(command.turnRows.basis !== undefined
                    ? { basis: structuredClone(command.turnRows.basis) }
                    : {}),
                },
              }
            : {}),
        };
        const history = await this.historyContent.store(
          run,
          previousConversations,
          mongoSession,
        );
        if (history === null && run.input) {
          run.input.previousConversations = previousConversations;
        }
        // A chat others read is shared for memory as for its history: the actor's personal memories stay out.
        const shared =
          audience !== null ||
          binding?.readByOthers === true ||
          command.pinnedHistory !== undefined;
        const memory =
          (shared ? command.memory?.shared : command.memory?.personal) ?? null;
        const requires = withPinnedHistory(
          withAnswersOnlyHistory(
            rootRunRequirements(
              run,
              command,
              sessionCounter?.journalFeatures ?? [],
              audience,
              memory,
            ),
            binding?.readByOthers === true,
          ),
          command.pinnedHistory !== undefined,
        );
        if (requires !== undefined) run.requires = requires;
        // The messages added to the replaced answer wait on this run, in the unit that removed them.
        const again = queuedAgain(run, added);
        Object.assign(run, again.fields);
        if (command.resolved !== undefined) {
          // The linearisation point (02-lld §6.3): a control-plane write committed after the pin was read refuses it.
          assertPinCurrent(
            command,
            await HEADS.heads(command.orgId, mongoSession),
          );
        }
        const sealed = await this.inputs.seal(run);
        await createInTransaction(mongoSession, AgentRunModel, [
          {
            ...sealed,
            ...(command.resolved !== undefined
              ? { resolved: canonicalJson(command.resolved) }
              : {}),
            agentDefinition: command.agentDefinition ?? null,
            engineProfile: command.engineProfile ?? null,
            ...(command.codeTaskAutoRoute === false
              ? { codeTaskAutoRoute: false }
              : {}),
            ...(command.repository !== undefined
              ? { repository: command.repository }
              : {}),
            ...(command.gates !== undefined ? { gates: command.gates } : {}),
            ...(command.answered !== undefined
              ? { answered: command.answered }
              : {}),
            modelAccess: command.modelAccess ?? null,
            via: command.via,
            ...(command.surface !== undefined
              ? { surface: command.surface }
              : {}),
            ...(audience !== null ? { audience } : {}),
            ...(command.trigger !== undefined
              ? { trigger: command.trigger }
              : {}),
            ...(memory !== null ? { memory } : {}),
            ...(history !== null
              ? { input: { ...sealed.input, historyRef: history } }
              : {}),
          },
        ]);
        let importSummary: SessionImportSummary | undefined;
        if (run.harnessMajor === 2) {
          let importEvent = historyEvents(named);
          if (imported !== null) {
            const stored = await this.importContent.store(
              run,
              imported,
              mongoSession,
            );
            importEvent = historyEvents(named, {
              plan: imported,
              ref: stored.ref,
            });
            importSummary = {
              upToMessageSeq: imported.upToMessageSeq,
              messages: imported.turns.length,
              digest: stored.ref.hash,
              replacesHistory: imported.replacesHistory,
              sealed: stored.sealed,
              ...(imported.mismatch !== undefined
                ? { mismatch: imported.mismatch }
                : {}),
            };
          }
          await this.journal.append(
            admittedJournalAppend(
              run,
              command.via,
              importEvent,
              admittedRunKind(run, command.trigger !== undefined),
              command.notices,
            ),
            mongoTx(mongoSession),
          );
          if (again.events.length > 0) {
            await this.journal.append(
              await this.journals.prepare(
                nodeAppend(run, again.events),
                mongoSession,
              ),
              mongoTx(mongoSession),
            );
          }
        }

        const journalled = [
          ...sessionJournalFeatures(run, command),
          ...again.features,
        ];
        const counter = await AgentEventCounterModel.findOneAndUpdate(
          { orgId: command.orgId, sessionId },
          {
            $inc: { nextEventSeq: 1 },
            $addToSet: {
              actors: command.actorId,
              // Every later run of the session folds this run's sessionRole (SS1 rule), and what its gates journal.
              ...(journalled.length > 0
                ? {
                    journalFeatures: {
                      $each: journalled,
                    },
                  }
                : {}),
            },
          },
          {
            upsert: true,
            returnDocument: 'after',
            setDefaultsOnInsert: true,
            session: mongoSession,
          },
        ).lean();
        const eventSeq = counter.nextEventSeq;
        await createInTransaction(mongoSession, AgentEventModel, [
          {
            orgId: command.orgId,
            sessionId,
            runId: command.runId,
            eventSeq,
            commitSeq: 0,
            type: 'run_queued',
            data: {},
            createdAt: now,
          },
        ]);
        // An inline run is claimed by the process that admitted it; the
        // sweeper dispatches it only if that claim does not come.
        if (run.profile === 'dispatched') {
          await this.dispatches.enqueue(
            [
              {
                orgId: command.orgId,
                commandId: command.dispatchCommandId,
                runId: command.runId,
                kind: 'run_ready',
                createdAt: now,
              },
            ],
            mongoTx(mongoSession),
          );
        }

        const { activeSessionKey: _active, ...publicRun } = run;
        result = {
          sessionId,
          userMessageKey,
          run: structuredClone(publicRun),
          firstEventSeq: eventSeq,
          lastEventSeq: eventSeq,
          created: true,
          ...(importSummary !== undefined ? { imported: importSummary } : {}),
        };
        await createInTransaction(mongoSession, AgentAdmissionReceiptModel, [
          {
            scopeKey,
            payloadHash: command.payloadHash,
            // The run's own sealed input: an inline history is sealed once per admission (GAPS2-1).
            result: { ...result, run: { ...result.run, input: sealed.input } },
            createdAt: now,
          },
        ]);
      };
      for (;;) {
        try {
          await mongoSession.withTransaction(async () => {
            // Before the transaction's first read fixes its snapshot: whoever
            // reserves after this admission's hold ended then reads its run.
            await hold.reserve(now);
            // The admission's inserts go in one command at its end (PERF-E2): nothing in it reads them back.
            await transactionWrites.begin(mongoSession);
            await attempt();
            await transactionWrites.flush(mongoSession);
            hold.committing();
          }, DURABLE_TRANSACTION_OPTIONS);
          break;
        } catch (error) {
          if (!(error instanceof TwinInFlight)) throw error;
          await hold.afterTwin();
        }
      }
      hold.committed();
      if (!result)
        throw new Error('Admission transaction completed without a result');
      await durableCommits.committed(mongoSession);
      return structuredClone({
        ...result,
        run: await this.inputs.open(result.run),
        ...(createdSession !== undefined ? { createdSession } : {}),
      });
    } catch (error) {
      if (!isDuplicateKeyError(error)) throw error;
      const previous = await AgentAdmissionReceiptModel.findOne({
        scopeKey,
      }).lean();
      if (previous) {
        return await this.readReceipt(
          previous.payloadHash,
          previous.result,
          command.payloadHash,
        );
      }
      if (
        await AgentRunModel.exists({
          activeSessionKey: activeSessionKey(command.orgId, sessionId),
        })
      ) {
        throw new HarnessConflictError(
          'RUN_ACTIVE',
          'The session already has an active root run',
        );
      }
      throw new HarnessConflictError(
        'IDEMPOTENCY_CONFLICT',
        'A durable admission identifier is already in use',
      );
    } finally {
      await this.settleQuotas(hold, command);
      durableCommits.discard(mongoSession);
      await mongoSession.endSession();
    }
  }

  private async settleQuotas(
    hold: AdmissionQuotaHold,
    command: AdmitRunCommand,
  ): Promise<void> {
    try {
      await hold.settle();
    } catch (error) {
      this.logger.warn(
        'admission.quota_release_failed',
        harnessLogMeta('admission.quota_release_failed', {
          orgId: command.orgId,
          runId: command.runId,
          errorType: error instanceof Error ? error.name : typeof error,
          choice: 'hold_lapses',
        }),
      );
    }
  }

  /**
   * Whose turns the run may see (SS2), when it is in a shared context: its
   * actor's earlier root runs of the session, read in the admission's
   * transaction (one indexed read, paid only in a shared context).
   */
  private async audienceOf(
    command: AdmitRunCommand,
    role: TurnRole,
    binding: SessionBinding,
    actors: readonly string[],
    othersWrote: boolean,
    sessionHandle: Tx | ClientSession,
  ): Promise<RunAudience | null> {
    const session = asMongoSession(sessionHandle);
    const context = {
      ownerId: binding.ownerId,
      shared: binding.shared,
      ...(binding.takenOver === true ? { takenOver: true } : {}),
      actors,
      othersWrote,
    };
    if (runAudience(command.actorId, role, context, []) === null) return null;
    const own = await AgentRunModel.find({
      orgId: command.orgId,
      sessionId: command.sessionId,
      actorId: command.actorId,
      parent: null,
    })
      .sort({ createdAt: -1 })
      .limit(MAX_OWN_RUNS)
      .select('runId')
      .session(session)
      .lean();
    return runAudience(
      command.actorId,
      role,
      context,
      own.map((run) => run.runId).reverse(),
      command.visibleRuns ?? [],
    );
  }

  /**
   * A message to someone else's running task waits for it to end (SS2): the
   * admission as decided now is kept, and the active run's document is
   * written under its status, so this and the run's terminal commit cannot
   * miss each other. Only the rate windows count it.
   */
  private async enqueueNextRun(
    command: AdmitRunCommand,
    active: HarnessRun,
    now: number,
    sessionHandle: Tx | ClientSession,
    hold: AdmissionQuotaHold,
  ): Promise<RunAdmissionResult> {
    const session = asMongoSession(sessionHandle);
    await this.enforceQuotas(command, hold, now, session, false);
    const touched = await AgentRunModel.findOneAndUpdate(
      { orgId: active.orgId, runId: active.runId, status: active.status },
      { $inc: { nextRunsQueued: 1 } },
      { returnDocument: 'after', session },
    ).lean();
    if (!touched) {
      throw new HarnessConflictError(
        'RUN_ACTIVE',
        'The session already has an active root run',
      );
    }
    const ahead = await AgentNextRunModel.countDocuments({
      orgId: active.orgId,
      sessionId: active.sessionId,
      status: 'pending',
    }).session(session);
    const id = new Types.ObjectId().toString();
    await AgentNextRunModel.create(
      [
        {
          _id: id,
          orgId: active.orgId,
          sessionId: active.sessionId,
          actorId: command.actorId,
          runId: command.runId,
          behindRunId: active.runId,
          status: 'pending',
          // A next turn is held, if at all, when its own admission runs.
          command: structuredClone(
            withoutClaimHold(command),
          ) as unknown as Record<string, unknown>,
          createdAt: now,
        },
      ],
      { session },
    );
    return {
      sessionId: active.sessionId,
      userMessageKey: '',
      run: withoutInput(runFromDocument(touched)),
      firstEventSeq: 0,
      lastEventSeq: 0,
      created: true,
      nextRun: queuedNextRun({ id, runId: command.runId }, ahead + 1),
    };
  }

  async nextPending(
    orgId: string,
    sessionId: string,
  ): Promise<NextRunRecord | null> {
    const document = await AgentNextRunModel.findOne({
      orgId,
      sessionId,
      status: 'pending',
    })
      .sort({ createdAt: 1, _id: 1 })
      .lean();
    if (
      !document ||
      document.command === null ||
      document.command === undefined
    ) {
      return null;
    }
    return {
      id: document._id,
      orgId: document.orgId,
      sessionId: document.sessionId,
      actorId: document.actorId,
      runId: document.runId,
      behindRunId: document.behindRunId,
      command: structuredClone(document.command) as unknown as AdmitRunCommand,
      createdAt: document.createdAt,
    };
  }

  async drainable(
    limit: number,
  ): Promise<Array<{ orgId: string; sessionId: string }>> {
    const waiting = await AgentNextRunModel.aggregate<{
      _id: { orgId: string; sessionId: string };
    }>([
      { $match: { status: 'pending' } },
      {
        $group: {
          _id: { orgId: '$orgId', sessionId: '$sessionId' },
          first: { $min: '$createdAt' },
        },
      },
      { $sort: { first: 1 } },
      { $limit: Math.max(limit, 1) },
    ]);
    const idle: Array<{ orgId: string; sessionId: string }> = [];
    for (const { _id } of waiting) {
      const busy = await AgentRunModel.exists({
        activeSessionKey: activeSessionKey(_id.orgId, _id.sessionId),
      });
      if (!busy) idle.push({ orgId: _id.orgId, sessionId: _id.sessionId });
    }
    return idle;
  }

  async settleNextRun(
    orgId: string,
    id: string,
    outcome: NextRunOutcome,
    now: number,
  ): Promise<void> {
    await AgentNextRunModel.updateOne(
      { _id: id, orgId, status: 'pending' },
      {
        $set: {
          status: outcome.status,
          settledAt: now,
          ...(outcome.status === 'admitted'
            ? { runId: outcome.runId }
            : { reason: outcome.reason }),
        },
        // Admitted, the message lives on in the conversation; refused, it is dropped.
        $unset: { command: 1 },
      },
    );
  }

  async dropNextRuns(orgId: string, sessionId: string): Promise<number> {
    const { deletedCount } = await AgentNextRunModel.deleteMany({
      orgId,
      sessionId,
    });
    // The person's waiting /compact holds their focus text: erased with the session, though its counter is kept.
    await AgentEventCounterModel.updateOne(
      { orgId, sessionId },
      { $unset: { compactRequest: 1 } },
    );
    return deletedCount;
  }

  /**
   * The message joins the session's active run (steering, T2): its seq is
   * allocated on the run, and `input.queued` carries the text. Only the
   * rate windows count it; it adds no run.
   */
  private async steer(
    command: AdmitRunCommand,
    active: Record<string, unknown>,
    now: number,
    sessionHandle: Tx | ClientSession,
    hold: AdmissionQuotaHold,
  ): Promise<RunAdmissionResult> {
    const session = asMongoSession(sessionHandle);
    const run = runFromDocument(active);
    assertSteeredByActor(run, command.actorId);
    const refused = steeringRefusal(run, command.input);
    if (refused !== null) throw steeringConflict(refused);
    assertReferencesChecked(command.input, command.referencesAuthorized);
    await this.enforceQuotas(command, hold, now, session, false);
    const updated = await AgentRunModel.findOneAndUpdate(
      { orgId: run.orgId, runId: run.runId, status: run.status },
      [
        { $set: { inputSeq: { $add: [{ $ifNull: ['$inputSeq', 0] }, 1] } } },
        {
          $set: {
            pendingInputs: {
              $concatArrays: [
                { $ifNull: ['$pendingInputs', []] },
                ['$inputSeq'],
              ],
            },
            // From now on only a worker that folds queued input may take it (RU-2).
            requires: withFeatureExpr(...steeringFeatures(command.input)),
          },
        },
      ],
      { updatePipeline: true, returnDocument: 'after', session },
    ).lean();
    if (!updated) throw steeringConflict('cancelling');
    const queued = runFromDocument(updated);
    const messageSeq = queued.inputSeq ?? 1;
    await this.journal.append(
      await this.journals.prepare(
        nodeAppend(queued, [
          inputQueuedEvent(messageSeq, command.input, command.actorId),
        ]),
        session,
      ),
      mongoTx(session),
    );
    await AgentEventCounterModel.updateOne(
      { orgId: queued.orgId, sessionId: queued.sessionId },
      {
        $addToSet: {
          journalFeatures: { $each: steeringFeatures(command.input) },
        },
      },
      { upsert: true, session },
    );
    return {
      sessionId: queued.sessionId,
      userMessageKey: queued.userMessageKey,
      run: queued,
      firstEventSeq: 0,
      lastEventSeq: 0,
      created: true,
      queued: { messageSeq },
    };
  }

  /**
   * The actor's and the org's places were reserved before the transaction (`hold`), where admissions of one person
   * or of the whole org do not abort each other (PERFB-F1, DOS-MONGO-1): the active runs of each are the ones this
   * snapshot holds and the ones of admissions that reserved earlier and are not in it yet, so two admissions cannot
   * both take the last place. Nothing here writes, so a refusal aborts nobody else.
   * `countsActive` false: the rate windows alone (a steering message).
   */
  private async enforceQuotas(
    command: AdmitRunCommand,
    hold: AdmissionQuotaHold,
    now: number,
    sessionHandle: Tx | ClientSession,
    countsActive = true,
  ): Promise<void> {
    const session = asMongoSession(sessionHandle);
    hold.assertNoTwin();
    const quotas = cappedQuotas(this.quotas, command.quotaCaps);
    if (!countsActive) {
      assertHeldQuotas(await hold.steeringPlace(now), null, now, quotas);
      hold.count();
      return;
    }
    const held = hold.reserved();
    if (held.org === null) throw actorRefusal(held.user, now, quotas);
    const active = { $in: [...QUOTA_ACTIVE_STATUSES] };
    // The org's and the actor's active runs in one read of the same index (PERF-E: a store command each was
    // a third of a millisecond of the one event loop). Sequential: operations of one transaction must not overlap.
    const [counts] = await AgentRunModel.aggregate<{
      org: number;
      user: number;
    }>([
      { $match: { orgId: command.orgId, status: active } },
      {
        $group: {
          _id: null,
          org: { $sum: 1 },
          user: {
            $sum: { $cond: [{ $eq: ['$actorId', command.actorId] }, 1, 0] },
          },
        },
      },
    ]).session(session);
    const ahead = runsAhead(held);
    const seen =
      ahead.length === 0
        ? []
        : await AgentRunModel.find({
            orgId: command.orgId,
            runId: { $in: ahead },
          })
            .select('runId')
            .session(session)
            .lean();
    assertHeldQuotas(
      held,
      {
        orgActive: counts?.org ?? 0,
        userActive: counts?.user ?? 0,
        seen: new Set(seen.map((run) => run.runId)),
      },
      now,
      quotas,
    );
    hold.count();
  }

  async requestCompact(
    orgId: string,
    sessionId: string,
    request: CompactRequest,
  ): Promise<boolean> {
    // The counter exists once a run was admitted in the session: before that there is nothing to compact.
    const saved = await AgentEventCounterModel.updateOne(
      { orgId, sessionId },
      { $set: { compactRequest: { ...request } } },
    );
    return saved.matchedCount > 0;
  }

  async answeredRun(
    orgId: string,
    sessionId: string,
    runId?: string,
  ): Promise<AnsweredRun | null> {
    const filter = {
      orgId,
      sessionId,
      parent: null,
      ...(runId !== undefined ? { runId } : {}),
    };
    const stored = await AgentRunModel.findOne(filter)
      .sort({ createdAt: -1, _id: -1 })
      .select('runId status outcome gates trigger answered')
      .read('primary')
      .lean();
    return stored === null
      ? null
      : answeredRunFrom(stored, runId !== undefined);
  }

  async labelledTurns(
    orgId: string,
    sessionId: string,
    actorId: string,
  ): Promise<LabelledTurn[]> {
    const runs = await this.othersLabelled(orgId, sessionId, actorId)
      .limit(MAX_VISIBLE_RUNS)
      .select('runId label')
      .lean();
    return runs.map((run) => ({
      id: run.runId,
      label: parseTurnLabel((run as { label?: unknown }).label),
    }));
  }

  async labelledRunIds(
    orgId: string,
    sessionId: string,
    actorId: string,
    limit: number,
  ): Promise<string[]> {
    const runs = await this.othersLabelled(orgId, sessionId, actorId)
      .limit(limit)
      .select('runId')
      .lean();
    return runs.map((run) => run.runId);
  }

  async holdsOtherAnswers(orgId: string, sessionId: string): Promise<boolean> {
    // The ids of a chat's rows; one that is neither is no chat's.
    if (!Types.ObjectId.isValid(orgId) || !Types.ObjectId.isValid(sessionId))
      return false;
    const found = await ChatSessionMessage.aggregate<{ _id: unknown }>([
      {
        $match: {
          orgId: new Types.ObjectId(orgId),
          sessionId: new Types.ObjectId(sessionId),
          $or: [
            { copied: true },
            { foreignTurn: true },
            { messageType: 'bot_response' },
          ],
        },
      },
      { $project: { runId: 1, copied: 1, foreignTurn: 1 } },
      {
        $lookup: {
          from: AgentRunModel.collection.name,
          let: { runId: { $ifNull: ['$runId', ''] } },
          pipeline: [
            {
              $match: {
                orgId,
                sessionId,
                $expr: { $eq: ['$runId', '$$runId'] },
              },
            },
            { $limit: 1 },
            { $project: { _id: 1 } },
          ],
          as: 'own',
        },
      },
      {
        $match: {
          $or: [{ copied: true }, { foreignTurn: true }, { own: { $size: 0 } }],
        },
      },
      { $limit: 1 },
      { $project: { _id: 1 } },
    ]).option({ maxTimeMS: OTHER_ANSWERS_READ_MS });
    return found.length > 0;
  }

  /** What `labelledTurns` lists, newest first. */
  private othersLabelled(orgId: string, sessionId: string, actorId: string) {
    return AgentRunModel.find({
      orgId,
      sessionId,
      parent: null,
      actorId: idOperator({ $ne: actorId }),
      'label.complete': true,
      // A pinned run's label counts its own work only, never the turns its host pinned: never passed whole.
      'requires.features': { $ne: PINNED_HISTORY_FEATURE },
    }).sort({ createdAt: -1, _id: -1 });
  }

  async findAdmission(
    command: AdmissionIdentity & Pick<AdmitRunCommand, 'payloadHash'>,
  ): Promise<RunAdmissionResult | null> {
    const previous = await AgentAdmissionReceiptModel.findOne({
      scopeKey: admissionScopeKey(command),
    }).lean();
    return previous
      ? await this.readReceipt(
          previous.payloadHash,
          previous.result,
          command.payloadHash,
        )
      : null;
  }

  async releaseClaimHold(run: HarnessRun): Promise<boolean> {
    const now = await this.time.read();
    const mongoSession = await mongoose.startSession();
    try {
      let released = false;
      await mongoSession.withTransaction(async () => {
        // Per attempt: a retried transaction publishes only what its committed attempt enqueued.
        durableCommits.begin(mongoSession);
        // The revision moves past the admission's: a cancel of an unchecked run at that revision no longer matches.
        const updated = await AgentRunModel.collection.updateOne(
          {
            orgId: run.orgId,
            runId: run.runId,
            status: 'queued',
            revision: run.revision,
            notBefore: { $gt: now },
          },
          { $set: { notBefore: now }, $inc: { revision: 1 } },
          { session: mongoSession },
        );
        released = updated.matchedCount === 1;
        if (released && run.profile === 'dispatched') {
          await this.dispatches.enqueue(
            [
              {
                orgId: run.orgId,
                commandId: `${run.runId}:claim-hold-released`,
                runId: run.runId,
                kind: 'run_ready',
                createdAt: now,
              },
            ],
            mongoTx(mongoSession),
          );
        }
      }, DURABLE_TRANSACTION_OPTIONS);
      await durableCommits.committed(mongoSession);
      return released;
    } finally {
      durableCommits.discard(mongoSession);
      await mongoSession.endSession();
    }
  }

  private async readReceipt(
    storedHash: string,
    storedResult: unknown,
    requestedHash: string,
  ): Promise<RunAdmissionResult> {
    if (storedHash !== requestedHash) {
      throw new HarnessConflictError(
        'IDEMPOTENCY_CONFLICT',
        'The idempotency key was already used with a different payload',
      );
    }
    const result = structuredClone(storedResult) as RunAdmissionResult;
    return {
      ...result,
      run: {
        ...(await this.inputs.open(result.run)),
        harnessMajor: pinnedHarnessMajor(result.run.harnessMajor),
      },
      created: false,
    };
  }
}
