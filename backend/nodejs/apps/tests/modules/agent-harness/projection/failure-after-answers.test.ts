/**
 * A person adds a message while a run answers: the run answers it in the same turn. When the run then ends before that
 * second answer is done, the first answer and the message stay, in order, and what went wrong is said after them.
 */
import { expect } from 'chai';
import { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import { foldTimeline } from '../../../../src/modules/agent-harness/projection/timeline';
import { buildParts, runTranscript } from '../../../../src/modules/agent-harness/projection/transcript';
import { answerTextParts } from '../../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { withoutOthersSteps } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';

const RUN = 'run-1';
type Spec = [type: string, data: Record<string, unknown>, writer: 'node' | 'worker'];
type Part = Record<string, unknown>;

const inline = (text: string) => ({
  ref: `inline:${Buffer.from(text).toString('base64url')}`,
  hash: `sha256:${'0'.repeat(64)}`,
  size: Buffer.byteLength(text),
});

const journal = (specs: Spec[]): JournalEvent[] =>
  specs.map(
    ([type, data, writer], index) =>
      ({
        orgId: 'org-1',
        sessionId: 'ses-1',
        streamId: 'ses-1',
        seq: index + 1,
        runId: RUN,
        attemptId: 'a-1',
        fence: 1,
        type,
        schemaVersion: 1,
        critical: !type.startsWith('x.'),
        ts: '2026-12-22T12:00:00.000Z',
        writer,
        visibility: 'owner',
        data,
      }) as JournalEvent,
  );

const START: Spec[] = [
  ['run.admitted', { runKind: 'interactive', principalRef: 'p_user' }, 'node'],
  ['run.claimed', { attempt: 1, fence: 1, leaseMs: 60000 }, 'node'],
];
const opened = (turn: number): Spec[] => [
  ['turn.started', { turn }, 'worker'],
  ['model.request', { modelAttempt: 1 }, 'worker'],
];
const wrote = (turn: number, text: string, extra: { truncated?: true; tool?: string } = {}): Spec[] => [
  ...opened(turn),
  [
    'model.response',
    {
      messageRef: inline(JSON.stringify({ text, toolCalls: [] })),
      toolCalls: extra.tool === undefined ? [] : [{ callId: extra.tool, name: 'web__search', argsRef: inline('{}') }],
    },
    'worker',
  ],
  ['x.pipeshub.message.presented', { text, ...(extra.truncated ? { truncated: true } : {}) }, 'worker'],
];
const queued = (messageSeq: number, text: string): Spec => ['input.queued', { messageSeq, textRef: inline(text) }, 'node'];
const taken = (messageSeq: number): Spec => ['input.consumed', { messageSeq }, 'worker'];

const DEADLINE: Spec = ['run.failed', { errorType: 'deadline_exceeded' }, 'node'];
const ENDINGS: Array<[name: string, end: Spec]> = [
  ['deadline_exceeded', DEADLINE],
  ['worker_lost', ['run.failed', { errorType: 'worker_lost' }, 'node']],
  ['kernel_error', ['run.failed', { errorType: 'kernel_error' }, 'node']],
  ['commit_rejected', ['run.failed', { errorType: 'commit_rejected' }, 'node']],
  ['quarantined', ['run.quarantined', { reason: 'attempts' }, 'node']],
];

const parts = (specs: Spec[]): Part[] => {
  const transcript = runTranscript(journal(specs), RUN)!;
  return (transcript.kind === 'answer' ? transcript.completion['parts'] : (transcript.parts ?? [])) as Part[];
};
/** Each part as `type:content`, the final text marked. */
const read = (list: Part[]): string[] =>
  list.map((part) => `${String(part['type'])}${part['isFinal'] === true ? '*' : ''}:${(part['content'] as string | undefined) ?? ''}`);
const words = (specs: Spec[]): string => {
  const transcript = runTranscript(journal(specs), RUN)!;
  return transcript.kind === 'failure' ? transcript.message : (transcript.completion['answer'] as string);
};

describe('a run that fails after it answered an added message', () => {
  const answeredOnce: Spec[] = [
    ...START,
    ...wrote(1, 'An essay.'),
    queued(1, 'And 2 + 100?'),
    taken(1),
    ...opened(2),
  ];

  for (const [name, end] of ENDINGS) {
    it(`${name}: the first answer and the message stay, the failure is said after them`, () => {
      const specs = [...answeredOnce, end];
      expect(read(parts(specs))).to.deep.equal(['text:An essay.', 'user_input:And 2 + 100?', `text*:${words(specs)}`]);
      expect(words(specs)).to.not.include('essay');
      // Its row has no citations: the kept answer alone is marked, for the reader check.
      expect(parts(specs).map((part) => part['keptAnswer'])).to.deep.equal([true, undefined, undefined]);
    });

    it(`${name}: every answer a message followed stays, in order; a message never taken comes last`, () => {
      const specs: Spec[] = [
        ...answeredOnce.slice(0, -2),
        ...wrote(2, '102.'),
        queued(2, 'Times three?'),
        taken(2),
        ...opened(3),
        queued(3, 'Still there?'),
        end,
      ];
      expect(read(parts(specs))).to.deep.equal([
        'text:An essay.',
        'user_input:And 2 + 100?',
        'text:102.',
        'user_input:Times three?',
        `text*:${words(specs)}`,
        'user_input:Still there?',
      ]);
    });

    it(`${name}: a reply cut off and continued is one answer`, () => {
      const specs: Spec[] = [
        ...START,
        ...wrote(1, 'An es', { truncated: true }),
        ...wrote(2, 'say.'),
        queued(1, 'Shorter?'),
        taken(1),
        ...opened(3),
        end,
      ];
      expect(read(parts(specs))).to.deep.equal(['text:An essay.', 'user_input:Shorter?', `text*:${words(specs)}`]);
    });

    it(`${name}: an answer whose text was removed brings nothing back`, () => {
      const specs: Spec[] = [...START, ...wrote(1, ''), queued(1, 'Next?'), taken(1), ...opened(2), end];
      expect(read(parts(specs)).filter((line) => !line.includes(words(specs)))).to.deep.equal(['user_input:Next?']);
    });

    it(`${name}: another reader of the row gets the final part alone`, () => {
      const specs = [...answeredOnce, end];
      const kept = parts(specs);
      const shared = withoutOthersSteps({ messageType: 'error', parts: kept }, 'error');
      expect(read(shared['parts'] as Part[])).to.deep.equal([`text*:${words(specs)}`]);
      expect(read(answerTextParts(kept) as Part[])).to.deep.equal([`text*:${words(specs)}`]);
    });
  }

  it('an ending with no citations marks the answers before it, so that they are judged by what the run read', () => {
    const failed = 'The AI model is not available right now.';
    const finalized: Spec = [
      'x.pipeshub.answer.finalized',
      {
        outcome: 'error',
        answer: failed,
        partTexts: ['An essay.', failed],
        citations: [],
        confidence: 'Low',
        answerMatchType: 'Error',
        errorCode: 'provider_unavailable',
      },
      'worker',
    ];
    const endings: Spec[][] = [
      [finalized, ['run.failed', { errorType: 'provider_unavailable' }, 'node']],
      [['run.cancelled', { reason: 'user' }, 'node']],
      ...ENDINGS.map(([, end]) => [end]),
    ];
    for (const ending of endings) {
      const kept = parts([...answeredOnce, ...ending]).filter((part) => part['keptAnswer'] === true);
      expect(read(kept), ending[0]![0]).to.deep.equal(['text:An essay.']);
    }
  });

  it('a stop the worker finalized cites for every answer, as a finished run does: none is marked', () => {
    const stopped: Spec = [
      'x.pipeshub.answer.finalized',
      { outcome: 'stopped', answer: 'Ha', partTexts: ['An essay.', 'Ha'], citations: [{ metadata: { recordId: 'r1' } }] },
      'worker',
    ];
    const list = parts([...answeredOnce, stopped, ['run.cancelled', { reason: 'user' }, 'node']]);
    expect(read(list)).to.deep.equal(['text:An essay.', 'user_input:And 2 + 100?', 'text*:Ha']);
    expect(list.some((part) => 'keptAnswer' in part)).to.equal(false);
  });

  it('a run out of its budget before the second answer says so after the message, and the first answer stays', () => {
    const ranOut: Spec = [
      'x.pipeshub.answer.finalized',
      {
        outcome: 'answered',
        answer: 'I ran out.',
        partTexts: ['An essay.', 'I ran out.'],
        citations: [{ metadata: { recordId: 'r1' } }],
        truncatedBy: 'budget',
      },
      'worker',
    ];
    const list = parts([...answeredOnce, ranOut, ['run.completed', { outcome: 'answered' }, 'worker']]);
    expect(read(list)).to.deep.equal(['text:An essay.', 'user_input:And 2 + 100?', 'text*:I ran out.']);
  });

  it('a stop nobody finalized keeps the answer and the message', () => {
    const specs: Spec[] = [...answeredOnce, ['run.cancelled', { reason: 'user' }, 'node']];
    expect(read(parts(specs))).to.deep.equal(['text:An essay.', 'user_input:And 2 + 100?']);
  });

  it('the text of a turn that went on to a step is no answer: a failure keeps the message alone', () => {
    const specs: Spec[] = [
      ...START,
      ...wrote(1, 'Let me look.', { tool: 'call-1' }),
      queued(1, 'Only this year.'),
      taken(1),
      ...opened(2),
      ENDINGS[1]![1],
    ];
    expect(read(parts(specs))).to.deep.equal(['user_input:Only this year.']);
  });

  it('what the unfinished last turn wrote is not kept beside the failure', () => {
    const specs: Spec[] = [
      ...answeredOnce.slice(0, -2),
      ...wrote(2, 'Let me add.', { tool: 'call-1' }),
      ENDINGS[1]![1],
    ];
    expect(read(parts(specs))).to.deep.equal(['text:An essay.', 'user_input:And 2 + 100?', `text*:${words(specs)}`]);
  });

  it('the saved parts of a run past its deadline are the ones its timeline shows', () => {
    const events = journal([...answeredOnce, DEADLINE]);
    expect(parts([...answeredOnce, DEADLINE])).to.deep.equal(buildParts(foldTimeline(events, RUN)));
  });

  describe('without a message added after an answer, nothing changes', () => {
    it('a failure keeps no text', () => {
      const specs: Spec[] = [...START, ...wrote(1, 'An essay.'), queued(1, 'Next?'), ENDINGS[1]![1]];
      expect(read(parts(specs))).to.deep.equal(['user_input:Next?']);
      expect(runTranscript(journal([...START, ...wrote(1, 'An essay.'), ENDINGS[1]![1]]), RUN)).to.not.have.property('parts');
    });

    it('a deadline message takes the last text part', () => {
      const specs: Spec[] = [...START, ...wrote(1, 'Let me look.', { tool: 'call-1' }), ...wrote(2, 'Half'), DEADLINE];
      expect(read(parts(specs)).filter((line) => line.startsWith('text'))).to.deep.equal([
        'text:Let me look.',
        `text*:${words(specs)}`,
      ]);
    });
  });
});
