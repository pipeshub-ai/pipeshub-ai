/**
 * UX2 VC-5: Node labels the history it imports from what the conversation
 * knows of each message: a user's turn names its attachments, a durable
 * answer carries the label recorded with it, and an answer legacy wrote is
 * unknown. The label travels as `x.pipeshub.history.labelled` with the
 * import, and the journal's catalog accepts it from Node only.
 */
import { expect } from 'chai';
import { admittedJournalAppend } from '../../../src/modules/agent-harness/domain/execution';
import { type JournalAppend, validateJournalAppend } from '../../../src/modules/agent-harness/domain/journal';
import { inlineContentRef } from '../../../src/modules/agent-harness/domain/run-content';
import {
  HistoryMessage,
  historyEvents,
  historyLabelledEvent,
  importLabel,
  labelNaming,
  planSessionImport,
  sessionImportedEvent,
} from '../../../src/modules/agent-harness/domain/session-import';
import { openedByAsker } from '../../../src/modules/agent-harness/domain/sources-given';
import { canonicalJsonBytes } from '../../../src/modules/agent-harness/contracts/canonical-json';
import { messageProvenance } from '../../../src/libs/repositories/agent-harness/history-source/mongo';
import type { IMessage } from '../../../src/modules/enterprise_search/types/conversation.interfaces';

const PRIVATE = { complete: true, sources: [{ kind: 'indexed' as const, recordId: 'rec-1' }] };
const PUBLIC = { complete: true, sources: [] };
const UNKNOWN = { complete: false, sources: [] };

const message = (seq: number, role: string, provenance: HistoryMessage['provenance']): HistoryMessage => ({
  seq,
  turns: [{ role, content: `m${seq}` }],
  provenance,
});

