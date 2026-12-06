import { AnswerChoiceOption, answerChoicesOf } from '../domain/followups';
import type { ExecutionService } from './execution-service';

/**
 * A pick from a block of answer choices kept with a durable run: what the turn that runs it carries. The options are
 * the ones picked, as the saved block names them (ids and the record each names); the question is the one the block's
 * answer was for, read from the run's own input, never from the client's text.
 */
export interface DurableAnswerChoice {
  blockId: string;
  options: AnswerChoiceOption[];
  question: string;
}

export type DurableAnswerChoiceResolution =
  /** `answers` names no block kept with a run of this conversation: not a pick (a card reply, or nothing saved). */
  | { kind: 'none' }
  /** `answers` names a block but does not check against it, or its question is not on record: the ids are ignored. */
  | { kind: 'refused' }
  /** The block was already picked from: it runs once. */
  | { kind: 'already_chosen' }
  /** Another task is running in this conversation: a re-answer is not queued behind it. */
  | { kind: 'busy' }
  | {
      kind: 'chosen';
      choice: DurableAnswerChoice;
      /** Takes the pick back when the turn it was made for did not start as a durable run. */
      release: () => Promise<void>;
    };

const CARD_REPLY_PREFIX = 'User selections:';

type Obj = Record<string, unknown>;

const isObj = (value: unknown): value is Obj =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const blockIdsOf = (answers: unknown): string[] =>
  Array.isArray(answers)
    ? answers.flatMap((item) =>
        isObj(item) && typeof item['questionUuid'] === 'string'
          ? [item['questionUuid']]
          : [],
      )
    : [];

export interface PickCaller {
  orgId: string;
  actorId: string;
  sessionId: string;
  agentKey?: string;
}

/**
 * The picks from answer-choices blocks that a durable conversation keeps with its runs. The block is checked here, on
 * the run's own record: the ids named must be one of its options, one option exactly, and a block is picked from once
 * (the claim is one conditional write on the run, so two tabs run it once). Only the run's actor, in the same agent,
 * may pick, and not while another task runs in the conversation.
 */
export class DurableAnswerChoices {
  constructor(
    private readonly executions: Pick<
      ExecutionService,
      | 'findAnswerChoices'
      | 'claimAnswerChoice'
      | 'releaseAnswerChoice'
      | 'getActive'
    >,
  ) {}

  async resolve(
    who: PickCaller,
    answers: unknown,
  ): Promise<DurableAnswerChoiceResolution> {
    const named = blockIdsOf(answers);
    const blockId = named[0];
    if (blockId === undefined) return { kind: 'none' };
    const found = await this.executions.findAnswerChoices(
      who.orgId,
      who.sessionId,
      blockId,
    );
    if (
      found === null ||
      found.run.actorId !== who.actorId ||
      (found.run.agentKey ?? undefined) !== (who.agentKey ?? undefined)
    ) {
      return { kind: 'none' };
    }
    const block = answerChoicesOf(found.run.followups);
    if (block === undefined || named.length !== 1 || !Array.isArray(answers)) {
      return { kind: 'refused' };
    }
    const picked = isObj(answers[0]) ? answers[0]['optionIds'] : undefined;
    if (!Array.isArray(picked) || picked.length !== 1) {
      return { kind: 'refused' };
    }
    const options = block.options.filter((option) =>
      picked.includes(option.id),
    );
    const question = found.run.input?.query;
    if (
      options.length !== 1 ||
      typeof question !== 'string' ||
      question.trim() === '' ||
      question.trimStart().startsWith(CARD_REPLY_PREFIX)
    ) {
      return { kind: 'refused' };
    }
    if (found.picked) return { kind: 'already_chosen' };
    if ((await this.executions.getActive(who.orgId, who.sessionId)) !== null) {
      return { kind: 'busy' };
    }
    if (
      !(await this.executions.claimAnswerChoice(
        who.orgId,
        found.run.runId,
        block.id,
      ))
    ) {
      return { kind: 'already_chosen' };
    }
    return {
      kind: 'chosen',
      choice: { blockId: block.id, options, question },
      release: async () => {
        // Admission may have committed the re-answer before the turn failed (its stream could not open): keep the pick.
        const active = await this.executions.getActive(
          who.orgId,
          who.sessionId,
        );
        if (active?.input?.answerChoice?.blockId === block.id) return;
        await this.executions.releaseAnswerChoice(
          who.orgId,
          found.run.runId,
          block.id,
        );
      },
    };
  }
}
