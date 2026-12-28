/**
 * Memory v2, answer passages: at the end of a run, marks its answer as one `recall_memories` may later serve its
 * person as what the assistant said (`domain/memory-answers.ts`). Only while the deployment serves answers
 * (`HARNESS_MEMORY_PACKET_ANSWERS`). An answer is marked only when nothing reached it that its label cannot name:
 *
 * - its label rests on the person's own words alone (`answerRestsOnOwnWords`): what memory reached the run is named
 *   there as `passage:` references, which the gate re-checks at every serve;
 * - the session's journal says no read went unnamed and the question brought nothing (`unnamedReads(..., true)`);
 * - no message of the conversation came with what its Slack thread says (`threadTextReached`), nor did the run's own;
 * - the conversation is its person's alone, so the answer cannot restate another member's words.
 *
 * The mark pins the answer's content revision and the question's, read now and only while the question still holds the
 * words the run was admitted with, and the rows ahead of the answer (`historyRevisions`) as read in the same call that
 * finds the question's rows ahead unchanged since admission (`HarnessRun.answerHistory`): a row ahead retired or
 * rewritten while the run worked leaves it unmarked, and one changed later withdraws it at the gate. Anything that
 * cannot be read leaves the answer unmarked, which the gate reads as never servable.
 */
import type {
  AnswerQuestionRef,
  ConversationRepository,
  HistoryRevisions,
} from '../../../libs/repositories/conversation';
import { carriesThreadText } from '../../../libs/utils/thread-text';
import {
  answerRestsOnOwnWords,
  audienceShared,
  sameHistory,
} from '../domain/memory-answers';
import { storedQuestion } from '../domain/commands';
import type { HarnessRun } from '../domain/execution';
import type { TurnLabel } from '../domain/turn-labels';
import type { ExecutionService } from './execution-service';
import {
  harnessLogMeta,
  HarnessLogger,
  silentHarnessLogger,
} from './harness-log';

export interface AnswerMemoryMarkerDeps {
  executions: Pick<ExecutionService, 'unnamedReads' | 'get'>;
  conversations: {
    currentPartVersions: ConversationRepository['currentPartVersions'];
    threadTextReached: ConversationRepository['threadTextReached'];
    findAnswers: ConversationRepository['findAnswers'];
    historyRevisions: ConversationRepository['historyRevisions'];
    markAnswerServable(
      orgId: string,
      sessionId: string,
      runId: string,
      question: AnswerQuestionRef,
      answer: { messageId: string; history: HistoryRevisions },
    ): Promise<boolean>;
  };
  logger?: HarnessLogger;
}

export class AnswerMemoryMarker {
  private readonly logger: HarnessLogger;

  constructor(private readonly deps: AnswerMemoryMarkerDeps) {
    this.logger = deps.logger ?? silentHarnessLogger;
  }

  /** A run-ending listener: a failure leaves the answer unmarked, is logged, and never reaches the run's ending. */
  markQuietly(run: HarnessRun, label: TurnLabel): void {
    this.mark(run, label).catch((error: unknown) => {
      this.logger.warn(
        'memory.answer_mark_failed',
        harnessLogMeta('memory.answer_mark_failed', {
          orgId: run.orgId,
          sessionId: run.sessionId,
          runId: run.runId,
          errorType: error instanceof Error ? error.name : typeof error,
          choice: 'unmarked',
        }),
      );
    });
  }

  /** Whether the run's answer was marked. */
  async mark(run: HarnessRun, label: TurnLabel): Promise<boolean> {
    const { orgId, sessionId, runId } = run;
    if (run.status !== 'completed' || !answerRestsOnOwnWords(label))
      return false;
    if (
      (await this.deps.executions.unnamedReads(
        orgId,
        sessionId,
        runId,
        true,
      )) !== false
    )
      return false;
    // An earlier turn, or a message the run took in: the answer may repeat words whose sources nobody names.
    if (await this.deps.conversations.threadTextReached(orgId, sessionId))
      return false;
    const [asked, [question]] = await Promise.all([
      this.deps.executions.get(orgId, runId),
      this.deps.conversations.currentPartVersions(orgId, [run.userMessageKey]),
    ]);
    // The question as the run was admitted with it: one edited since keeps no answer it never saw.
    if (
      question === undefined ||
      typeof asked?.input?.query !== 'string' ||
      // Its message keeps the typed words alone; the answer was given those of the thread too.
      carriesThreadText(asked.input.query) ||
      storedQuestion(asked.input.query, asked.input.command) !==
        question.content ||
      question.removed ||
      question.sessionId !== sessionId ||
      !question.session.live ||
      audienceShared(question.session.audience)
    )
      return false;
    const admitted = asked.answerHistory;
    if (admitted === undefined) return false;
    const answerId = (
      await this.deps.conversations.findAnswers(sessionId, orgId, [
        question.messageId,
      ])
    ).get(question.messageId);
    if (answerId === undefined) return false;
    // One read for both: the answer's rows ahead stored are those of the moment its question's are found unchanged.
    const ahead = await this.deps.conversations.historyRevisions(orgId, [
      question.messageId,
      answerId,
    ]);
    const questionAhead = ahead.find((r) => r.messageId === question.messageId);
    const answered = ahead.find((r) => r.messageId === answerId);
    if (
      questionAhead === undefined ||
      answered === undefined ||
      !sameHistory(questionAhead, admitted)
    )
      return false;
    const marked = await this.deps.conversations.markAnswerServable(
      orgId,
      sessionId,
      runId,
      { messageId: question.messageId, contentRev: question.contentRev },
      {
        messageId: answerId,
        history: {
          rows: answered.rows,
          live: answered.live,
          revs: answered.revs,
        },
      },
    );
    this.logger.info(
      'memory.answer_marked',
      harnessLogMeta('memory.answer_marked', {
        orgId,
        sessionId,
        runId,
        marked,
      }),
    );
    return marked;
  }
}
