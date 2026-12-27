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
        toolRecords: [{ _key: 'r3' }, { id: 'live:x' }, { origin: 'REPOSITORY', recordId: 'repo' }, { sourceKind: 'Chat', recordId: 'chat-1' }],
        knownRecordNames: [{ id: 'r4', name: 'Four' }, { id: 'live:y', name: 'x' }, 'junk'],
      }),
    ).to.deep.equal(['r1', 'r2', 'r3', 'r4']);
    expect(
      journalRecordIds('x.pipeshub.answer.finalized', {
        citations: [
          { citationType: 'vectordb|document', metadata: { recordId: 'r1' } },
          { citationType: 'web|url', metadata: { recordId: 'https://a' } },
          { citationType: 'vectordb|document', metadata: { recordId: 'chat-1', sourceKind: 'chat' } },
        ],
      }),
    ).to.deep.equal(['r1']);
    expect(
      journalRecordIds('x.pipeshub.citation.recorded', {
        citations: [
          { citationId: 'c1', recordId: 'r1' },
          { citationId: 'c2', recordId: 'https://a', sourceKind: 'web' },
          { citationId: 'c3', recordId: 'live:x', sourceKind: 'live' },
          { citationId: 'c4', recordId: 'chat-1', sourceKind: 'chat' },
        ],
      }),
    ).to.deep.equal(['r1']);
    expect(journalRecordIds('tool.outcome', { records: { v: { recordId: 'r1' } } })).to.deep.equal([]);
    expect(journalRecordIds('x.pipeshub.citations.recorded', null)).to.deep.equal([]);
  });

  it('removes an answer that cites a deleted record whole, though it cites a kept one too, and changes nothing again', () => {
    const text = 'Intro [2]. Gone [1]. Tail [2].';
    const answer = {
      answer: text,
      partTexts: [text, 'More [2].'],
      notFound: { subject: 'gone.pdf', hits: 0, line: 'I found nothing on gone.pdf.', near: [] },
      limits: { items: [], line: 'I could not open gone.pdf.' },
      reasoning: [{ content: 'thinking about it' }],
      citations: [
        { chunkIndex: 1, content: 'gone text', citationType: 'vectordb|document', metadata: { recordId: 'r1' } },
        { chunkIndex: 2, content: 'kept text', citationType: 'vectordb|document', metadata: { recordId: 'r2' } },
      ],
    };
    const once = redactEventData('x.pipeshub.answer.finalized', answer, new Set(['r1']), false)!.data as Record<string, unknown>;
    expect(once).to.deep.include({ answer: '', partTexts: ['', ''], reasoning: [], citations: [], sourceRemoved: true });
    expect(once).to.not.have.any.keys('notFound', 'limits');
    expect(redactEventData('x.pipeshub.answer.finalized', once, new Set(['r1']), false)).to.equal(null);
  });

  it('removes the answer of a run that read the record whole, though it cites only kept records', () => {
    const answer = {
      answer: 'Bob earns 170k [2].',
      partTexts: ['Bob earns 170k [2].'],
      citations: [{ chunkIndex: 2, content: 'kept text', citationType: 'vectordb|document', metadata: { recordId: 'r2' } }],
    };
    const once = redactEventData('x.pipeshub.answer.finalized', answer, new Set(['r1']), true)!.data as Record<string, unknown>;
    expect(once).to.deep.include({ answer: '', partTexts: [''], citations: [], sourceRemoved: true });
    expect(redactEventData('x.pipeshub.answer.finalized', answer, new Set(['r1']), false)).to.equal(null);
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
    // A run that read the record: nothing of its answer is left.
    expect(redactEventData('x.pipeshub.answer.finalized', { answer: 'a' }, gone, true)?.data).to.deep.equal({
      answer: '',
      sourceRemoved: true,
    });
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

  it("a recorded citation of the record keeps its ids alone; another record's and a chat's stay as they were", () => {
    const kept = [
      { citationId: 'c2', recordId: 'r2', quote: { exact: 'kept text' }, quoteHash: 'sha256-keptkept' },
      { citationId: 'c3', recordId: 'r1', sourceKind: 'chat', quoteHash: 'sha256-chatchat' },
    ];
    const cited = {
      citationId: 'c1',
      recordId: 'r1',
      blockIndex: 3,
      virtualRecordId: 'v1',
      sourceKind: 'indexed',
      externalRevisionId: 'etag',
      blockId: 'b1',
      span: { start: 0, end: 4 },
      quote: { exact: 'gone text', prefix: 'before' },
      blockHash: 'sha256-gonegone',
      quoteHash: 'sha256-gonegone',
      recordHash: 'sha256-gonegone',
      fetchedAt: '2026-12-15T10:00:00Z',
      indexedAt: '2026-12-15T10:00:00Z',
    };
    const once = redactEventData('x.pipeshub.citation.recorded', { invocationId: 'i', citations: [cited, ...kept] }, gone, false);
    expect(once?.data).to.deep.equal({
      invocationId: 'i',
      citations: [{ citationId: 'c1', recordId: 'r1', blockIndex: 3, virtualRecordId: 'v1', sourceKind: 'indexed' }, ...kept],
    });
    expect(redactEventData('x.pipeshub.citation.recorded', once?.data as Record<string, unknown>, gone, true)).to.equal(null);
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
