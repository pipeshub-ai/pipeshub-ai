import 'reflect-metadata';
import { expect } from 'chai';
import { historyWithoutRows } from '../../../src/modules/agent-harness/domain/run-history';
import {
  RecordApprovalExpiry,
  RunHistoryRecordRedaction,
} from '../../../src/modules/agent-harness/application/run-history-record-redaction';
import { RunInputSeal } from '../../../src/modules/agent-harness/application/run-input-seal';
import type {
  RunHistoryRedactionStore,
  StoredHistoryFields,
} from '../../../src/modules/agent-harness/ports/run-history-redaction';
import { ConflictError } from '../../../src/libs/errors/http.errors';

const GONE_TEXT = 'Carol earns 185k';
const answer = (ref: string, text: string) => ({
  content: text,
  role: 'bot_response',
  referenceData: [{ name: 'Salaries.xlsx', id: 'tool-id-1' }],
  tool_results: [{ tool_name: 'search', result: text }],
  _ref: ref,
  _ver: 'v1',
});
const history = () => [
  { content: 'what does Carol earn?', role: 'user_query', _ref: 'q1' },
  answer('a1', `${GONE_TEXT} [1]`),
  { content: 'and Q3?', role: 'user_query', _ref: 'q2' },
  answer('a2', 'Q3 grew 12% [2]'),
];

describe('historyWithoutRows: what a run was admitted with, without what a deleted record gave it', () => {
  it("clears the words, references and tool results of the rows that name the record and keeps every entry's place", () => {
    const next = historyWithoutRows(history(), new Set(['a1']));
    expect(next).to.deep.equal([
      history()[0],
      { content: '', role: 'bot_response', _ref: 'a1', _ver: 'v1' },
      history()[2],
      history()[3],
    ]);
    expect(JSON.stringify(next)).to.not.include(GONE_TEXT);
  });

  it("leaves a question, another row's answer and an entry with no seal; a second pass changes nothing", () => {
    expect(historyWithoutRows(history(), new Set(['q1', 'other']))).to.equal(null);
    expect(historyWithoutRows([{ content: GONE_TEXT, role: 'bot_response' }], new Set(['a1']))).to.equal(null);
    const once = historyWithoutRows(history(), new Set(['a1']));
    expect(historyWithoutRows(once!, new Set(['a1']))).to.equal(null);
  });
});

/** A store over one org's runs (history fields by run) and memories, as the stores answer. */
class FakeStore implements RunHistoryRedactionStore<string> {
  runs = new Map<string, { sessionId: string; history: StoredHistoryFields }>();
  memories: string[] = [];
  changedUnderneath = false;
  namingRows = async () => ({ rowIds: ['a1'], sessionIds: ['s1'] });
  runsWithHistory = async (_org: string, sessions: readonly string[]) =>
    [...this.runs]
      .filter(([, r]) => sessions.includes(r.sessionId))
      .map(([runId, r]) => ({ runId, sessionId: r.sessionId, history: structuredClone(r.history) }));
  replaceHistory = async (_tx: string, _org: string, runId: string, before: StoredHistoryFields, after: StoredHistoryFields) => {
    const run = this.runs.get(runId);
    if (!run || this.changedUnderneath || JSON.stringify(run.history) !== JSON.stringify(before)) return false;
    run.history = structuredClone(after);
    return true;
  };
  memoriesNaming = async () => this.memories;
}

const service = (store: FakeStore, deleted: string[] = [], stored: Map<string, unknown[]> = new Map()) =>
  new RunHistoryRecordRedaction<string>({
    store,
    history: {
      read: async (_run, ref) => structuredClone(stored.get(ref.hash) ?? []) as never,
      store: async (_run, turns) => {
        const hash = `h${String(stored.size)}`;
        stored.set(hash, structuredClone([...turns]));
        return { parts: [`sealed:r/${hash}`], hash, size: 1, turns: turns.length };
      },
    },
    input: new RunInputSeal(null),
    index: { find: async () => [], dropPayloads: async () => undefined },
    memories: {
      delete: async (_org, id) => {
        deleted.push(id);
        return true;
      },
    },
    transaction: (work) => work('tx'),
  });

describe('RunHistoryRecordRedaction: the histories runs were admitted with and the memories turns proposed', () => {
  it('rewrites an inline history and one kept by reference, deletes the memories the store names, and is idempotent', async () => {
    const store = new FakeStore();
    const stored = new Map<string, unknown[]>([['h-old', history()]]);
    store.runs.set('inline', { sessionId: 's1', history: { previousConversations: history() } });
    store.runs.set('byRef', {
      sessionId: 's1',
      history: { historyRef: { parts: ['sealed:r/h-old'], hash: 'h-old', size: 1, turns: 4 } },
    });
    store.runs.set('elsewhere', { sessionId: 's2', history: { previousConversations: history() } });
    store.memories = ['m1'];
    const deleted: string[] = [];
    const redaction = service(store, deleted, stored);

    expect(await redaction.redact('o1', ['gone'])).to.deep.equal({ runs: 2, memories: 1, runIds: ['inline', 'byRef'] });

    expect(JSON.stringify(store.runs.get('inline')!.history)).to.not.include(GONE_TEXT);
    const ref = store.runs.get('byRef')!.history.historyRef as { hash: string };
    expect(ref.hash).to.not.equal('h-old');
    expect(JSON.stringify(stored.get(ref.hash))).to.not.include(GONE_TEXT);
    expect(JSON.stringify(store.runs.get('elsewhere')!.history)).to.include(GONE_TEXT);
    expect(deleted).to.deep.equal(['m1']);

    store.memories = [];
    expect(await redaction.redact('o1', ['gone'])).to.deep.equal({ runs: 0, memories: 0, runIds: ['inline', 'byRef'] });
  });

  it('raises when a history changed while it was rewritten, so the redaction is retried', async () => {
    const store = new FakeStore();
    store.runs.set('inline', { sessionId: 's1', history: { previousConversations: history() } });
    store.changedUnderneath = true;
    let failure: unknown;
    try {
      await service(store).redact('o1', ['gone']);
    } catch (error) {
      failure = error;
    }
    expect(failure).to.be.instanceOf(ConflictError);
  });
});

describe('RecordApprovalExpiry: a pending approval of a run that read a deleted record can no longer be decided', () => {
  it("expires every open interaction of such a run through the approval deadline's decision, once, and leaves a run with none", async () => {
    const open = new Map<string, string[]>([['r1', ['i1', 'i2']], ['r2', []]]);
    const resolved: Array<Record<string, unknown>> = [];
    const expiry = new RecordApprovalExpiry({
      executions: {
        get: async (_org: string, runId: string) =>
          open.has(runId) ? ({ runId, revision: 7, openInteractions: open.get(runId) } as never) : null,
      },
      interactions: {
        resolveAll: async (command) => {
          resolved.push(command as never);
          open.set(command.runId, []);
          return {} as never;
        },
      },
    });

    expect(await expiry.expire('o1', ['r1', 'r1', 'r2', 'gone-run'])).to.equal(1);
    expect(resolved).to.deep.equal([
      {
        orgId: 'o1', runId: 'r1', interactionIds: ['i1', 'i2'], decision: 'expired', channel: 'system',
        by: 'p_system_expiry', commandId: 'record-redacted:r1:7',
      },
    ]);
    // Nothing is left to decide: a second pass resolves nothing.
    expect(await expiry.expire('o1', ['r1'])).to.equal(0);
  });
});
