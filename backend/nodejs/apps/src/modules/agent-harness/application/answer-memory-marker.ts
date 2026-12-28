/**
 * Memory v2, answer passages: at the end of a run, marks its answer as one `recall_memories` may later serve its
 * person as what the assistant said (`domain/memory-answers.ts`). Only while the deployment serves answers
 * (`HARNESS_MEMORY_PACKET_ANSWERS`). An answer is marked only when nothing reached it that its label cannot name:
 *
 * - its label drew on nothing (`answerDrewOnNothing`);
 * - the session's journal says no read went unnamed and the question brought nothing (`unnamedReads(..., true)`);
 * - no message of the conversation came with what its Slack thread says (`threadTextReached`), nor did the run's own;
 * - no memory reached any run of the conversation (an earlier packet note stays in its history);
 * - the conversation is its person's alone, so the answer cannot restate another member's words.
 *
 * The mark pins the answer's content revision and the question's, read now and only while the question still holds the
 * words the run was admitted with: a rewrite of either withdraws it. Anything that
 * cannot be read leaves the answer unmarked, which the gate reads as never servable.
 */
import type {
  AnswerQuestionRef,
  ConversationRepository,
} from '../../../libs/repositories/conversation';
import { carriesThreadText } from '../../../libs/utils/thread-text';
import { answerDrewOnNothing, audienceShared } from '../domain/memory-answers';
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
  executions: Pick<
    ExecutionService,
    'unnamedReads' | 'sessionMemoryReached' | 'get'
  >;
  conversations: {
    currentPartVersions: ConversationRepository['currentPartVersions'];
    threadTextReached: ConversationRepository['threadTextReached'];
    markAnswerServable(
      orgId: string,
      sessionId: string,
      runId: string,
      question: AnswerQuestionRef,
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
    if (run.status !== 'completed' || !answerDrewOnNothing(label)) return false;
    if (
      (await this.deps.executions.unnamedReads(
        orgId,
        sessionId,
        runId,
        true,
      )) !== false
    )
      return false;
    if (await this.deps.executions.sessionMemoryReached(orgId, sessionId))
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
    const marked = await this.deps.conversations.markAnswerServable(
      orgId,
      sessionId,
      runId,
      { messageId: question.messageId, contentRev: question.contentRev },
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