describe('the label of imported history (UX2 VC-5)', () => {
  it("a user's turn names its attachments; a durable answer its label; a legacy answer is unknown", () => {
    const user = { messageType: 'user_query', content: 'q', attachments: [{ recordId: 'att-1' }] } as unknown as IMessage;
    expect(messageProvenance(user)).to.deep.equal({ complete: true, sources: [{ kind: 'attachment', recordId: 'att-1' }] });
    expect(messageProvenance({ messageType: 'user_query', content: 'q' } as IMessage)).to.deep.equal(PUBLIC);
    expect(messageProvenance({ messageType: 'bot_response', content: 'a', label: PRIVATE } as IMessage)).to.deep.equal(PRIVATE);
    expect(messageProvenance({ messageType: 'bot_response', content: 'a' } as IMessage)).to.equal(null);
    expect(messageProvenance({ messageType: 'bot_response', content: 'a', label: { complete: 'yes' } } as unknown as IMessage)).to.equal(null);
    expect(messageProvenance({ messageType: 'system', content: 's' } as IMessage)).to.equal(null);
  });

  it("an answer whose steps used what its label does not name is unknown; so is a copy, unless its list was counted with them", () => {
    const step = (toolName: string) => ({ type: 'tool_call', toolCallId: 'c', toolName, status: 'completed' });
    const answer = (over: object) =>
      messageProvenance({ messageType: 'bot_response', content: 'a', label: PRIVATE, ...over } as unknown as IMessage);
    const list = (over: object = {}) => ({ sourcesRead: { recordIds: ['r'], complete: true, callsCounted: true, ...over } });
    expect(answer({ parts: [step('jira__search_issues')] })).to.equal(null);
    expect(answer({ parts: [step('knowledgegraph__search')] })).to.deep.equal(PRIVATE);
    for (const copy of [{ copied: true }, { foreignTurn: true }]) {
      expect(answer({ ...copy }), 'no list').to.equal(null);
      expect(answer({ ...copy, ...list({ callsCounted: undefined }) }), 'not counted').to.equal(null);
      expect(answer({ ...copy, ...list({ complete: false }) }), 'not whole').to.equal(null);
      expect(answer({ ...copy, ...list() })).to.deep.equal(PRIVATE);
    }
  });

  it('the import joins what the model will read of it; a message it reads nothing of adds nothing', () => {
    const durable = [message(1, 'user_query', PUBLIC), message(2, 'bot_response', PRIVATE)];
    expect(importLabel(durable, 0)).to.deep.equal(PRIVATE);
    expect(importLabel([message(1, 'user_query', PUBLIC)], 0)).to.deep.equal(PUBLIC);
    expect(importLabel([...durable, message(3, 'bot_response', null)], 0)).to.deep.equal(UNKNOWN);
    expect(importLabel([...durable, { seq: 3, turns: [], provenance: null }], 0)).to.deep.equal(PRIVATE);
    // Only what the plan imports: a delta after the ledger counts its own messages.
    expect(importLabel([message(1, 'bot_response', null), message(2, 'user_query', PUBLIC)], 1)).to.deep.equal(PUBLIC);
  });

  it('an unknown one names what the earlier answers used, as far as the asker could open it, and stays unknown', () => {
    const indexed = (...ids: string[]) => ids.map((recordId) => ({ kind: 'indexed' as const, recordId }));
    const given = openedByAsker({ recordIds: ['rec-b'], read: ['rec-a', 'rec-c'], mayLack: ['rec-c'], readCut: true, complete: true });
    const named = labelNaming(UNKNOWN, given);
    expect(named).to.deep.equal({ complete: false, sources: indexed('rec-b', 'rec-a') });
    expect(labelNaming(UNKNOWN, undefined)).to.deep.equal(UNKNOWN);
    // A known one says it all already.
    expect(labelNaming(PRIVATE, given)).to.deep.equal(PRIVATE);
    // The journal takes it, and at most what its schema allows.
    const many = Array.from({ length: 2_001 }, (_, i) => `rec-${i}`);
    const most = labelNaming(UNKNOWN, ['used', ...many]);
    expect(most.sources).to.have.length(2_000);
    expect(most.sources[0], 'those used are kept first').to.deep.equal({ kind: 'indexed', recordId: 'used' });
    expect(labelNaming(UNKNOWN, ['x'.repeat(1_025)])).to.deep.equal(UNKNOWN);
    const ref = inlineContentRef(canonicalJsonBytes([]));
    for (const label of [named, most]) {
      const append = admittedJournalAppend(
        { orgId: 'org_1', sessionId: 'ses_1', runId: 'run_1', actorId: 'user_1' },
        'session',
        [historyLabelledEvent(ref, label)],
      );
      expect(() => validateJournalAppend(append as JournalAppend)).to.not.throw();
    }
  });

  it("names what a run was given on every such turn, unless the run's own import does", () => {
    const dana = { historySources: ['rec-a'] };
    const named = { complete: false, sources: [{ kind: 'indexed', recordId: 'rec-a' }] };
    const labels = (...args: Parameters<typeof historyEvents>) => historyEvents(...args).map((e) => e.data?.['label'] ?? e.type);
    expect(labels(dana)).to.deep.equal([named]);
    expect(labels({})).to.deep.equal([]);
    expect(labels({ historySources: [] })).to.deep.equal([]);
    // Beside an import: its own label when that is not known, else an event before it.
    const ref = inlineContentRef(canonicalJsonBytes([{ role: 'user_query', content: 'q' }]));
    const beside = (label: typeof UNKNOWN | typeof PRIVATE) => ({
      plan: { upToMessageSeq: 1, turns: [{ role: 'user_query', content: 'q' }], replacesHistory: false, label },
      ref,
    });
    expect(labels(dana, beside(UNKNOWN))).to.deep.equal(['session.imported', named]);
    expect(labels(dana, beside(PUBLIC))).to.deep.equal([named, 'session.imported', PUBLIC]);
    expect(labels({ historySources: ['rec-1'] }, beside(PRIVATE)), 'a known label says nothing of who read it').to.deep.equal([
      { complete: false, sources: [{ kind: 'indexed', recordId: 'rec-1' }] }, 'session.imported', PRIVATE,
    ]);
    const append = admittedJournalAppend(
      { orgId: 'org_1', sessionId: 'ses_1', runId: 'run_1', actorId: 'dana' },
      'session',
      historyEvents(dana),
    );
    expect(() => validateJournalAppend(append as JournalAppend)).to.not.throw();
  });

  it('the plan carries it, and the admission journals it beside its import, as Node', () => {
    const messages = [message(1, 'user_query', PUBLIC), message(2, 'bot_response', PRIVATE)];
    const { plan } = planSessionImport({ messages, lastSeq: 2, ledger: null }, false);
    expect(plan!.label).to.deep.equal(PRIVATE);
    const ref = inlineContentRef(canonicalJsonBytes(plan!.turns));
    const append = admittedJournalAppend(
      { orgId: 'org_1', sessionId: 'ses_1', runId: 'run_1', actorId: 'user_1' },
      'session',
      [sessionImportedEvent(plan!, ref), historyLabelledEvent(ref, plan!.label)],
    );
    expect(append.events.map((e) => e.type)).to.deep.equal(['session.imported', 'x.pipeshub.history.labelled', 'run.admitted']);
    expect(append.events[1]!.data).to.deep.equal({ transcriptDigest: ref.hash, label: PRIVATE });
    expect(append.events[1]!.critical).to.equal(false);
    expect(() => validateJournalAppend(append)).to.not.throw();
    expect(() => validateJournalAppend({ ...append, writer: 'worker' })).to.throw();
  });
});
