import { expect } from 'chai';
import {
  InMemoryJournalStore,
  InMemoryPayloadStore,
} from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import { InMemoryJournalRecordIndex } from '../../../src/modules/agent-harness/adapters/in-memory-journal-record-index';
import {
  journalRecordIds,
  REDACTED_RESULT_TEXT,
  redactEventData,
} from '../../../src/modules/agent-harness/domain/journal-record-redaction';
import { describeJournalRecordRedactionContract } from './support/journal-record-redaction-contract';

describeJournalRecordRedactionContract<unknown>('in memory', () => {
  const journal = new InMemoryJournalStore();
  const payloads = new InMemoryPayloadStore();
  const index = new InMemoryJournalRecordIndex(journal, payloads);
  return {
    journal,
    payloads,
    index,
    // What a store's transaction gives: payloads an attempt stored are gone when it fails.
    transact: async (work) => {
      const before = new Map(payloads.objects);
      try {
        return await work(undefined);
      } catch (error) {
        payloads.objects.clear();
        for (const [ref, bytes] of before) payloads.objects.set(ref, bytes);
        throw error;
      }
    },
    asOrg: (_orgId, work) => work(),
    beganBeforeIndex: (orgId, streamId) => {
      index.beganBeforeIndex(orgId, streamId);
      return Promise.resolve();
    },
    storedPayloads: (orgId) =>
      Promise.resolve(
        [...payloads.objects.entries()]
          .filter(([ref]) => ref.startsWith(`memory:${orgId}:`))
          .map(([, bytes]) => bytes),
      ),
  };
});

