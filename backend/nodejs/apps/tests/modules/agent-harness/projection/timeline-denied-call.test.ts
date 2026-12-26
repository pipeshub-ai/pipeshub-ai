import { expect } from 'chai';
import { canonicalJsonBytes } from '../../../../src/modules/agent-harness/contracts/canonical-json';
import { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import { inlineContentRef } from '../../../../src/modules/agent-harness/domain/run-content';
import { callResultFrames } from '../../../../src/modules/agent-harness/projection/run-projector';
import { foldTimeline } from '../../../../src/modules/agent-harness/projection/timeline';
import { toolPart } from '../../../../src/modules/agent-harness/projection/transcript';

const RUN = 'run-denied';

let seq = 0;
const event = (type: string, data: Record<string, unknown>): JournalEvent =>
  ({
    orgId: 'org-1',
    sessionId: 'ses-1',
    streamId: 'ses-1',
    seq: (seq += 1),
    runId: RUN,
    attemptId: `${RUN}.a1`,
    fence: 1,
    type,
    schemaVersion: 1,
    critical: !type.startsWith('x.'),
    ts: `2026-10-04T12:00:${String(seq).padStart(2, '0')}.000Z`,
    writer: 'worker',
    visibility: 'owner',
    data,
  }) as JournalEvent;

const turnWithCalls = (...ids: string[]): JournalEvent[] => [
  event('turn.started', { turn: 1 }),
  event('model.response', {
    messageRef: inlineContentRef(
      canonicalJsonBytes({ text: '', toolCalls: ids.map((id) => ({ id, name: 'jira_create', args: {} })) }),
    ),
    toolCalls: ids.map((id) => ({ callId: id, modelName: 'jira_create', argsDigest: `sha256:${'c'.repeat(64)}` })),
    usage: { inputTokens: 0, outputTokens: 0 },
    provider: 'p',
    transport: 't',
  }),
];

describe('agent-harness timeline: a denied tool call (P2.6c rule `deny`)', () => {
  it('stays blocked whatever outcome or presented result follows; only its text is kept; no outcome counted', () => {
    seq = 0;
    const events = [
      ...turnWithCalls('c1', 'c2'),
      event('tool.denied', { invocationId: 't1.0', rule: 'org.writes' }),
      event('tool.outcome', { invocationId: 't1.0', status: 'error' }),
      event('x.pipeshub.tool.result_presented', { callId: 'c1', status: 'completed', content: 'ignored' }),
      event('tool.outcome', { invocationId: 't1.1', status: 'ok' }),
    ];
    const timeline = foldTimeline(events, RUN);
    const [denied, allowed] = timeline.turns[0]!.calls;
    expect(denied).to.include({ callId: 'c1', status: 'blocked', outcome: 'error' });
    expect(denied!.content).to.not.equal('ignored');
    expect(allowed).to.include({ callId: 'c2', status: 'completed', outcome: 'ok' });
    expect(timeline.outcomes).to.deep.equal([{ name: 'jira_create', ok: true }]);
  });

  it('a call a PreToolUse hook refused (the worker presents it blocked, with no failure code) is saved and streamed blocked with its reason, as legacy\'s TOOL_BLOCKED', () => {
    // ask_user_question's "look first" gate: before, every harness run that asked showed "Ask user question failed.".
    seq = 0;
    const reason = 'Not asked yet: look the answer up first.';
    const events = [
      ...turnWithCalls('c1'),
      event('tool.outcome', {
        invocationId: 't1.0',
        status: 'error',
        resultRef: inlineContentRef(canonicalJsonBytes({ content: reason, isError: true })),
      }),
      event('x.pipeshub.tool.result_presented', { callId: 'c1', status: 'blocked', content: reason }),
    ];
    const call = foldTimeline(events, RUN).turns[0]!.calls[0]!;
    expect(call).to.include({ status: 'blocked', content: reason });
    expect(call).to.not.have.property('errorCode');
    const part = toolPart(call, RUN);
    expect(part).to.include({ status: 'blocked', resultPreview: reason });
    expect(part).to.not.have.property('errorCode');
    const result = callResultFrames(call, RUN)[1]!;
    expect(result).to.include({ status: 'blocked', content: reason });
    expect(result).to.not.have.property('errorCode');
  });

  it('a hook\'s refusal whose journaled outcome carries the worker\'s default failure code is still saved blocked with its reason, no code, and counts as no failed tool', () => {
    // The effect runner gives every error outcome a code ("failed"): the presented `blocked` wins, as legacy's
    // TOOL_BLOCKED is saved (status blocked, the hook's reason as preview, no errorCode, not a failed tool).
    seq = 0;
    const reason = 'Not asked yet: you have tools that may already answer this.';
    const events = [
      ...turnWithCalls('c1', 'c2'),
      event('tool.outcome', {
        invocationId: 't1.0',
        status: 'error',
        resultRef: inlineContentRef(canonicalJsonBytes({ content: reason, isError: true, errorCode: 'failed' })),
      }),
      event('x.pipeshub.tool.result_presented', { callId: 'c1', status: 'blocked', content: reason }),
      event('tool.outcome', { invocationId: 't1.1', status: 'ok' }),
    ];
    const timeline = foldTimeline(events, RUN);
    const call = timeline.turns[0]!.calls[0]!;
    expect(call).to.include({ status: 'blocked', content: reason });
    expect(call).to.not.have.property('errorCode');
    expect(call).to.not.have.property('detail');
    const part = toolPart(call, RUN);
    expect(part).to.include({ status: 'blocked', resultPreview: reason });
    expect(part).to.not.have.property('errorCode');
    const result = callResultFrames(call, RUN)[1]!;
    expect(result).to.include({ status: 'blocked', content: reason });
    expect(result).to.not.have.property('errorCode');
    expect(timeline.outcomes).to.deep.equal([{ name: 'jira_create', ok: true }]);
  });

  it('a call that ran and failed keeps its failure code and counts as failed', () => {
    seq = 0;
    const events = [
      ...turnWithCalls('c1'),
      event('tool.outcome', {
        invocationId: 't1.0',
        status: 'error',
        resultRef: inlineContentRef(canonicalJsonBytes({ content: 'boom', isError: true, errorCode: 'failed' })),
      }),
      event('x.pipeshub.tool.result_presented', { callId: 'c1', status: 'failed', content: '' }),
    ];
    const timeline = foldTimeline(events, RUN);
    expect(timeline.turns[0]!.calls[0]).to.include({ status: 'failed', errorCode: 'failed' });
    expect(timeline.outcomes).to.deep.equal([{ name: 'jira_create', ok: false }]);
  });

  it('a denial naming no call of the run changes nothing', () => {
    seq = 0;
    const events = [
      ...turnWithCalls('c1'),
      event('tool.denied', { invocationId: 't9.0', rule: 'org.writes' }),
      event('tool.denied', { invocationId: 'not-an-invocation', rule: 'org.writes' }),
    ];
    expect(foldTimeline(events, RUN).turns[0]!.calls[0]!.status).to.equal(undefined);
  });
});
