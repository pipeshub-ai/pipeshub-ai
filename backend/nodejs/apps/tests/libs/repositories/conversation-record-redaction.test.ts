import { expect } from 'chai';
import sinon from 'sinon';
import {
  namesGraphRecord,
  partsWithoutToolResults,
  readRecordIds,
  redactableRecordIds,
  redactedCitationMetadata,
} from '../../../src/libs/repositories/conversation/record-redaction';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { setSemanticSearchRepository } from '../../../src/libs/repositories/semantic-search';
import {
  citedRecordsInternal,
  readRecordsInternal,
  redactRecordsInternal,
  redactedRecordsInternal,
} from '../../../src/modules/enterprise_search/controller/es_controller';
import { citedRecordsSchema } from '../../../src/modules/enterprise_search/validators/es_validators';

/** What a deleted record leaves in the conversations of its org, and the two internal routes that act on it. */

const response = (): any => {
  const res: any = { status: sinon.stub(), json: sinon.stub() };
  res.status.returns(res);
  return res;
};

describe('conversation record redaction', () => {
  describe('a redacted citation', () => {
    it('keeps its record id and place and none of the text read from the record', () => {
      const metadata = {
        orgId: 'o', recordId: 'r', mimeType: 'application/pdf', origin: 'UPLOAD', extension: 'pdf', connector: 'KB',
        connectorId: 'kb1', recordType: 'FILE', sourceKind: 'indexed', blockNum: [3], pageNum: [1], recordVersion: 2,
        recordName: 'salaries.pdf', blockText: 'Carol earns 185k', sheetName: 'Pay', topics: ['pay'], categories: 'HR',
        subcategoryLevel1: 'x', departments: ['HR'], webUrl: 'https://x/salaries', externalRecordId: 'e1',
        bounding_box: [{ x: 1, y: 2 }], previewRenderable: true, hideWeburl: false, connectorInstanceName: 'HR drive',
      };
      expect(redactedCitationMetadata(metadata)).to.deep.equal({
        orgId: 'o', recordId: 'r', mimeType: 'application/pdf', origin: 'UPLOAD', extension: 'pdf', connector: 'KB',
        connectorId: 'kb1', recordType: 'FILE', sourceKind: 'indexed', blockNum: [3], pageNum: [1], recordVersion: 2,
        recordName: '', previewRenderable: false, hideWeburl: true, recordDeleted: true,
      });
      expect(redactedCitationMetadata(undefined)).to.deep.equal({
        recordName: '', previewRenderable: false, hideWeburl: true, recordDeleted: true,
      });
    });

    it('loses the quote, its offsets and every hash of the text (MEM-V2-CIT-1a)', () => {
      const redacted = redactedCitationMetadata({
        orgId: 'o', recordId: 'r', quote: { exact: 'Carol earns 185k' }, span: { start: 0, end: 16 }, blockId: 'b',
        blockHash: 'sha256-aa', quoteHash: 'sha256-bb', recordHash: 'md5-cc', externalRevisionId: 'rev',
        fetchedAt: '2026-12-15T10:00:00Z', indexedAt: '2026-12-14T10:00:00Z',
      });
      expect(redacted).to.deep.equal({
        orgId: 'o', recordId: 'r', recordName: '', previewRenderable: false, hideWeburl: true, recordDeleted: true,
      });
    });
  });

  describe('an answer that cited or read it', () => {
    it("loses every tool result, sub-agents' too, and keeps the rest of each part", () => {
      const parts = [
        { type: 'text', content: 'prose' },
        { type: 'tool_call', toolName: 'search', args: '{"q":"pay"}', resultPreview: 'p', resultSummary: 's', resultView: { rows: [] } },
        { type: 'sub_agent', runId: 'r', parts: [{ type: 'tool_call', toolName: 'fetch_record', resultPreview: 'p' }, { type: 'text', content: 'inner' }] },
        'not a part',
      ];
      expect(partsWithoutToolResults(parts)).to.deep.equal([
        { type: 'text', content: 'prose' },
        { type: 'tool_call', toolName: 'search', args: '{"q":"pay"}' },
        { type: 'sub_agent', runId: 'r', parts: [{ type: 'tool_call', toolName: 'fetch_record' }, { type: 'text', content: 'inner' }] },
        'not a part',
      ]);
    });

    it('is left alone when it holds no tool result', () => {
      expect(partsWithoutToolResults([{ type: 'text', content: 'x' }, { type: 'sub_agent', parts: [{ type: 'text' }] }])).to.equal(null);
      expect(partsWithoutToolResults(undefined)).to.equal(null);
      expect(partsWithoutToolResults([])).to.equal(null);
    });
  });

  it("reads the record ids of the answers' sourcesRead once each, leaving out live items", () => {
    expect(readRecordIds([['a', 'b'], ['b', 'live:drive:1', ''], undefined, 'x', [7]])).to.deep.equal(['a', 'b']);
  });

  it('takes each record id once, and only a non-empty string of a sane length', () => {
    expect(redactableRecordIds(['a', 'a', '', 7, null, 'x'.repeat(129), 'b'])).to.deep.equal(['a', 'b']);
  });

  it('a sweep asks the graph only about citations of records: not a web page, a repository file or a live item', () => {
    expect(namesGraphRecord('vectordb|document', { recordId: 'r' })).to.equal(true);
    expect(namesGraphRecord('web|search', { recordId: 'r' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: 'r', origin: 'WEB_SEARCH' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: 'r', origin: 'REPOSITORY' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: 'r', sourceKind: 'live' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: 'live:drive:1' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: '' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', null)).to.equal(false);
    // A chat citation names a conversation, never a graph record: the deletion sweep must not wipe it (MEM-V2-CIT-1a).
    expect(namesGraphRecord('vectordb|document', { recordId: 'chat-1', sourceKind: 'chat' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: 'chat-1', sourceKind: ' Chat ' })).to.equal(false);
  });

  it("the sweep's cursor may be any stored record id, a web citation's long address included", () => {
    const address = `https://example.test/${'a'.repeat(10_000)}`;
    expect(citedRecordsSchema.safeParse({ body: { after: address, limit: 10 } }).success).to.equal(true);
    expect(citedRecordsSchema.safeParse({ body: { after: '' } }).success).to.equal(false);
    expect(citedRecordsSchema.safeParse({ body: { source: 'journalIndex' } }).success).to.equal(true);
    expect(citedRecordsSchema.safeParse({ body: { source: 'graph' } }).success).to.equal(false);
  });

  describe('the internal routes', () => {
    afterEach(() => {
      sinon.restore();
      setConversationRepository();
      setSemanticSearchRepository();
    });

    it("redact the token's org's records and answer what changed", async () => {
      // The repository runs the hook between clearing the rows and marking the citations.
      const redact = sinon.stub().callsFake(async (_o: string, _ids: string[], opts?: { beforeMarking?: () => Promise<void> }) => {
        await opts?.beforeMarking?.();
        return { citations: 2, messages: 3 };
      });
      setConversationRepository({ redactRecordText: redact } as never);
      const drop = sinon.stub().resolves(1);
      setSemanticSearchRepository({ dropRecords: drop } as never);
      const res = response();
      const next = sinon.stub();
      await redactRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, res, next);
      expect(next.called).to.equal(false);
      expect(redact.calledOnce).to.equal(true);
      expect(redact.firstCall.args.slice(0, 2)).to.deep.equal(['o1', ['r1']]);
      // Saved searches before the citations (an unredacted citation is how the sweep finds a failed call's searches) and
      // again after (a search saved while it ran has its hits among the citations it marked).
      expect(drop.callCount).to.equal(2);
      expect(drop.alwaysCalledWithExactly('o1', ['r1'])).to.equal(true);
      expect(drop.firstCall.calledBefore(redact.firstCall)).to.equal(true);
      // The second drop is the hook: inside the redaction, before the citations are marked.
      expect(drop.secondCall.calledAfter(redact.firstCall)).to.equal(true);
      expect(res.json.calledWith({ citations: 2, messages: 3, searches: 2, journalEvents: 0 })).to.equal(true);
    });

    it('redact the journal first, so a journal that fails leaves the citations the sweep finds it by', async () => {
      const redact = sinon.stub().resolves({ citations: 2, messages: 3 });
      setConversationRepository({ redactRecordText: redact } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      const journal = { redact: sinon.stub().resolves({ events: 4 }), recordIds: sinon.stub(), indexOlderStreams: sinon.stub() };
      const res = response();
      await redactRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, res, sinon.stub());
      expect(journal.redact.calledOnceWithExactly('o1', ['r1'])).to.equal(true);
      expect(journal.redact.calledBefore(redact)).to.equal(true);
      expect(res.json.calledWith({ citations: 2, messages: 3, searches: 0, journalEvents: 4 })).to.equal(true);

      const failed = sinon.stub();
      journal.redact.rejects(new Error('journal down'));
      await redactRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, response(), failed);
      expect((failed.firstCall.args[0] as Error).message).to.equal('journal down');
      expect(redact.calledOnce).to.equal(true);
    });

    it("list the records the token's org's journal names, and index its older streams a batch at a time", async () => {
      const journal = {
        redact: sinon.stub(),
        recordIds: sinon.stub().resolves({ recordIds: ['r2'], next: 'r2' }),
        indexOlderStreams: sinon.stub(),
      };
      journal.indexOlderStreams.onFirstCall().resolves({ recordIds: ['r3'], more: true });
      journal.indexOlderStreams.onSecondCall().resolves({ recordIds: [], more: false });
      const res = response();
      await citedRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { source: 'journal', after: 'r1', limit: 10 } } as any, res, sinon.stub());
      expect(journal.recordIds.calledOnceWithExactly('o1', 'r1', 10)).to.equal(true);
      expect(res.json.calledWith({ recordIds: ['r2'], next: 'r2' })).to.equal(true);
      const indexed = response();
      await citedRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { source: 'journalIndex', limit: 1000 } } as any, indexed, sinon.stub());
      expect(journal.indexOlderStreams.firstCall.args).to.deep.equal(['o1', 50]);
      expect(indexed.json.calledWith({ recordIds: ['r3'], next: 'more' })).to.equal(true);
      const done = response();
      await citedRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { source: 'journalIndex', after: 'more' } } as any, done, sinon.stub());
      expect(done.json.calledWith({ recordIds: [], next: null })).to.equal(true);
    });

    it('answer an empty journal page where no harness is composed', async () => {
      for (const source of ['journal', 'journalIndex']) {
        const res = response();
        await citedRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: { source } } as any, res, sinon.stub());
        expect(res.json.calledWith({ recordIds: [], next: null })).to.equal(true);
      }
    });

    it("list a page of the token's org's cited records, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listCitedRecordIds: list } as never);
      const res = response();
      await citedRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: {} } as any, res, sinon.stub());
      expect(list.calledOnceWithExactly('o1', null, 5000)).to.equal(true);
      await citedRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: { after: 'r1', limit: 10, source: 'citations' } } as any, response(), sinon.stub());
      expect(list.secondCall.args).to.deep.equal(['o1', 'r1', 10]);
      expect(res.json.calledWith({ recordIds: ['r1'], next: null })).to.equal(true);
    });

    it("list a page of the records the token's org's answers read, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listReadRecordIds: list } as never);
      const res = response();
      await readRecordsInternal({ tokenPayload: { orgId: 'o1' }, body: {} } as any, res, sinon.stub());
      expect(list.calledOnceWithExactly('o1', null, 500)).to.equal(true);
      expect(res.json.calledWith({ recordIds: ['r1'], next: null })).to.equal(true);
      const refused = sinon.stub();
      await readRecordsInternal({ tokenPayload: {}, body: {} } as any, response(), refused);
      expect(refused.calledOnce).to.equal(true);
    });

    it("answer which of the token's org's records a redaction already removed", async () => {
      const redacted = sinon.stub().resolves(['r1']);
      setConversationRepository({ listRedactedRecordIds: redacted } as never);
      const res = response();
      await redactedRecordsInternal({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1', 'r2'] } } as any, res, sinon.stub());
      expect(redacted.calledOnceWithExactly('o1', ['r1', 'r2'])).to.equal(true);
      expect(res.json.calledWith({ redacted: ['r1'] })).to.equal(true);
    });

    it('refuse a token without an org, and pass a store failure on', async () => {
      const redact = sinon.stub().rejects(new Error('store down'));
      const list = sinon.stub().rejects(new Error('store down'));
      setConversationRepository({ redactRecordText: redact, listCitedRecordIds: list, listRedactedRecordIds: list } as never);
      for (const handler of [redactRecordsInternal(), citedRecordsInternal(), redactedRecordsInternal]) {
        const refused = sinon.stub();
        await handler({ tokenPayload: {}, body: { recordIds: ['r1'] } } as any, response(), refused);
        expect(refused.calledOnce).to.equal(true);
        const failed = sinon.stub();
        await handler({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, response(), failed);
        expect((failed.firstCall.args[0] as Error).message).to.equal('store down');
      }
      expect(redact.calledOnce && list.calledTwice).to.equal(true);
    });
  });
});
