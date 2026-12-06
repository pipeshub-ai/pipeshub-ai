/**
 * The durable carrier of answer choices: a block of choices (ids and a label) kept with a completed run beside its
 * suggested questions, resolved for each reader when it is read, picked from once, and run as a read-only re-answer of
 * the question the run answered; and a card reply's option ids carried in the run input.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { policyContext } from '../../../src/modules/agent-harness/application/admission/context';
import { CardAnswersStep } from '../../../src/modules/agent-harness/application/admission/policy-steps';
import { DurableAnswerChoices } from '../../../src/modules/agent-harness/application/answer-choice-picks';
import { RunFollowupsService } from '../../../src/modules/agent-harness/application/run-followups-service';
import { KNOWN_WORKER_FEATURES } from '../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/enums';
import {
  FOLLOWUPS_ANSWER_CHOICES_FEATURE,
  NODE_CAPABILITIES,
} from '../../../src/modules/agent-harness/domain/node-capabilities';
import {
  answerChoiceRecordIds,
  Followup,
  followupItemsSchema,
  followupsOf,
  readableFollowups,
  storedFollowups,
  textFollowups,
} from '../../../src/modules/agent-harness/domain/followups';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import {
  ANSWER_CHOICES_FEATURE,
  CARD_ANSWERS_FEATURE,
  GUARDED_INPUT_FIELDS,
  workerInput,
} from '../../../src/modules/agent-harness/domain/worker-input';
import {
  admissionRequirements,
  GUARDED_WORKER_FEATURES,
  LEGACY_RUN_FEATURES,
} from '../../../src/modules/agent-harness/domain/worker-compat';
import { HarnessNotFoundError } from '../../../src/modules/agent-harness/domain/errors';
import type { RecordReadAccess } from '../../../src/modules/agent-harness/ports/record-access';
import { sourceKey } from '../../../src/modules/agent-harness/projection/citation-source';
import {
  chatTurnFieldRole,
  chatTurnInput,
} from '../../../src/modules/agent-harness/transport/chat-turn-route';
import { runInputSchema } from '../../../src/modules/agent-harness/transport/schemas';
import { InMemoryExecutionStore } from '../../../src/modules/agent-harness/adapters/in-memory-execution-store';
import { goldenSpecSubject } from './support/golden-run-spec';
import { ExecutionService } from '../../../src/modules/agent-harness/application/execution-service';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { RunInputSeal } from '../../../src/modules/agent-harness/application/run-input-seal';
import { InMemoryPayloadStore } from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import { testCipher } from './support/data-protection';
import { RECORD_CHOICES_LABEL } from '../../../src/libs/utils/answer-choices';

const BLOCK = {
  kind: 'answer_choices' as const,
  id: 'blk1',
  label: RECORD_CHOICES_LABEL,
  options: [{ id: 'o1', recordId: 'r1' }, { id: 'o2', recordId: 'r2' }, { id: 'o3' }],
};
const TEXTS = [{ text: 'Who approves it?' }, { text: 'What is the limit?' }];

describe('answer choices kept with a durable run', () => {
  describe('the follow-up items a worker may send', () => {
    it('are the suggested questions alone exactly as before when a worker sends no block', () => {
      expect(followupItemsSchema.parse(TEXTS)).to.deep.equal(TEXTS);
      expect(followupsOf({ items: TEXTS })).to.deep.equal(TEXTS);
      expect(followupItemsSchema.safeParse([{ text: 'a', kind: 'answer_choices' }]).success).to.equal(false);
      expect(followupItemsSchema.safeParse([{ text: '' }]).success).to.equal(false);
    });

    it('may carry one block, alone or beside up to three questions', () => {
      expect(followupItemsSchema.safeParse([BLOCK]).success).to.equal(true);
      expect(followupItemsSchema.safeParse([...TEXTS, { text: 'c?' }, BLOCK]).success).to.equal(true);
      expect(followupItemsSchema.safeParse([BLOCK, BLOCK]).success).to.equal(false);
      expect(followupItemsSchema.safeParse([{ text: 'a' }, { text: 'b' }, { text: 'c' }, { text: 'd' }]).success).to.equal(
        false,
      );
      expect(followupItemsSchema.safeParse([]).success).to.equal(false);
    });

    it('keep a block as ids and its label only: a title or any other field is refused, never stored', () => {
      const titled = { ...BLOCK, options: [{ id: 'o1', recordId: 'r1', title: 'Secret plan' }] };
      expect(followupItemsSchema.safeParse([titled]).success).to.equal(false);
      expect(followupItemsSchema.safeParse([{ ...BLOCK, extra: 'x' }]).success).to.equal(false);
      expect(JSON.stringify(storedFollowups([BLOCK]))).to.not.contain('title');
    });

    it('refuse a block that does not hold up: duplicate or empty option ids, too many options, an unbounded label', () => {
      const dup = { ...BLOCK, options: [{ id: 'o1' }, { id: 'o1' }] };
      const many = { ...BLOCK, options: Array.from({ length: 9 }, (_, i) => ({ id: `o${String(i)}` })) };
      const none = { ...BLOCK, options: [] };
      const label = { ...BLOCK, label: 'x'.repeat(201) };
      for (const bad of [dup, many, none, label]) {
        expect(followupItemsSchema.safeParse([bad]).success, JSON.stringify(bad).slice(0, 60)).to.equal(false);
      }
    });

    it('are named by a feature this Node advertises, so a worker sends a block only to a Node that reads it', () => {
      expect(FOLLOWUPS_ANSWER_CHOICES_FEATURE).to.equal('followups_answer_choices');
      expect(NODE_CAPABILITIES.features).to.include(FOLLOWUPS_ANSWER_CHOICES_FEATURE);
    });

    it('leave the activity panel and the run timeline with the suggested questions alone', () => {
      expect(textFollowups([...TEXTS, BLOCK])).to.deep.equal(TEXTS);
      expect(textFollowups(undefined)).to.deep.equal([]);
    });
  });

  describe('as a reader sees them', () => {
    const items: Followup[] = [...TEXTS, BLOCK];
    const readable = (ids: string[]) => (id: string) => ids.includes(id);

    it('lists the records a block names and keeps every option the owner can read', () => {
      expect(answerChoiceRecordIds(items)).to.deep.equal(['r1', 'r2']);
      const seen = readableFollowups(items, { owner: true, readable: readable(['r1', 'r2']) });
      expect(seen).to.deep.equal(items);
    });

    it('drops the options whose record the reader cannot read, and keeps the ones that name none', () => {
      const seen = readableFollowups(items, { owner: true, readable: readable(['r2']) });
      const block = seen.find((i) => 'kind' in i);
      expect(block).to.deep.include({ id: 'blk1' });
      expect((block as typeof BLOCK).options.map((o) => o.id)).to.deep.equal(['o2', 'o3']);
    });

    it('drops the whole block when no option is left, keeping the questions', () => {
      const only = [TEXTS[0], { ...BLOCK, options: [{ id: 'o1', recordId: 'r1' }] }] as Followup[];
      expect(readableFollowups(only, { owner: true, readable: readable([]) })).to.deep.equal([TEXTS[0]]);
    });

    it('shows a reader who does not own the run no block', () => {
      expect(readableFollowups(items, { owner: false, readable: () => true })).to.deep.equal(TEXTS);
    });

    it('drops a stored block that does not parse', () => {
      const broken = { kind: 'answer_choices', id: 'b', label: 'x', options: [{ id: 'o', title: 'no' }] } as never;
      expect(readableFollowups([broken], { owner: true, readable: () => true })).to.deep.equal([]);
    });
  });

  describe('read through the owner route', () => {
    const run = (followups: Followup[], audience: 'owner' | 'shared' = 'owner'): ConstructorParameters<
      typeof RunFollowupsService
    >[0] =>
      ({
        runs: {
          streamAccess: async () => ({
            run: { orgId: 'org', runId: 'run1', status: 'completed', followups } as unknown as HarnessRun,
            access: { audience },
          }),
        },
        executions: { get: async () => null },
        bus: null,
      }) as never;
    const access = (readable: string[]): RecordReadAccess => ({
      decide: async ({ sources }) =>
        new Map(
          sources.flatMap((s) =>
            s.kind === 'indexed'
              ? [[sourceKey(s), readable.includes(s.recordId) ? 'readable' : 'denied'] as const]
              : [],
          ),
        ) as never,
    });
    const read = (svc: RunFollowupsService) =>
      svc.read({ orgId: 'org', actorId: 'u', sessionId: 's' } as never, 'run1', 0, undefined, 'Bearer t');

    it('resolves the options for the reader at read time, checked with their own credential', async () => {
      const svc = new RunFollowupsService({ ...run([...TEXTS, BLOCK]), recordAccess: access(['r2']) });
      const seen = await read(svc);
      const block = seen.find((i) => 'kind' in i) as typeof BLOCK;
      expect(block.options.map((o) => o.id)).to.deep.equal(['o2', 'o3']);
      // Titles are never stored, so none can be served.
      expect(JSON.stringify(seen)).to.not.contain('title');
    });

    it('shows a block to nobody when the record check cannot answer, except options that name no record', async () => {
      const throwing: RecordReadAccess = {
        decide: async () => {
          throw new Error('down');
        },
      };
      for (const recordAccess of [throwing, undefined]) {
        const svc = new RunFollowupsService({
          ...run([BLOCK]),
          ...(recordAccess !== undefined ? { recordAccess } : {}),
        });
        const [block] = (await read(svc)) as Array<typeof BLOCK>;
        expect(block?.options.map((o) => o.id)).to.deep.equal(['o3']);
      }
    });

    it('answers a reader who is not the run owner as a run that does not exist', async () => {
      const svc = new RunFollowupsService({ ...run([BLOCK], 'shared'), recordAccess: access(['r1']) });
      let error: unknown;
      try {
        await read(svc);
      } catch (e) {
        error = e;
      }
      expect(error).to.be.instanceOf(HarnessNotFoundError);
    });

    it('serves a run with no block exactly what it stored and asks no record check', async () => {
      let asked = 0;
      const svc = new RunFollowupsService({
        ...run(TEXTS),
        recordAccess: {
          decide: async () => {
            asked += 1;
            return new Map();
          },
        },
      });
      expect(await read(svc)).to.deep.equal(TEXTS);
      expect(asked).to.equal(0);
    });
  });

  describe('picking from a block', () => {
    const completed = (overrides: Partial<HarnessRun> = {}): HarnessRun =>
      ({
        orgId: 'org',
        runId: 'run1',
        sessionId: 's1',
        actorId: 'u1',
        status: 'completed',
        followups: [...TEXTS, BLOCK],
        input: { query: 'What is the travel policy?' },
        ...overrides,
      }) as unknown as HarnessRun;

    const picks = (run: HarnessRun | null, opts: { active?: boolean } = {}) => {
      let picked = false;
      const calls: string[] = [];
      const picker = new DurableAnswerChoices({
        findAnswerChoices: async () => (run === null ? null : { run, picked }),
        claimAnswerChoice: async () => {
          calls.push('claim');
          if (picked) return false;
          picked = true;
          return true;
        },
        releaseAnswerChoice: async () => {
          calls.push('release');
          picked = false;
        },
        getActive: async () => (opts.active === true ? completed() : null),
      } as never);
      return { picker, calls };
    };
    const who = { orgId: 'org', actorId: 'u1', sessionId: 's1' };
    const answers = (optionIds: string[], uuid = 'blk1') => [{ questionUuid: uuid, optionIds }];

    it('resolves the original question from the run, never from the client, and the option from the saved block', async () => {
      const { picker } = picks(completed());
      const resolved = await picker.resolve(who, answers(['o1']));
      expect(resolved.kind).to.equal('chosen');
      if (resolved.kind !== 'chosen') return;
      expect(resolved.choice).to.deep.equal({
        blockId: 'blk1',
        options: [{ id: 'o1', recordId: 'r1' }],
        question: 'What is the travel policy?',
      });
    });

    it('refuses ids that are not an option of the block, more than one option, or none', async () => {
      const { picker, calls } = picks(completed());
      for (const ids of [['zzz'], ['o1', 'o2'], []]) {
        expect((await picker.resolve(who, answers(ids))).kind, JSON.stringify(ids)).to.equal('refused');
      }
      expect(
        (await picker.resolve(who, [...answers(['o1']), { questionUuid: 'other', optionIds: ['x'] }])).kind,
      ).to.equal('refused');
      expect(calls).to.deep.equal([]);
    });

    it('treats answers that name no block of this conversation as a card reply, not a pick', async () => {
      expect((await picks(null).picker.resolve(who, answers(['o1']))).kind).to.equal('none');
      expect((await picks(completed()).picker.resolve(who, undefined)).kind).to.equal('none');
      expect((await picks(completed()).picker.resolve(who, [])).kind).to.equal('none');
    });

    it('lets only the run actor, in the same agent, pick', async () => {
      const { picker } = picks(completed());
      expect((await picker.resolve({ ...who, actorId: 'someone-else' }, answers(['o1']))).kind).to.equal('none');
      expect((await picker.resolve({ ...who, agentKey: 'agent-x' }, answers(['o1']))).kind).to.equal('none');
      const agentRun = picks(completed({ agentKey: 'agent-x' } as never));
      expect((await agentRun.picker.resolve({ ...who, agentKey: 'agent-x' }, answers(['o1']))).kind).to.equal('chosen');
    });

    it('runs a block once: the second pick is refused as already used, the first claim holds', async () => {
      const { picker, calls } = picks(completed());
      expect((await picker.resolve(who, answers(['o1']))).kind).to.equal('chosen');
      expect((await picker.resolve(who, answers(['o2']))).kind).to.equal('already_chosen');
      expect(calls.filter((c) => c === 'claim')).to.have.length(1);
    });

    it('lets two picks made at once run once', async () => {
      const { picker } = picks(completed());
      const results = await Promise.all([picker.resolve(who, answers(['o1'])), picker.resolve(who, answers(['o2']))]);
      expect(results.map((r) => r.kind).sort()).to.deep.equal(['already_chosen', 'chosen']);
    });

    it('does not pick while another task runs in the conversation', async () => {
      const { picker, calls } = picks(completed(), { active: true });
      expect((await picker.resolve(who, answers(['o1']))).kind).to.equal('busy');
      expect(calls).to.deep.equal([]);
    });

    it('refuses a pick whose question is not on record: erased, a regenerate, or a reply to a question card', async () => {
      for (const input of [null, { query: '' }, { query: '   ' }, { query: 'User selections:\n1. "q" → a' }]) {
        const { picker } = picks(completed({ input } as never));
        expect((await picker.resolve(who, answers(['o1']))).kind, JSON.stringify(input)).to.equal('refused');
      }
    });

    it('takes the pick back when the turn it was made for did not start', async () => {
      const { picker } = picks(completed());
      const first = await picker.resolve(who, answers(['o1']));
      if (first.kind !== 'chosen') throw new Error('expected a pick');
      await first.release();
      expect((await picker.resolve(who, answers(['o1']))).kind).to.equal('chosen');
    });

    it('keeps the pick when the re-answer it was made for was admitted, even if the turn then failed', async () => {
      let active: HarnessRun | null = null;
      const calls: string[] = [];
      const picker = new DurableAnswerChoices({
        findAnswerChoices: async () => ({ run: completed(), picked: false }),
        claimAnswerChoice: async () => true,
        releaseAnswerChoice: async () => {
          calls.push('release');
        },
        getActive: async () => active,
      } as never);
      const first = await picker.resolve(who, answers(['o1']));
      if (first.kind !== 'chosen') throw new Error('expected a pick');
      // Admission committed the re-answer; opening its stream failed afterwards.
      active = completed({ runId: 'run2', status: 'queued', input: { query: 'q', answerChoice: first.choice } } as never);
      await first.release();
      expect(calls).to.deep.equal([]);
      // Another task running in the conversation is not this pick's re-answer: the pick is taken back.
      active = completed({ runId: 'run3', status: 'running', input: { query: 'other' } } as never);
      await first.release();
      expect(calls).to.deep.equal(['release']);
    });
  });

  describe('read through the execution service', () => {
    it('opens the sealed input of the run that holds the block, so its question is read', async () => {
      const seal = new RunInputSeal(testCipher());
      const run = {
        orgId: 'org', runId: 'run1', sessionId: 's1', actorId: 'u1', status: 'completed',
        followups: [BLOCK], input: { query: 'What is the travel policy?' },
      } as unknown as HarnessRun;
      const sealed = await seal.seal(run);
      expect(sealed.input).to.not.have.property('query');
      const store = new InMemoryExecutionStore();
      store.findAnswerChoices = async () => ({ run: sealed, picked: true });
      const service = new ExecutionService({
        store,
        journal: store.journal,
        journals: new JournalService(new InMemoryPayloadStore(), testCipher()),
        inputs: seal,
      });
      const found = await service.findAnswerChoices('org', 's1', 'blk1');
      expect(found?.picked).to.equal(true);
      expect(found?.run.input?.query).to.equal('What is the travel policy?');
      store.findAnswerChoices = async () => null;
      expect(await service.findAnswerChoices('org', 's1', 'blk1')).to.equal(null);
    });
  });

  describe('carried in the run input', () => {
    const IDS = [{ questionUuid: 'u1', optionIds: ['o1'], text: 'typed' }];

    it('takes a chat reply\'s ids as `cardAnswers`, beside its text, and leaves the admission field alone', () => {
      const input = chatTurnInput({ query: 'User selections:\n1. "Q?" → A', answers: IDS }, 'chat');
      expect(input?.cardAnswers).to.deep.equal(IDS);
      expect(chatTurnInput({ query: 'q' }, 'chat')?.cardAnswers).to.equal(undefined);
      expect(chatTurnFieldRole('answers')).to.equal('served');
      expect(chatTurnFieldRole('cardAnswers')).to.equal(undefined);
    });

    it('leaves a regenerate that sends new card answers to today\'s loop, which asks with them', () => {
      expect(chatTurnInput({ answers: 'User selections:\n1. "Q?" → B' }, 'chat', 'regenerate')).to.equal(null);
      expect(chatTurnInput({}, 'chat', 'regenerate')).to.not.equal(null);
    });

    it('ignores ids that are not well formed rather than serving the turn another way', () => {
      const input = chatTurnInput({ query: 'q', answers: [{ questionUuid: '', optionIds: [] }] }, 'chat');
      expect(input).to.not.equal(null);
      expect(input?.cardAnswers).to.equal(undefined);
    });

    it('never takes a pick from a request: the input has no such field to send', () => {
      const pick = { blockId: 'b', options: [{ id: 'o' }], question: 'q' };
      expect(runInputSchema.safeParse({ query: 'q', answerChoice: pick }).success).to.equal(false);
      expect(chatTurnInput({ query: 'q', answerChoice: pick }, 'chat')).to.equal(null);
      expect(chatTurnInput({ query: 'q', answers: IDS }, 'chat')).to.not.have.property('answerChoice');
    });

    it('names the worker features: card ids may be dropped (the text is read), a pick never is', () => {
      expect(KNOWN_WORKER_FEATURES).to.include.members([CARD_ANSWERS_FEATURE, ANSWER_CHOICES_FEATURE]);
      expect(GUARDED_INPUT_FIELDS.cardAnswers).to.equal(CARD_ANSWERS_FEATURE);
      expect(GUARDED_WORKER_FEATURES).to.include(CARD_ANSWERS_FEATURE);
      expect(GUARDED_INPUT_FIELDS).to.not.have.property('answerChoice');
      expect(GUARDED_WORKER_FEATURES).to.not.include(ANSWER_CHOICES_FEATURE);
      expect(LEGACY_RUN_FEATURES).to.not.include.members([CARD_ANSWERS_FEATURE, ANSWER_CHOICES_FEATURE]);
    });

    it('requires a worker that reads a pick, so no run is relaxed onto one that would run it with every tool', () => {
      const base = goldenSpecSubject().run;
      const pick = { blockId: 'b', options: [{ id: 'o' }], question: 'q' };
      const picked = { ...base, input: { ...base.input!, answerChoice: pick } };
      expect(admissionRequirements(picked).features).to.include(ANSWER_CHOICES_FEATURE);
      expect(admissionRequirements(base).features).to.not.include(ANSWER_CHOICES_FEATURE);
      // A run relaxed off the guarded card ids still carries the pick to the worker.
      const both = { ...picked, input: { ...picked.input!, cardAnswers: IDS } };
      const relaxed = workerInput({ input: both.input, requires: { foldVersion: 1, features: [] } });
      expect(relaxed).to.have.property('answerChoice');
      expect(relaxed).to.not.have.property('cardAnswers');
      expect(workerInput({ input: both.input, requires: { foldVersion: 1, features: [CARD_ANSWERS_FEATURE] } })).to.have.property(
        'cardAnswers',
      );
    });

    it('keeps card ids only while a live worker reads them', async () => {
      const base = goldenSpecSubject().run.input!;
      const withIds = { ...base, cardAnswers: IDS };
      const run = async (live: boolean, input: typeof base = withIds) => {
        const context = policyContext(
          { orgId: 'o', actorId: 'a', idempotencyKey: 'k', deadlineMs: 1, input },
          {},
        );
        const withheld: string[] = [];
        await new CardAnswersStep({
          // A live worker (`chat`) that does or does not advertise the feature.
          live: async (feature) => (feature === CARD_ANSWERS_FEATURE ? live : feature === 'chat'),
          metrics: { withheld: (f: string) => withheld.push(f) } as never,
        }).run(context);
        return { kept: context.cardAnswers, withheld };
      };
      expect(await run(true)).to.deep.equal({ kept: true, withheld: [] });
      expect(await run(false)).to.deep.equal({ kept: undefined, withheld: [CARD_ANSWERS_FEATURE] });
      expect((await run(true, base)).kept).to.equal(undefined);
    });
  });

  describe('stored with the run', () => {
    it('is kept and read back by the in-memory store like any other follow-up kind', async () => {
      const store = new InMemoryExecutionStore();
      expect(await store.storeFollowups('org', 'missing', [BLOCK])).to.equal(null);
      expect(await store.findAnswerChoices('org', 's', 'blk1')).to.equal(null);
    });
  });
});
