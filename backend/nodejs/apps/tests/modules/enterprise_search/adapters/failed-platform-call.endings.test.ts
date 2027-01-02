import 'reflect-metadata';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect } from 'chai';
import { canonicalJsonBytes } from '../../../../src/modules/agent-harness/contracts/canonical-json';
import { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import { inlineContentRef } from '../../../../src/modules/agent-harness/domain/run-content';
import { ACCOUNTED_TOOLS, isAccountedCall, isUnnamedFailure } from '../../../../src/modules/agent-harness/domain/turn-labels';
import { foldTimeline } from '../../../../src/modules/agent-harness/projection/timeline';
import { toolPart } from '../../../../src/modules/agent-harness/projection/transcript';
import { turnLabelMayLack } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';

/** How each ending of a platform tool's call is stored as a step, and whether that step keeps the answer from other readers. */

const RUN = 'run-1';
const allNamed = { recordIds: [], complete: true, callsCounted: true, allNamed: true };
const mayLack = (...parts: object[]): boolean => turnLabelMayLack({ messageType: 'bot_response', sourcesRead: allNamed, parts });

const stepOf = (name: string, ...ending: Array<[string, Record<string, unknown>]>): Record<string, unknown> => {
  let seq = 0;
  const event = (type: string, data: Record<string, unknown>): JournalEvent =>
    ({
      orgId: 'org-1', sessionId: 's', streamId: 's', seq: (seq += 1), runId: RUN, attemptId: `${RUN}.a1`, fence: 1, type, schemaVersion: 1,
      critical: !type.startsWith('x.'), ts: `2026-12-27T00:00:${String(seq).padStart(2, '0')}.000Z`, writer: 'worker', visibility: 'owner', data,
    }) as JournalEvent;
  const events = [
    event('turn.started', { turn: 1 }),
    event('model.response', {
      messageRef: inlineContentRef(canonicalJsonBytes({ text: '', toolCalls: [{ id: 'c1', name, args: {} }] })),
      toolCalls: [{ callId: 'c1', modelName: name, argsDigest: `sha256:${'c'.repeat(64)}` }],
      usage: { inputTokens: 0, outputTokens: 0 }, provider: 'p', transport: 't',
    }),
    ...ending.map(([type, data]) => event(type, { invocationId: 't1.0', ...data })),
  ];
  return toolPart(foldTimeline(events, RUN).turns[0]!.calls[0]!, RUN);
};
const result = (errorCode?: string) => ({ resultRef: inlineContentRef(canonicalJsonBytes({ content: 'x', isError: true, ...(errorCode && { errorCode }) })) });
const SQL = 'sql__execute_sql_query';

describe('a platform tool\'s call that ended without an answer', () => {
  const cases: Array<[string, string, boolean, Array<[string, Record<string, unknown>]>]> = [
    ['it failed', 'failed', true, [['tool.outcome', { status: 'error', ...result('failed') }]]],
    ['it failed, kept before a step said why', 'failed', true, [['tool.outcome', { status: 'error', ...result() }]]],
    ['its worker died, and the next attempt settled it', 'failed', true, [['tool.intent', { toolId: 'pipeshub@sql/execute_sql_query', effect: 'read' }], ['tool.outcome', { status: 'error', ...result() }]]],
    ['it ran out of time', 'failed', true, [['tool.outcome', { status: 'timeout', ...result('timeout') }]]],
    ['it was stopped', 'failed', true, [['tool.outcome', { status: 'cancelled' }]]],
    ['called in a way it does not take', 'failed', false, [['tool.outcome', { status: 'error', ...result('invalid_call') }]]],
    ['a person refused it', 'blocked', false, [['tool.denied', { rule: 'org.writes' }], ['tool.outcome', { status: 'error' }]]],
    ['a hook refused it, and its record does not say so', 'blocked', false, [
      ['tool.outcome', { status: 'error', ...result() }],
      ['x.pipeshub.provenance.recorded', { toolId: 'pipeshub@sql/execute_sql_query', rule: 'opaque', provenance: { readers: 'public', integrity: 'first_party', sources: [] } }],
      ['x.pipeshub.tool.result_presented', { callId: 'c1', status: 'blocked', content: 'not allowed' }],
    ]],
    ['its run was given up before it ended', 'running', false, [['run.quarantined', { lastErrorType: 'X' }]]],
  ];
  for (const [what, status, closes, ending] of cases)
    it(`${what}: stored as ${status}, and ${closes ? 'closes' : 'does not close'} the answer`, () => {
      const step = stepOf(SQL, ...ending);
      expect(step['status']).to.equal(status);
      expect(mayLack(step)).to.equal(closes);
    });

  it('one that failed closes the answer though the next try worked; without it the answer is shown', () => {
    const ok = { type: 'tool_call', toolCallId: 'c2', toolName: SQL, status: 'completed' };
    expect(mayLack({ ...ok, toolCallId: 'c1', status: 'failed' }, ok)).to.equal(true);
    expect(mayLack(ok)).to.equal(false);
  });

  it('one of a sub-agent counts as well', () => {
    expect(mayLack({ type: 'sub_agent', parts: [{ type: 'tool_call', toolName: SQL, status: 'failed' }] })).to.equal(true);
  });

  it('a code graph\'s failed call closes it; one that reads nothing, or is accounted for by other means, does not', () => {
    const failed = (toolName: string) => mayLack({ type: 'tool_call', toolCallId: 'c1', toolName, status: 'failed' });
    for (const tool of ['codegraph__read_code', 'knowledgegraph__find_co_mentioned_entities', 'database_sandbox__execute_postgresql', 'skill_manage']) expect(failed(tool), tool).to.equal(true);
    for (const tool of [...ACCOUNTED_TOOLS, 'coding_agent', 'calculator__evaluate_expression', 'web_search', 'remember', 'load_skill']) expect(failed(tool), tool).to.equal(false);
  });

  it('one of a server\'s or a connector\'s tool named like an accounted one closes it: its stored name carries a prefix', () => {
    // As `build_namespaced_tool_name`, `export_name` (MCP servers and API toolsets) and a toolset's own tools name them.
    for (const toolName of ['mcp_acme_run_code', 'mcp_run_code_run_code', 'api_acme_run_code', 'jira__run_code', 'acme__save_artifact']) expect(mayLack({ type: 'tool_call', toolCallId: 'c1', toolName, status: 'failed' }), toolName).to.equal(true);
  });
});

describe('the platform tools accounted for by other means', () => {
  const vector = JSON.parse(readFileSync(join(__dirname, '../../../../../../../contracts/harness/vectors/accounted-tools.json'), 'utf8')) as {
    tools: Record<string, string>; subAgents: string[]; notAccounted: string[];
  };
  const failed = (toolId: string, rule: string, readers = 'public') =>
    isUnnamedFailure({ type: 'x.pipeshub.provenance.recorded', data: { toolId, rule, provenance: { readers } } } as never);

  it('are the ones the contract lists, by name and by id', () => {
    expect([...ACCOUNTED_TOOLS].sort()).to.deep.equal(Object.keys(vector.tools).sort());
    for (const id of [...Object.values(vector.tools), ...vector.subAgents]) expect(isAccountedCall(id), id).to.equal(true);
    for (const id of vector.notAccounted) expect(isAccountedCall(id), id).to.equal(false);
  });

  it('are the only ones whose failed call the run\'s own list does not count', () => {
    for (const rule of ['opaque_failed', 'opaque']) {
      for (const id of Object.values(vector.tools)) expect(failed(id, rule), id).to.equal(false);
      for (const id of vector.notAccounted) expect(failed(id, rule), id).to.equal(true);
    }
    expect(failed('pipeshub@sql/execute_sql_query', 'opaque_refused')).to.equal(false);
    expect(failed('pipeshub@sql/execute_sql_query', 'opaque', 'unknown'), 'one that answered').to.equal(false);
  });
});