describe('what a deleted record leaves in a journal event', () => {
  const gone = new Set(['r1']);

  it('names the graph records whose text an event holds, not web pages, live items or other events', () => {
    expect(
      journalRecordIds('x.pipeshub.citations.recorded', {
        records: { v1: { recordId: 'r2' }, v2: { metadata: { recordId: 'r1' } }, v3: null },
        finalResults: [{ metadata: { recordId: 'r1' } }, { metadata: { sourceKind: 'web', recordId: 'https://a' } }],
        toolRecords: [{ _key: 'r3' }, { id: 'live:x' }, { origin: 'REPOSITORY', recordId: 'repo' }],
        knownRecordNames: [{ id: 'r4', name: 'Four' }, { id: 'live:y', name: 'x' }, 'junk'],
      }),
    ).to.deep.equal(['r1', 'r2', 'r3', 'r4']);
    expect(
      journalRecordIds('x.pipeshub.answer.finalized', {
        citations: [
          { citationType: 'vectordb|document', metadata: { recordId: 'r1' } },
          { citationType: 'web|url', metadata: { recordId: 'https://a' } },
        ],
      }),
    ).to.deep.equal(['r1']);
    expect(journalRecordIds('tool.outcome', { records: { v: { recordId: 'r1' } } })).to.deep.equal([]);
    expect(journalRecordIds('x.pipeshub.citations.recorded', null)).to.deep.equal([]);
  });

  it("keeps the sentences around what an answer's redaction left when it runs again", () => {
    const text = 'Intro [2]. Gone [1]. Tail [2].';
    const answer = {
      answer: text,
      partTexts: [text],
      citations: [
        { chunkIndex: 1, content: 'gone text', citationType: 'vectordb|document', metadata: { recordId: 'r1' } },
        { chunkIndex: 2, content: 'kept text', citationType: 'vectordb|document', metadata: { recordId: 'r2' } },
      ],
    };
    const once = redactEventData('x.pipeshub.answer.finalized', answer, new Set(['r1']), false)!.data as Record<string, unknown>;
    expect(once.answer).to.equal('Intro [2]. [1]. Tail [2].');
    expect(once.partTexts).to.deep.equal(['Intro [2]. [1]. Tail [2].']);
    expect(redactEventData('x.pipeshub.answer.finalized', once, new Set(['r1']), false)).to.equal(null);
  });

  it('removes the sentence of a citation an earlier release emptied but left the answer of, when the sweep runs it again', () => {
    const text = 'Intro [2]. Gone [1]. Tail [2].';
    const answer = {
      answer: text,
      partTexts: [text],
      citations: [
        // as the earlier redactor left it: the citation emptied, the answer's text as it was
        { chunkIndex: 1, content: '', citationType: 'vectordb|document', metadata: { recordId: 'r1', recordDeleted: true } },
        { chunkIndex: 2, content: 'kept text', citationType: 'vectordb|document', metadata: { recordId: 'r2' } },
      ],
    };
    const again = redactEventData('x.pipeshub.answer.finalized', answer, new Set(['r1']), false)!.data as Record<string, unknown>;
    expect(again.answer).to.equal('Intro [2]. [1]. Tail [2].');
    expect(again.partTexts).to.deep.equal(['Intro [2]. [1]. Tail [2].']);
    expect(redactEventData('x.pipeshub.answer.finalized', again, new Set(['r1']), false)).to.equal(null);
  });

  it('clears an answer whole when only the deleted source\'s markers would be left, though the run read a kept record', () => {
    const text = 'Carol earns 185k [1]. Bob earns 170k [1].';
    const answer = {
      answer: text,
      partTexts: [text],
      citations: [{ chunkIndex: 1, content: 'gone text', citationType: 'vectordb|document', metadata: { recordId: 'r1' } }],
    };
    const reads = new Set(['r1', 'r9']);
    const once = redactEventData('x.pipeshub.answer.finalized', answer, new Set(['r1']), true, reads)!.data as Record<string, unknown>;
    expect(once.answer).to.equal('');
    expect(once.partTexts).to.deep.equal(['']);
    expect(once.sourceRemoved).to.deep.equal({ scope: 'whole' });
    expect(redactEventData('x.pipeshub.answer.finalized', once, new Set(['r1']), true, reads)).to.equal(null);
  });

  it('leaves an event that holds nothing of the record, and a tool result of a run that never read it, unchanged', () => {
    expect(
      redactEventData('x.pipeshub.citations.recorded', { records: { v: { recordId: 'r2', content: 'x' } } }, gone, true),
    ).to.equal(null);
    expect(
      redactEventData('tool.outcome', { invocationId: 'c', status: 'ok', resultRef: { ref: 'inline:e30=', hash: 'h', size: 2 } }, gone, false),
    ).to.equal(null);
    expect(redactEventData('turn.started', { turn: 1 }, gone, true)).to.equal(null);
    expect(redactEventData('x.pipeshub.answer.finalized', { answer: 'a' }, gone, false)).to.equal(null);
    // A run that read the record, whose answer cites nothing else and read nothing else: nothing of it is left.
    expect(redactEventData('x.pipeshub.answer.finalized', { answer: 'a' }, gone, true)?.data).to.deep.equal({
      answer: '',
      sourceRemoved: { scope: 'whole' },
    });
    expect(
      redactEventData('x.pipeshub.answer.finalized', { answer: 'a' }, gone, true, new Set(['r2']))?.data,
      'a record it read is kept: the uncited prose stays',
    ).to.deep.equal({ answer: 'a', sourceRemoved: { scope: 'part' } });
  });

  it("replaces every tool result of the record's run with one that still decodes, and drops the sealed blob it named", () => {
    const failed = redactEventData(
      'tool.outcome',
      { invocationId: 'c', status: 'error', labels: {}, resultRef: { ref: 'sealed:run-1/memory:o:h', hash: 'h', size: 9 } },
      gone,
      true,
    );
    expect(failed?.droppedRefs).to.deep.equal(['memory:o:h']);
    const ref = (failed?.data.resultRef as { ref: string }).ref;
    expect(JSON.parse(Buffer.from(ref.slice('inline:'.length), 'base64url').toString())).to.deep.equal({
      content: REDACTED_RESULT_TEXT,
      isError: true,
    });
    // A placeholder is left as it is.
    expect(redactEventData('tool.outcome', failed?.data as Record<string, unknown>, gone, true)).to.equal(null);

    const child = redactEventData(
      'child.completed',
      { childRunId: 'k', outcome: 'answered', labels: {}, resultRef: { ref: 'inline:e30=', hash: 'h', size: 2 } },
      gone,
      true,
    );
    expect(child?.droppedRefs).to.deep.equal([]);
    const doc = (child?.data.resultRef as { ref: string }).ref.slice('inline:'.length);
    expect(JSON.parse(Buffer.from(doc, 'base64url').toString())).to.deep.equal({ output: REDACTED_RESULT_TEXT, success: true });

    const transcript = redactEventData(
      'x.pipeshub.native.transcript',
      { turnId: 't', part: 0, lines: 4, sizeBytes: 90, final: true, truncated: false, content: { ref: 'sealed:run-1/memory:o:t', hash: 'h', size: 90 } },
      gone,
      true,
    );
    expect(transcript?.data).to.include({ lines: 0, sizeBytes: 0 });
    expect(transcript?.droppedRefs).to.deep.equal(['memory:o:t']);

    const measured = redactEventData('x.pipeshub.telemetry.recorded', { name: 'retrieval_context', value: { chunks: ['x'] } }, gone, true);
    expect(measured?.data).to.deep.equal({ name: 'retrieval_context', value: {} });
    expect(redactEventData('x.pipeshub.telemetry.recorded', measured?.data as Record<string, unknown>, gone, true)).to.equal(null);
    expect(redactEventData('x.pipeshub.telemetry.recorded', { name: 'run_usage', value: { calls: 1 } }, gone, true)).to.equal(null);

    const presented = redactEventData('x.pipeshub.tool.result_presented', { callId: 'c', status: 'completed', content: 'x', savedContent: 'y' }, gone, true);
    expect(presented?.data).to.deep.equal({ callId: 'c', status: 'completed', content: REDACTED_RESULT_TEXT });
    expect(redactEventData('x.pipeshub.tool.result_presented', presented?.data as Record<string, unknown>, gone, true)).to.equal(null);
  });

  it('stubs an entry once, and empties a name once', () => {
    const once = redactEventData(
      'x.pipeshub.citations.recorded',
      { toolRecords: [{ recordId: 'r1', text: 'x', metadata: { recordId: 'r1', recordName: 'n' } }], knownRecordNames: [{ id: 'r1', name: 'n' }] },
      gone,
      false,
    );
    expect(once?.data).to.deep.equal({
      toolRecords: [{ recordId: 'r1', metadata: { recordId: 'r1' }, trimmed: true }],
      knownRecordNames: [{ id: 'r1', name: '' }],
    });
    expect(redactEventData('x.pipeshub.citations.recorded', once?.data as Record<string, unknown>, gone, false)).to.equal(null);
  });
});
