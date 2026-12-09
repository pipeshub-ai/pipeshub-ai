import { expect } from 'chai';
import { CitationAccess } from '../../../../src/modules/agent-harness/projection/citation-access';
import {
  addCallRecords,
  OwnerRecords,
  ownerSources,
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
  const calls = new Map<string, unknown[]>();
  const added = addCallRecords(
    calls,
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
  const owner = new OwnerRecords(access(['rec-open']), calls);

  it('reads what each call of the run added, by call id, a fetch that failed (null) left out', () => {
    expect([...calls.keys()]).to.deep.equal([
      'c-search',
      'c-fetch',
      'c-names',
      'c-odd',
    ]);
    expect(added).to.have.length(5);
    expect(ownerSources(added).map((s) => s.kind)).to.deep.equal([
      'indexed',
      'indexed',
      'indexed',
    ]);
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
    const failed = new OwnerRecords(CitationAccess.denyRecords(true), calls);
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
