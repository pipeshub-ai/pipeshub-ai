import { expect } from 'chai';
import { CitationAccess } from '../../../../src/modules/agent-harness/projection/citation-access';
import {
  OwnerRecords,
  ownerSources,
  RunReads,
} from '../../../../src/modules/agent-harness/projection/owner-records';

/** What the owner of an ended run reads of the records its calls read: re-checked, fail closed, live items kept. */

const RUN = 'run-1';
const record = (recordId: string) => ({
  metadata: { recordId, origin: 'CONNECTOR', connector: 'DRIVE' },
});
const recorded = (
  callId: unknown,
  data: Record<string, unknown>,
  runId = RUN,
) => ({
  type: 'x.pipeshub.citations.recorded',
  runId,
  data: { callId, ...data },
});
const access = (readable: string[]) =>
  CitationAccess.from(
    new Map(readable.map((id) => [`record:${id}`, 'shown' as const])),
  );

describe('owner records', () => {
  const reads = new RunReads();
  const added = reads.add(
    [
      recorded('c-search', {
        records: { 'vr-1': record('rec-open'), 'vr-2': null },
        finalResults: [{ recordId: 'rec-gone' }],
      }),
      recorded('c-fetch', {
        toolRecords: [
          {
            metadata: {
              sourceKind: 'live',
              connector: 'DRIVE',
              externalRecordId: 'f1',
              recordId: 'live:1',
            },
          },
        ],
      }),
      recorded('c-names', { knownRecordIds: ['rec-open'] }),
      recorded('c-odd', { toolRecords: ['not an item'] }),
      recorded(7, { toolRecords: [record('rec-x')] }),
      recorded('c-other', { toolRecords: [record('rec-x')] }, 'another-run'),
      { type: 'tool.outcome', runId: RUN, data: { callId: 'c-search' } },
    ],
    RUN,
  );
  const owner = new OwnerRecords(access(['rec-open']), reads);

  it('reads what each call of the run added, by call id, a fetch that failed (null) left out', () => {
    expect(reads.of('c-search')).to.have.length(2);
    expect(reads.of('c-other'), 'another run').to.equal(undefined);
    // What a step without a call id recorded (the run's pre-run steps) counts too.
    expect(added).to.have.length(6);
    expect(ownerSources(added).map((s) => s.kind)).to.deep.equal([
      'indexed',
      'indexed',
      'indexed',
      'indexed',
    ]);
  });

  it('withholds a call whose result came after an unreadable record entered the run: a repeated read adds nothing', () => {
    const run = new RunReads();
    run.add(
      [
        {
          type: 'x.pipeshub.tool.result_presented',
          runId: RUN,
          seq: 2,
          data: { callId: 'c-before' },
        },
        {
          type: 'x.pipeshub.tool.result_presented',
          runId: RUN,
          seq: 4,
          data: { callId: 'c-first' },
        },
        {
          ...recorded('c-first', { toolRecords: [record('rec-gone')] }),
          seq: 5,
        },
        // The same record fetched again: its state is unchanged, so the journal adds nothing for it.
        {
          type: 'x.pipeshub.tool.result_presented',
          runId: RUN,
          seq: 8,
          data: { callId: 'c-again' },
        },
        {
          type: 'x.pipeshub.tool.result_presented',
          runId: RUN,
          seq: 9,
          data: { callId: 'c-open' },
        },
        {
          ...recorded('c-open', { toolRecords: [record('rec-open')] }),
          seq: 10,
        },
      ],
      RUN,
    );
    const lost = new OwnerRecords(access(['rec-open']), run);
    expect(lost.withheld('c-first')).to.equal(true);
    expect(lost.withheld('c-again')).to.equal(true);
    expect(lost.withheld('c-open'), 'after it, whatever it added').to.equal(
      true,
    );
    expect(lost.withheld('c-before'), 'before it entered the run').to.equal(
      false,
    );
    expect(lost.withheld('c-never'), 'no result').to.equal(false);
    const kept = new OwnerRecords(access(['rec-open', 'rec-gone']), run);
    expect(
      ['c-before', 'c-first', 'c-again', 'c-open'].map((c) => kept.withheld(c)),
    ).to.deep.equal([false, false, false, false]);
  });

  it('withholds a call whose sources hold the entry a worker leaves for what it could not name', () => {
    const run = new RunReads();
    run.add(
      [
        recorded('c-cut', {
          knownRecordIds: ['rec-open'],
          toolRecords: [{ trimmed: true }],
        }),
        recorded('c-whole', { knownRecordIds: ['rec-open'] }),
      ],
      RUN,
    );
    const lost = new OwnerRecords(access(['rec-open']), run);
    expect(lost.withheld('c-cut')).to.equal(true);
    expect(lost.withheld('c-whole')).to.equal(false);
  });

  it('withholds a call run beside the one that recorded an unreadable record, whose result came first', () => {
    const run = new RunReads();
    run.add(
      [
        {
          type: 'x.pipeshub.tool.result_presented',
          runId: RUN,
          seq: 1,
          data: { callId: 'c-earlier' },
        },
        {
          type: 'x.pipeshub.tool.call_presented',
          runId: RUN,
          seq: 2,
          data: { callId: 'c-a' },
        },
        {
          type: 'x.pipeshub.tool.call_presented',
          runId: RUN,
          seq: 3,
          data: { callId: 'c-b' },
        },
        // Both read rec-gone; c-b finished first and its delta took the record, c-a's result is journaled first.
        {
          type: 'x.pipeshub.tool.result_presented',
          runId: RUN,
          seq: 4,
          data: { callId: 'c-a' },
        },
        {
          type: 'x.pipeshub.tool.result_presented',
          runId: RUN,
          seq: 5,
          data: { callId: 'c-b' },
        },
        { ...recorded('c-b', { toolRecords: [record('rec-gone')] }), seq: 6 },
      ],
      RUN,
    );
    const lost = new OwnerRecords(access([]), run);
    expect(lost.withheld('c-a')).to.equal(true);
    expect(lost.withheld('c-b')).to.equal(true);
    expect(
      lost.withheld('c-earlier'),
      'done before either was presented',
    ).to.equal(false);
  });

  it("a finished conversation keeps the owner's live citations, hides the rest, and drops withheld calls' results", () => {
    const live = {
      metadata: {
        sourceKind: 'live',
        connector: 'DRIVE',
        externalRecordId: 'f1',
        recordId: 'live:1',
      },
    };
    const rows = [
      { messageType: 'user_query', content: 'q' },
      {
        messageType: 'bot_response',
        citations: [
          {
            citationId: 'a',
            citationData: { ...record('rec-open'), chunkIndex: 1 },
          },
          {
            citationId: 'b',
            citationData: { ...record('rec-gone'), chunkIndex: 2 },
          },
          { citationId: 'c', citationData: { ...live, chunkIndex: 3 } },
        ],
        parts: [
          {
            type: 'tool_call',
            toolCallId: 'c-search',
            resultPreview: 'gone text',
          },
        ],
      },
      'raw',
    ];
    const [question, answer, raw] = owner.messages(rows) as Array<
      Record<string, unknown>
    >;
    expect(question).to.deep.equal(rows[0]);
    expect(raw).to.equal('raw');
    const cited = answer!['citations'] as Array<Record<string, unknown>>;
    expect(cited[0]).to.deep.equal({
      citationId: 'a',
      citationData: { ...record('rec-open'), chunkIndex: 1 },
    });
    expect(cited[1]).to.deep.include({ redacted: true });
    expect(JSON.stringify(cited[1])).to.not.include('rec-gone');
    expect(cited[2]).to.deep.equal({
      citationId: 'c',
      citationData: { ...live, chunkIndex: 3 },
    });
    expect(answer!['parts']).to.deep.equal([
      { type: 'tool_call', toolCallId: 'c-search' },
    ]);
    expect(owner.messages('x')).to.equal('x');
  });

  it('withholds a call that read a record the owner cannot read now, or one nothing names; keeps their own live reads', () => {
    expect(owner.withheld('c-search'), 'read rec-gone').to.equal(true);
    expect(owner.withheld('c-names')).to.equal(false);
    expect(
      owner.withheld('c-fetch'),
      "a live read is the owner's own",
    ).to.equal(false);
    expect(
      owner.withheld('c-odd'),
      'an item that names nothing checkable',
    ).to.equal(true);
    expect(owner.withheld('c-none')).to.equal(false);
    expect(owner.withheld(undefined)).to.equal(false);
  });

  it('a check that could not be made withholds every call that read a record', () => {
    const failed = new OwnerRecords(CitationAccess.denyRecords(true), reads);
    expect(failed.withheld('c-names')).to.equal(true);
    expect(
      failed.citations([
        { ...record('rec-open'), chunkIndex: 1, content: 'text' },
      ]),
    ).to.deep.equal([{ chunkIndex: 1, unavailable: true }]);
  });

  it('shapes the frames that carry what the calls read', () => {
    const citations = [
      { ...record('rec-open'), chunkIndex: 1, content: 'open text' },
      { ...record('rec-gone'), chunkIndex: 2, content: 'gone text' },
    ];
    expect(
      owner.frame({
        type: 'TOOL_CALL_RESULT',
        toolCallId: 'c-search',
        content: 'gone text',
        resultSummary: 's',
        resultView: { rows: [] },
      }),
    ).to.deep.equal({
      type: 'TOOL_CALL_RESULT',
      toolCallId: 'c-search',
      content: '',
      resultSummary: null,
    });
    const shown = {
      type: 'TOOL_CALL_RESULT',
      toolCallId: 'c-names',
      content: 'ok',
    };
    expect(owner.frame(shown)).to.equal(shown);
    expect(
      owner.frame({
        type: 'STATE_DELTA',
        delta: [
          { path: '/citations', value: citations },
          { path: '/normalizedAnswer', value: 'a' },
        ],
      }),
    ).to.deep.equal({
      type: 'STATE_DELTA',
      delta: [
        {
          path: '/citations',
          value: [citations[0], { chunkIndex: 2, unavailable: true }],
        },
        { path: '/normalizedAnswer', value: 'a' },
      ],
    });
    const odd = { type: 'STATE_DELTA', delta: 'x' };
    expect(owner.frame(odd)).to.equal(odd);
    const step = {
      type: 'STATE_SNAPSHOT',
      snapshot: { final: false, parts: [] },
    };
    expect(owner.frame(step)).to.equal(step);
    expect(
      owner.frame({
        type: 'STATE_SNAPSHOT',
        snapshot: {
          final: true,
          citations,
          parts: [
            { type: 'text', content: 'answer', citations },
            {
              type: 'tool_call',
              toolCallId: 'c-search',
              resultPreview: 'gone text',
              resultSummary: 's',
            },
            {
              type: 'sub_agent',
              parts: [
                { type: 'tool_call', toolCallId: 'c-search', resultView: {} },
                'raw',
              ],
            },
          ],
        },
      }),
    ).to.deep.equal({
      type: 'STATE_SNAPSHOT',
      snapshot: {
        final: true,
        citations: [citations[0], { chunkIndex: 2, unavailable: true }],
        parts: [
          {
            type: 'text',
            content: 'answer',
            citations: [citations[0], { chunkIndex: 2, unavailable: true }],
          },
          { type: 'tool_call', toolCallId: 'c-search' },
          {
            type: 'sub_agent',
            parts: [{ type: 'tool_call', toolCallId: 'c-search' }, 'raw'],
          },
        ],
      },
    });
    const other = { type: 'TEXT_MESSAGE_CONTENT', delta: 'x' };
    expect(owner.frame(other)).to.equal(other);
  });

  it("a withheld call's panel line and step say what it did, never what it named or found", () => {
    const tool = {
      toolCallId: 'c-search',
      name: 'search',
      status: 'completed',
      outcome: { kind: 'summary', text: 'gone text' },
      failure: { code: 'E', detail: 'gone text' },
      step: { action: 'search', target: 'pay', title: 'Salaries', count: 3 },
    };
    expect(owner.tool(tool)).to.deep.equal({
      toolCallId: 'c-search',
      name: 'search',
      status: 'completed',
      failure: { code: 'E' },
      step: { action: 'search', count: 3 },
    });
    const kept = { ...tool, toolCallId: 'c-names' };
    expect(owner.tool(kept)).to.equal(kept);
    expect(owner.tool({ toolCallId: 'c-search', name: 'n' })).to.deep.equal({
      toolCallId: 'c-search',
      name: 'n',
    });
    expect(
      owner.frame({
        type: 'TOOL_CALL_ARGS',
        toolCallId: 'c-search',
        delta: '{}',
        step: { action: 'fetch', title: 'Salaries' },
      }),
    ).to.deep.equal({
      type: 'TOOL_CALL_ARGS',
      toolCallId: 'c-search',
      delta: '{}',
      step: { action: 'fetch' },
    });
    const args = { type: 'TOOL_CALL_ARGS', toolCallId: 'c-names', delta: '{}' };
    expect(owner.frame(args)).to.equal(args);
  });

  it("drops an opened step's result only when its call is withheld", () => {
    const detail = {
      toolCallId: 'c-search',
      fingerprint: 'f',
      args: '{}',
      resultPreview: 'p',
      resultSummary: 's',
      resultView: {},
    };
    expect(owner.step('c-search', detail)).to.deep.equal({
      toolCallId: 'c-search',
      fingerprint: 'f',
      args: '{}',
    });
    expect(owner.step('c-names', detail)).to.equal(detail);
  });
});
