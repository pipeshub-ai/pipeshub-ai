import { expect } from 'chai';
import sinon from 'sinon';
import type { NextFunction } from 'express';
import {
  goneRecordsOf,
  mentionsAny,
  namesGraphRecord,
  partsWithoutToolResults,
  redactionExpiredApprovals,
  uniqueApprovals,
  readRecordIds,
  redactableRecordIds,
  redactedCitationMetadata,
  rowWithoutRecords,
  toolsWithoutResults,
  withoutRemovedNotes,
} from '../../../src/libs/repositories/conversation/record-redaction';
import {
  labelContentHash,
  labelStateOf,
} from '../../../src/modules/enterprise_search/services/conversation/privacy/label';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { setSemanticSearchRepository } from '../../../src/libs/repositories/semantic-search';
import {
  citedRecordsInternal,
  readRecordsInternal,
  redactRecordsInternal,
  redactedRecordsInternal,
  finishRecordsInternal,
  unfinishedRecordsInternal,
  withdrawRecordsInternal,
  admittedHistoryCheck,
  redactRecordsEverywhere,
} from '../../../src/modules/enterprise_search/controller/es_controller';
import { citedRecordsSchema } from '../../../src/modules/enterprise_search/validators/es_validators';

/** What a deleted record leaves in the conversations of its org, and the two internal routes that act on it. */

/** A route's `next`: a stub the test reads, typed as Express passes it. */
const nextStub = (): sinon.SinonStub & NextFunction =>
  sinon.stub() as sinon.SinonStub & NextFunction;

const response = (): any => {
  const res: any = { status: sinon.stub(), json: sinon.stub() };
  res.status.returns(res);
  return res;
};

describe('conversation record redaction', () => {
  describe('a redacted citation', () => {
    it('keeps its record id and place and none of the text read from the record', () => {
      const metadata = {
        orgId: 'o',
        recordId: 'r',
        mimeType: 'application/pdf',
        origin: 'UPLOAD',
        extension: 'pdf',
        connector: 'KB',
        connectorId: 'kb1',
        recordType: 'FILE',
        sourceKind: 'indexed',
        blockNum: [3],
        pageNum: [1],
        recordVersion: 2,
        recordName: 'salaries.pdf',
        blockText: 'Carol earns 185k',
        sheetName: 'Pay',
        topics: ['pay'],
        categories: 'HR',
        subcategoryLevel1: 'x',
        departments: ['HR'],
        webUrl: 'https://x/salaries',
        externalRecordId: 'e1',
        bounding_box: [{ x: 1, y: 2 }],
        previewRenderable: true,
        hideWeburl: false,
        connectorInstanceName: 'HR drive',
      };
      expect(redactedCitationMetadata(metadata)).to.deep.equal({
        orgId: 'o',
        recordId: 'r',
        mimeType: 'application/pdf',
        origin: 'UPLOAD',
        extension: 'pdf',
        connector: 'KB',
        connectorId: 'kb1',
        recordType: 'FILE',
        sourceKind: 'indexed',
        blockNum: [3],
        pageNum: [1],
        recordVersion: 2,
        recordName: '',
        previewRenderable: false,
        hideWeburl: true,
        recordDeleted: true,
      });
      expect(redactedCitationMetadata(undefined)).to.deep.equal({
        recordName: '',
        previewRenderable: false,
        hideWeburl: true,
        recordDeleted: true,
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
        {
          type: 'tool_call',
          toolName: 'search',
          args: '{"q":"pay"}',
          resultPreview: 'p',
          resultSummary: 's',
          resultView: { rows: [] },
        },
        {
          type: 'sub_agent',
          runId: 'r',
          parts: [
            { type: 'tool_call', toolName: 'fetch_record', resultPreview: 'p' },
            { type: 'text', content: 'inner' },
          ],
        },
        'not a part',
      ];
      expect(partsWithoutToolResults(parts)).to.deep.equal([
        { type: 'text', content: 'prose' },
        { type: 'tool_call', toolName: 'search', args: '{"q":"pay"}' },
        {
          type: 'sub_agent',
          runId: 'r',
          parts: [
            { type: 'tool_call', toolName: 'fetch_record' },
            { type: 'text', content: 'inner' },
          ],
        },
        'not a part',
      ]);
    });

    it('is left alone when it holds no tool result', () => {
      expect(
        partsWithoutToolResults([
          { type: 'text', content: 'x' },
          { type: 'sub_agent', parts: [{ type: 'text' }] },
        ]),
      ).to.equal(null);
      expect(partsWithoutToolResults(undefined)).to.equal(null);
      expect(partsWithoutToolResults([])).to.equal(null);
    });
  });

  it("reads the record ids of the answers' sourcesRead once each, leaving out live items", () => {
    expect(
      readRecordIds([
        ['a', 'b'],
        ['b', 'live:drive:1', ''],
        undefined,
        'x',
        [7],
      ]),
    ).to.deep.equal(['a', 'b']);
  });

  it('takes each record id once, and only a non-empty string of a sane length', () => {
    expect(
      redactableRecordIds(['a', 'a', '', 7, null, 'x'.repeat(129), 'b']),
    ).to.deep.equal(['a', 'b']);
  });

  it('a sweep asks the graph only about citations of records: not a web page, a repository file or a live item', () => {
    expect(namesGraphRecord('vectordb|document', { recordId: 'r' })).to.equal(
      true,
    );
    expect(namesGraphRecord('web|search', { recordId: 'r' })).to.equal(false);
    expect(
      namesGraphRecord('vectordb|document', {
        recordId: 'r',
        origin: 'WEB_SEARCH',
      }),
    ).to.equal(false);
    expect(
      namesGraphRecord('vectordb|document', {
        recordId: 'r',
        origin: 'REPOSITORY',
      }),
    ).to.equal(false);
    expect(
      namesGraphRecord('vectordb|document', {
        recordId: 'r',
        sourceKind: 'live',
      }),
    ).to.equal(false);
    expect(
      namesGraphRecord('vectordb|document', { recordId: 'live:drive:1' }),
    ).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: '' })).to.equal(
      false,
    );
    expect(namesGraphRecord('vectordb|document', null)).to.equal(false);
    // A chat citation names a conversation, never a graph record: the deletion sweep must not wipe it (MEM-V2-CIT-1a).
    expect(namesGraphRecord('vectordb|document', { recordId: 'chat-1', sourceKind: 'chat' })).to.equal(false);
    expect(namesGraphRecord('vectordb|document', { recordId: 'chat-1', sourceKind: ' Chat ' })).to.equal(false);
  });

  it("the sweep's cursor may be any stored record id, a web citation's long address included", () => {
    const address = `https://example.test/${'a'.repeat(10_000)}`;
    expect(
      citedRecordsSchema.safeParse({ body: { after: address, limit: 10 } })
        .success,
    ).to.equal(true);
    expect(
      citedRecordsSchema.safeParse({ body: { after: '' } }).success,
    ).to.equal(false);
    expect(
      citedRecordsSchema.safeParse({ body: { source: 'journalIndex' } })
        .success,
    ).to.equal(true);
    expect(
      citedRecordsSchema.safeParse({ body: { source: 'graph' } }).success,
    ).to.equal(false);
  });

  describe('a row that cites or read a deleted record', () => {
    const gone = goneRecordsOf(new Set(['gone']), [
      {
        id: 'c-gone',
        metadata: {
          recordId: 'gone',
          recordName: 'salaries.pdf',
          webUrl: 'https://x/salaries',
        },
      },
    ]);
    const answer = (over: Record<string, unknown> = {}) => ({
      messageType: 'bot_response',
      content: 'Carol earns 185k [1]. Q3 grew [2].',
      citations: [{ citationId: 'c-gone' }, { citationId: 'c-kept' }],
      sourcesRead: { recordIds: ['gone', 'kept'] },
      parts: [
        { type: 'reasoning', content: 'Carol is paid most' },
        {
          type: 'tool_call',
          toolName: 'search',
          args: '{"q":"Carol pay"}',
          argsSummary: 'Carol pay',
          step: { query: 'Carol' },
          resultPreview: 'Carol 185k',
        },
        {
          type: 'sub_agent',
          content: 'looked at salaries',
          parts: [{ type: 'text', content: 'Carol earns 185k [1].' }],
        },
        {
          type: 'engine_task',
          content: 'read salaries',
          frames: [{ line: 'Carol' }],
        },
        {
          type: 'text',
          content: 'Carol earns 185k [1]. Q3 grew [2].',
          isFinal: true,
        },
      ],
      reasoning: [{ content: 'Carol is paid most' }],
      followUpQuestions: [{ question: "What is Carol's bonus?" }],
      referenceData: [
        { name: 'salaries.pdf', webUrl: 'https://x/salaries' },
        { name: 'Q3', id: 'kept' },
        { id: 'gone', name: 'other' },
      ],
      ...over,
    });

    it('is removed whole, though it used a kept source too: text, steps, reasoning, follow-ups, sources and references', () => {
      const change = rowWithoutRecords(answer(), gone, true)!;
      expect(change.content).to.equal('');
      const parts = change.parts as Array<Record<string, any>>;
      expect(parts[0]).to.deep.equal({ type: 'reasoning', content: '' });
      expect(parts[1]).to.deep.equal({ type: 'tool_call', toolName: 'search' });
      expect(parts[2]).to.deep.equal({
        type: 'sub_agent',
        content: '',
        parts: [{ type: 'text', content: '' }],
      });
      expect(parts[3]).to.deep.equal({ type: 'engine_task', content: '' });
      expect(parts[4]).to.deep.equal({
        type: 'text',
        content: '',
        isFinal: true,
      });
      expect(change.reasoning).to.deep.equal([]);
      expect(change.followUpQuestions).to.deep.equal([]);
      expect(change.referenceData).to.deep.equal([]);
      // Only the link to the deleted record's own citation (ids only) stays: later passes find the row by it.
      expect(change.citations).to.deep.equal([{ citationId: 'c-gone' }]);
      expect(change.sourceRemoved).to.equal(true);
    });

    describe('a dashboard it suggested', () => {
      const definition = { title: 'What Carol earns', tiles: [{ title: 'Carol' }] };
      const parts = () => [
        { type: 'tool_call', toolName: 'dashboards__propose', status: 'completed', args: JSON.stringify({ definition }), argsSummary: 'What Carol earns' },
        { type: 'text', content: 'Here it is.', isFinal: true },
        { type: 'dashboard_proposal', proposalId: 'dpr_1', dashboardId: 'dsh_1', baseVersion: 3, definition },
      ];
      const redacted = [
        { type: 'tool_call', toolName: 'dashboards__propose', status: 'completed' },
        { type: 'dashboard_proposal', proposalId: 'dpr_1', dashboardId: 'dsh_1', baseVersion: 3, definition: {} },
      ];
      const kept = (change: ReturnType<typeof rowWithoutRecords>) =>
        (change?.parts as Array<{ type: string }>).filter((part) => part.type !== 'text');

      it('keeps no word once a record its run read is deleted: whether it cited it, named it in its words, failed or was stopped', () => {
        for (const over of [{}, { citations: [] }, { messageType: 'error' }, { status: 'stopped' }]) {
          const change = rowWithoutRecords(answer({ ...over, parts: parts() }), gone, true);
          expect(kept(change), JSON.stringify(over)).to.deep.equal(redacted);
          expect(JSON.stringify(change)).to.not.include('Carol');
        }
      });

      it('nor where its row says nothing of what its run read, as a sub-agent keeps none', () => {
        const row = answer({ citations: [], referenceData: [], reasoning: [], sourcesRead: undefined, parts: [{ type: 'sub_agent', parts: parts() }] });
        const change = rowWithoutRecords(row, gone, false);
        expect((change?.parts as Array<{ parts: unknown[] }>)[0]!.parts.filter((part) => (part as { type: string }).type !== 'text')).to.deep.equal(redacted);
      });

      it('stays when its run read none of the deleted records, and once redacted it is not written again', () => {
        const row = { messageType: 'bot_response', content: 'x', sourcesRead: { recordIds: ['kept'] }, parts: parts() };
        expect(rowWithoutRecords(row, gone, false)).to.equal(null);
        const once = rowWithoutRecords({ ...row, sourcesRead: { recordIds: ['gone'] } }, gone, true)!;
        expect(rowWithoutRecords({ ...row, sourcesRead: { recordIds: ['gone'] }, ...once } as never, gone, true)).to.equal(null);
      });
    });

    it('a failure keeps its own words and the messages sent, and loses the answers given before it', () => {
      const parts = [
        { type: 'text', content: 'Carol earns 185k.' },
        { type: 'user_input', content: 'And Bob?' },
        { type: 'text', content: 'This run took too long.', isFinal: true },
      ];
      const failure = answer({
        messageType: 'error',
        content: 'This run took too long.',
        citations: [],
        parts,
      });
      const change = rowWithoutRecords(failure, gone, true)!;
      expect(change.parts).to.deep.equal([
        { type: 'text', content: '' },
        parts[1],
        parts[2],
      ]);
      expect(change).to.not.have.property('content');
      const citing = { ...failure, citations: [{ citationId: 'c-gone' }] };
      expect(rowWithoutRecords(citing, gone, false)!.parts).to.deep.equal(
        change.parts,
      );
      expect(rowWithoutRecords(failure, gone, false) ?? {}).to.not.have.property(
        'parts',
      );
    });

    it('a failure that cannot say what it read loses its earlier answers only when a reference is the record', () => {
      const failure = (id: string) =>
        answer({
          messageType: 'error',
          content: 'This run took too long.',
          sourcesRead: undefined,
          citations: [],
          referenceData: [{ id, name: 'Pay' }],
          parts: [
            { type: 'text', content: 'Carol earns 185k.', keptAnswer: true },
            { type: 'text', content: 'This run took too long.', isFinal: true },
          ],
        });
      const change = rowWithoutRecords(failure('gone'), gone, false)!;
      expect(change).to.not.have.property('content');
      expect(change.parts).to.deep.equal([
        { type: 'text', content: '', keptAnswer: true },
        { type: 'text', content: 'This run took too long.', isFinal: true },
      ]);
      expect(rowWithoutRecords(failure('kept'), gone, false) ?? {}).to.not.have.any.keys(
        'content',
        'parts',
      );
    });

    it('is removed whole when it only cites the record, or only read it', () => {
      const cited = rowWithoutRecords(
        answer({ sourcesRead: { recordIds: ['kept'] } }),
        gone,
        false,
      )!;
      expect(cited).to.deep.include({
        content: '',
        reasoning: [],
        followUpQuestions: [],
        referenceData: [],
        sourceRemoved: true,
      });
      expect((cited.parts as Array<Record<string, any>>)[4]).to.include({
        content: '',
      });
      const read = rowWithoutRecords(
        answer({ citations: [{ citationId: 'c-kept' }] }),
        gone,
        true,
      )!;
      expect(read).to.deep.include({
        content: '',
        citations: [],
        sourceRemoved: true,
      });
    });

    it('keeps its text when it cannot say what it read and cites none of them: only its tool results, reasoning and references to them go', () => {
      const unread = answer({
        sourcesRead: undefined,
        citations: [{ citationId: 'c-kept' }],
        referenceData: [
          { name: 'salaries.pdf', webUrl: 'https://x/salaries' },
          { name: 'Q3', id: 'kept' },
        ],
      });
      const change = rowWithoutRecords(unread, gone, false)!;
      expect(Object.keys(change).sort()).to.deep.equal([
        'parts',
        'reasoning',
        'referenceData',
      ]);
      expect(change.reasoning).to.deep.equal([]);
      const parts = change.parts as Array<Record<string, any>>;
      expect(parts[0]).to.deep.equal({ type: 'reasoning', content: '' });
      expect(parts[1]).to.not.have.property('resultPreview');
      expect(parts[1]).to.include({ args: '{"q":"Carol pay"}' });
      expect(parts[4]).to.deep.equal(unread.parts[4]);
      expect(change.referenceData).to.deep.equal([{ name: 'Q3', id: 'kept' }]);
      expect(rowWithoutRecords({ ...unread, ...change }, gone, false)).to.equal(
        null,
      );
    });

    it("an engine's lines lose what its tools and commands gave back, and keep the rest", () => {
      const line = (kind: string, text: string, data: object) => ({ tool: 'code_task', taskId: 't', kind, text, data });
      const frames = [
        line('tool', 'search', { callId: 'c1', args: '{"q":"Q3"}' }),
        line('tool_result', 'search', { callId: 'c1', status: 'completed', result: 'Carol 185k', resultSummary: 's', resultView: {}, truncated: false }),
        line('command', 'cat pay.txt', { callId: 'c2' }),
        line('output', 'Carol 185k', { callId: 'c2', stream: 'stdout' }),
        line('command_done', '', { callId: 'c2', exitCode: 0 }),
      ];
      const parts = [
        { type: 'engine_task', content: 'Looked at Q3', frames },
        { type: 'sub_agent', parts: [{ type: 'engine_task', frames }] },
        { type: 'text', content: 'Q3 grew 12%.', isFinal: true },
      ];
      const unread = answer({ sourcesRead: undefined, citations: [], referenceData: [], parts });
      const change = rowWithoutRecords(unread, gone, false)!;
      const [first, nested, text] = change.parts as Array<Record<string, any>>;
      const kept = [
        frames[0],
        line('tool_result', 'search', { callId: 'c1', status: 'completed', truncated: false }),
        frames[2],
        line('output', '', { callId: 'c2', stream: 'stdout' }),
        frames[4],
      ];
      expect(first).to.deep.equal({ ...parts[0], frames: kept });
      expect(nested!.parts[0].frames).to.deep.equal(kept);
      // A copy of the answer loses the same.
      expect(partsWithoutToolResults(parts)).to.deep.equal(change.parts);
      expect(partsWithoutToolResults(change.parts)).to.equal(null);
      expect(text).to.deep.equal(parts[2]);
      expect(change).to.not.have.property('content');
      expect(rowWithoutRecords({ ...unread, ...change }, gone, false)).to.equal(null);
    });

    it('a failure that cannot say what it read loses its reasoning, and keeps its words', () => {
      const failure = answer({
        messageType: 'error', content: 'This run took too long.', sourcesRead: undefined, citations: [], referenceData: [],
        reasoning: [{ content: 'Carol earns 185k' }],
        parts: [{ type: 'reasoning', content: 'Carol earns 185k' }, { type: 'text', content: 'This run took too long.', isFinal: true }],
      });
      const change = rowWithoutRecords(failure, gone, false)!;
      expect(change).to.deep.equal({
        reasoning: [],
        parts: [{ type: 'reasoning', content: '' }, { type: 'text', content: 'This run took too long.', isFinal: true }],
      });
    });

    it('is removed whole when it cannot say what it read and a reference is the record, by id', () => {
      const unread = answer({ sourcesRead: undefined, citations: [] });
      for (const ref of [{ id: 'gone' }, { metadata: { recordId: 'gone' } }]) {
        const change = rowWithoutRecords(
          { ...unread, referenceData: [ref] },
          gone,
          false,
        );
        expect(change).to.deep.include({ content: '', sourceRemoved: true });
      }
    });

    it('keeps no file names in its notes, on the row or on its final text part; one that used no deleted record keeps them', () => {
      const notes = {
        notFound: {
          subject: 'salaries.pdf',
          hits: 0,
          line: 'I found nothing on salaries.pdf.',
          near: ['bonus.pdf'],
        },
        limits: {
          items: [{ file: 'salaries.pdf' }],
          line: 'I could not open salaries.pdf.',
        },
      };
      const noted = answer({
        ...notes,
        parts: [{ type: 'text', content: '', isFinal: true, ...notes }],
      });
      const change = rowWithoutRecords(noted, gone, true)!;
      expect(change).to.include({ notFound: null, limits: null });
      expect(change.parts).to.deep.equal([
        { type: 'text', content: '', isFinal: true },
      ]);
      expect(
        rowWithoutRecords(
          { ...noted, citations: [], sourcesRead: { recordIds: ['kept'] } },
          gone,
          false,
        ),
      ).to.not.have.any.keys('notFound', 'limits', 'parts');
      // Emptied before its notes went too: a read gives none, and leaves any other row as it is.
      const read = withoutRemovedNotes({ ...noted, sourceRemoved: true });
      expect(read).to.not.have.any.keys('notFound', 'limits');
      expect(read.parts).to.deep.equal([
        { type: 'text', content: '', isFinal: true },
      ]);
      expect(withoutRemovedNotes(noted)).to.equal(noted);
      // It cannot say what it read: its words stay, its notes may name the record.
      const unread = rowWithoutRecords(
        {
          ...noted,
          citations: [],
          referenceData: [],
          sourcesRead: undefined,
          parts: [
            { type: 'text', content: 'Q3 grew 12%.', isFinal: true, ...notes },
          ],
        },
        gone,
        false,
      )!;
      expect(unread).to.include({ notFound: null, limits: null });
      expect(unread).to.not.have.any.keys('content', 'sourceRemoved');
      expect(unread.parts).to.deep.equal([
        { type: 'text', content: 'Q3 grew 12%.', isFinal: true },
      ]);
    });

    it('changes nothing a second time', () => {
      const once = rowWithoutRecords(answer(), gone, true)!;
      expect(rowWithoutRecords({ ...answer(), ...once }, gone, true)).to.equal(
        null,
      );
    });

    it("leaves a question's words alone, and an answer that neither cites nor read the record", () => {
      const question = {
        messageType: 'user_query',
        content: 'What does Carol earn?',
        citations: [{ citationId: 'c-gone' }],
      };
      expect(rowWithoutRecords(question, gone, true)).to.equal(null);
      expect(
        rowWithoutRecords(
          answer({
            citations: [{ citationId: 'c-kept' }],
            sourcesRead: { recordIds: ['kept'] },
            parts: [{ type: 'text', content: 'Q3 grew [2].' }],
            referenceData: [{ name: 'Q3', id: 'kept' }],
          }),
          gone,
          false,
        ),
      ).to.equal(null);
    });

    it('expires an approval a reading answer still asks, and reports it on every pass until its store refuses it', () => {
      const card = {
        type: 'approval',
        status: 'pending',
        interactionId: 'i1',
        runId: 'r1',
        args: '{"q":"Carol"}',
      };
      const classic = {
        type: 'tool_call',
        status: 'awaiting_approval',
        approval: { approvalId: 'a1', arguments: { q: 'Carol' } },
      };
      const done = { type: 'approval', status: 'expired', interactionId: 'i0' };
      const change = rowWithoutRecords(
        answer({ parts: [card, classic, done] }),
        gone,
        true,
      )!;
      const parts = change.parts as Array<Record<string, unknown>>;
      expect(parts[0])
        .to.include({ status: 'expired', expiredBy: 'redaction' })
        .and.not.have.property('args');
      expect(parts[1]).to.include({
        status: 'blocked',
        approvalAnswer: 'expired',
        expiredBy: 'redaction',
      });
      expect(redactionExpiredApprovals(change.parts)).to.deep.equal([
        { interactionId: 'i1', runId: 'r1' },
        { approvalId: 'a1' },
      ]);
      // The next pass changes nothing, and still says which approvals the redaction expired; an expiry by deadline is not one.
      expect(
        rowWithoutRecords({ ...answer(), parts: change.parts }, gone, true)
          ?.parts,
      ).to.equal(undefined);
      expect(
        uniqueApprovals([
          ...redactionExpiredApprovals(change.parts),
          { approvalId: 'a1' },
        ]),
      ).to.have.length(2);
    });

    it('restamps a label that described the text, and never one that no longer did', () => {
      const row = answer();
      const label = {
        v: 5,
        ver: 'v1',
        contentHash: labelContentHash(row.content, row.parts),
        parents: [],
        complete: true,
        tagset: 1,
        pub: false,
        direct: {
          records: ['gone', 'kept'],
          vrids: [],
          nodes: [],
          saVrids: [],
          personal: [],
          agents: [],
          chat: [],
          projects: [],
          marks: [],
        },
      };
      const fresh = { ...row, labelVer: 'v1', provenance: label };
      expect(labelStateOf(fresh)).to.equal('ok');
      const change = rowWithoutRecords(fresh, gone, true)!;
      expect(
        (change.provenance as { contentHash: string }).contentHash,
      ).to.equal(labelContentHash(change.content as string, change.parts));
      expect(labelStateOf({ ...fresh, ...change })).to.equal('ok');
      const stale = {
        ...fresh,
        provenance: { ...fresh.provenance, contentHash: 'other' },
      };
      expect(rowWithoutRecords(stale, gone, true)!.provenance).to.equal(
        undefined,
      );
    });

    it("clears a card's results and says whether a stored value names a record", () => {
      expect(
        toolsWithoutResults([
          { toolName: 'x', toolResult: { id: 'gone' } },
          { toolName: 'y' },
        ]),
      ).to.deep.equal([{ toolName: 'x' }, { toolName: 'y' }]);
      expect(toolsWithoutResults([{ toolName: 'y' }])).to.equal(null);
      expect(
        mentionsAny([{ toolResult: { recordId: 'gone' } }], new Set(['gone'])),
      ).to.equal(true);
      expect(
        mentionsAny([{ toolResult: { recordId: 'kept' } }], new Set(['gone'])),
      ).to.equal(false);
    });
  });

  describe('the internal routes', () => {
    afterEach(() => {
      sinon.restore();
      setConversationRepository();
      setSemanticSearchRepository();
    });

    it("redact the token's org's records and answer what changed", async () => {
      // The repository runs the hook between clearing the rows and marking the citations.
      const redact = sinon
        .stub()
        .callsFake(
          async (
            _o: string,
            _ids: string[],
            opts?: { beforeMarking?: () => Promise<void> },
          ) => {
            await opts?.beforeMarking?.();
            return { citations: 2, messages: 3 };
          },
        );
      const finish = sinon.stub().resolves();
      const requested = sinon.stub().resolves();
      setConversationRepository({
        requestRedaction: requested,
        redactRecordText: redact,
        finishRedaction: finish,
      } as never);
      const drop = sinon.stub().resolves(1);
      setSemanticSearchRepository({ dropRecords: drop } as never);
      const res = response();
      const next = sinon.stub();
      await redactRecordsInternal()(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        res,
        next,
      );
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
      expect(
        res.json.calledWith({
          citations: 2,
          messages: 3,
          searches: 2,
          journalEvents: 0,
        }),
      ).to.equal(true);
      // Finished once every step ran, so the sweep does not run it again: for this call's request only.
      const request = (redact.firstCall.args[2] as { request?: string })
        .request;
      expect(typeof request).to.equal('string');
      // The text pass gets the request recorded first, so the store leaves a later caller's request on the record.
      expect(
        requested.calledOnceWithExactly('o1', ['r1'], request) &&
          requested.calledBefore(redact),
      ).to.equal(true);
      expect(
        finish.calledOnceWithExactly('o1', ['r1'], request) &&
          finish.calledAfter(redact),
      ).to.equal(true);
    });

    it("keep the journal's refs until the run histories, approvals and artifacts used them", async () => {
      const order: string[] = [];
      const forget = sinon.stub().callsFake(async () => {
        order.push('forget');
      });
      const journal = { redact: sinon.stub().resolves({ events: 4, forget }) };
      const redact = sinon
        .stub()
        .callsFake(
          async (
            _o: string,
            _ids: string[],
            opts?: { beforeMarking?: () => Promise<void> },
          ) => {
            await opts?.beforeMarking?.();
            return { citations: 1, messages: 1 };
          },
        );
      setConversationRepository({
        requestRedaction: sinon.stub().resolves(),
        redactRecordText: redact,
        finishRedaction: sinon.stub().resolves(),
      } as never);
      setSemanticSearchRepository({
        dropRecords: sinon.stub().resolves(0),
      } as never);
      const runHistory = {
        redact: sinon.stub().callsFake(async () => {
          order.push('history');
          return { runIds: ['run-1'] };
        }),
      };
      const approvals = {
        expire: sinon.stub().callsFake(async () => {
          order.push('approvals');
        }),
      };
      const res = response();
      await redactRecordsInternal(
        journal as never,
        runHistory as never,
        approvals as never,
      )(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        res,
        nextStub(),
      );
      expect(journal.redact.firstCall.args[2]).to.deep.equal({
        keepRefs: true,
      });
      expect(order).to.deep.equal(['history', 'approvals', 'forget']);
      expect(res.json.firstCall.args[0]).to.include({ journalEvents: 4 });
    });

    it('leave the records unfinished while saved calls of cards it expired wait to be settled, and answer its request', async () => {
      const redact = sinon.stub().resolves({
        citations: 1,
        messages: 1,
        approvals: [{ approvalId: 'a1' }, { interactionId: 'i2', runId: 'r' }],
      });
      const finish = sinon.stub().resolves();
      setConversationRepository({
        requestRedaction: sinon.stub().resolves(),
        redactRecordText: redact,
        finishRedaction: finish,
      } as never);
      setSemanticSearchRepository({
        dropRecords: sinon.stub().resolves(0),
      } as never);
      const res = response();
      await redactRecordsInternal()(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        res,
        nextStub(),
      );
      expect(finish.called).to.equal(false);
      const request = (redact.firstCall.args[2] as { request?: string })
        .request;
      expect(res.json.firstCall.args[0]).to.include({ finish: request });
      // The caller settles them, then finishes the records for that request.
      const done = response();
      await finishRecordsInternal(
        {
          tokenPayload: { orgId: 'o1' },
          body: { recordIds: ['r1'], request },
        } as any,
        done,
        nextStub(),
      );
      expect(finish.calledOnceWithExactly('o1', ['r1'], request)).to.equal(
        true,
      );
      expect(done.json.calledWith({ finished: 1 })).to.equal(true);
    });

    it('leave the records unfinished when a step fails, so the sweep runs them again', async () => {
      const redact = sinon
        .stub()
        .callsFake(
          async (
            _o: string,
            _ids: string[],
            opts?: { beforeMarking?: () => Promise<void> },
          ) => {
            await opts?.beforeMarking?.();
            return { citations: 1, messages: 1 };
          },
        );
      const finish = sinon.stub().resolves();
      setConversationRepository({
        requestRedaction: sinon.stub().resolves(),
        redactRecordText: redact,
        finishRedaction: finish,
      } as never);
      setSemanticSearchRepository({
        dropRecords: sinon.stub().resolves(0),
      } as never);
      const runHistory = {
        redact: sinon.stub().rejects(new Error('history store down')),
      };
      const failed = sinon.stub();
      await redactRecordsInternal(undefined, runHistory)(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        response(),
        failed,
      );
      expect((failed.firstCall.args[0] as Error).message).to.equal(
        'history store down',
      );
      expect(finish.called).to.equal(false);
    });

    it('tombstone the artifacts inside the redaction, with the runs that read the records, even with no harness; a failure leaves the citations unmarked', async () => {
      const marked = sinon.stub();
      const redact = sinon
        .stub()
        .callsFake(
          async (
            _o: string,
            _ids: string[],
            opts?: { beforeMarking?: () => Promise<void> },
          ) => {
            await opts?.beforeMarking?.();
            marked();
            return { citations: 1, messages: 1 };
          },
        );
      const finish = sinon.stub().resolves();
      setConversationRepository({
        requestRedaction: sinon.stub().resolves(),
        redactRecordText: redact,
        finishRedaction: finish,
      } as never);
      setSemanticSearchRepository({
        dropRecords: sinon.stub().resolves(0),
      } as never);
      const runHistory = {
        redact: sinon
          .stub()
          .resolves({ runs: 1, memories: 0, runIds: ['run-1'] }),
      };
      const artifacts = {
        redactRecords: sinon.stub().resolves({ artifacts: 2 }),
      };
      await redactRecordsInternal(
        undefined,
        runHistory,
        undefined,
        artifacts,
      )(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        response(),
        nextStub(),
      );
      expect(
        artifacts.redactRecords.calledOnceWithExactly('o1', ['r1'], ['run-1']),
      ).to.equal(true);
      expect(artifacts.redactRecords.calledBefore(marked)).to.equal(true);
      // No harness composed: the artifacts made from the record still go.
      artifacts.redactRecords.resetHistory();
      await redactRecordsInternal(
        undefined,
        undefined,
        undefined,
        artifacts,
      )(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        response(),
        nextStub(),
      );
      expect(
        artifacts.redactRecords.calledOnceWithExactly('o1', ['r1'], []),
      ).to.equal(true);

      marked.resetHistory();
      finish.resetHistory();
      artifacts.redactRecords.rejects(new Error('query service down'));
      const failed = sinon.stub();
      await redactRecordsInternal(
        undefined,
        runHistory,
        undefined,
        artifacts,
      )(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        response(),
        failed,
      );
      expect((failed.firstCall.args[0] as Error).message).to.equal(
        'query service down',
      );
      expect(marked.called || finish.called).to.equal(false);
    });

    it("list a page of the token's org's records whose redaction is unfinished, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listUnfinishedRedactions: list } as never);
      const res = response();
      await unfinishedRecordsInternal(
        { tokenPayload: { orgId: 'o1' }, body: {} } as any,
        res,
        nextStub(),
      );
      expect(list.firstCall.args).to.deep.equal([
        'o1',
        null,
        1000,
        { finished: false },
      ]);
      expect(res.json.calledWith({ recordIds: ['r1'], next: null })).to.equal(
        true,
      );
      await unfinishedRecordsInternal(
        {
          tokenPayload: { orgId: 'o1' },
          body: { after: 'r1', limit: 5, finished: true },
        } as any,
        response(),
        nextStub(),
      );
      expect(list.secondCall.args).to.deep.equal([
        'o1',
        'r1',
        5,
        { finished: true },
      ]);
      const refused = sinon.stub();
      await unfinishedRecordsInternal(
        { tokenPayload: {}, body: {} } as any,
        response(),
        refused,
      );
      expect(refused.calledOnce).to.equal(true);
    });

    it("check an admitted run's conversation only while a redaction is unfinished or finished since, then run every step for the requested records it names", async () => {
      const since = sinon.stub().resolves(false);
      const listMessages = sinon
        .stub()
        .resolves([
          { dto: { citations: [{ citationId: 'c1' }] } },
          { dto: { sourcesRead: { recordIds: ['read-gone', 'kept'] } } },
        ]);
      const redact = sinon
        .stub()
        .callsFake(
          async (
            _o: string,
            _ids: string[],
            opts?: { beforeMarking?: () => Promise<void> },
          ) => {
            await opts?.beforeMarking?.();
            return { citations: 0, messages: 1 };
          },
        );
      const finish = sinon.stub().resolves();
      const request = sinon.stub().resolves();
      const reopen = sinon
        .stub()
        .callsFake(async (_o: string, ids: string[]) => ids);
      setConversationRepository({
        redactionsSince: since,
        listMessages,
        getCitations: sinon
          .stub()
          .resolves([{ _id: 'c1', metadata: { recordId: 'cited-gone' } }]),
        listRedactedRecordIds: sinon
          .stub()
          .callsFake(async (_o: string, ids: string[]) =>
            ids.filter((id) => id.endsWith('gone')),
          ),
        requestRedaction: request,
        reopenRedactions: reopen,
        redactRecordText: redact,
        finishRedaction: finish,
      } as never);
      setSemanticSearchRepository({
        dropRecords: sinon.stub().resolves(0),
      } as never);
      const runHistory = {
        redact: sinon
          .stub()
          .resolves({ runs: 1, memories: 0, runIds: ['run-late'] }),
      };
      const check = admittedHistoryCheck({ runHistory });
      const admitted = {
        orgId: 'o1',
        sessionId: 's1',
        runId: 'run-late',
        sinceMs: 1_000_000,
      };

      await check(admitted);
      // No redaction since (with the clock margin): one flag read, no scan.
      expect(since.calledOnceWithExactly('o1', 1_000_000 - 60_000)).to.equal(
        true,
      );
      expect(listMessages.called).to.equal(false);

      since.resolves(true);
      await check(admitted);
      expect(listMessages.firstCall.args[0]).to.equal('s1');
      expect([...(redact.firstCall.args[1] as string[])].sort()).to.deep.equal([
        'cited-gone',
        'read-gone',
      ]);
      // Every step, the run histories included, and finished after.
      expect(runHistory.redact.calledOnce).to.equal(true);
      expect(finish.calledOnce).to.equal(true);
      // It reopened the requests that are still there, and made none: one taken back meanwhile stays taken back.
      const mine = reopen.firstCall.args[2] as string;
      expect(request.called).to.equal(false);
      expect(redact.firstCall.args[2]).to.include({
        request: mine,
        stillRequested: true,
      });
      expect(finish.firstCall.args[2]).to.equal(mine);

      // Every request was taken back after it was listed: no step runs.
      reopen.resolves([]);
      await check(admitted);
      expect(redact.calledOnce && runHistory.redact.calledOnce).to.equal(true);
      expect(finish.calledOnce).to.equal(true);

      since.rejects(new Error('store down'));
      let failure: unknown;
      try {
        await check(admitted);
      } catch (error) {
        failure = error;
      }
      expect((failure as Error).message).to.equal('store down');
    });

    it("record a delete's request before its journal pass, so a run admitted meanwhile sees the records of both deletes", async () => {
      const requested = new Set<string>();
      const request = async (_o: string, ids: string[]): Promise<void> => {
        for (const id of ids) requested.add(id);
      };
      const redact = sinon
        .stub()
        .callsFake(
          async (
            o: string,
            ids: string[],
            opts?: { beforeMarking?: () => Promise<void> },
          ) => {
            await request(o, ids);
            await opts?.beforeMarking?.();
            return { citations: 0, messages: 0 };
          },
        );
      setConversationRepository({
        requestRedaction: sinon.stub().callsFake(request),
        reopenRedactions: sinon
          .stub()
          .callsFake(async (_o: string, ids: string[]) =>
            ids.filter((id) => requested.has(id)),
          ),
        listRedactedRecordIds: sinon
          .stub()
          .callsFake(async (_o: string, ids: string[]) =>
            ids.filter((id) => requested.has(id)),
          ),
        redactionsSince: sinon.stub().callsFake(async () => requested.size > 0),
        // The admitted run's conversation: an answer that read both records.
        listMessages: sinon
          .stub()
          .resolves([{ dto: { sourcesRead: { recordIds: ['a', 'b'] } } }]),
        getCitations: sinon.stub().resolves([]),
        redactRecordText: redact,
        finishRedaction: sinon.stub().resolves(),
      } as never);
      setSemanticSearchRepository({
        dropRecords: sinon.stub().resolves(0),
      } as never);
      // Whether each delete's request was recorded when its journal pass ran; a's pass waits until b's delete is done.
      const seen: Record<string, boolean> = {};
      let releaseA!: () => void;
      const aWaits = new Promise<void>((resolve) => {
        releaseA = resolve;
      });
      const journal = {
        redact: sinon
          .stub()
          .callsFake(
            async (_o: string, ids: string[]) => {
              const [mine] = ids;
              seen[mine!] = requested.has(mine!);
              if (mine === 'a') await aWaits;
              return { events: 0 };
            },
          ),
        recordIds: sinon.stub(),
        indexOlderStreams: sinon.stub(),
      };

      const first = redactRecordsEverywhere('o1', ['a'], { journal });
      await new Promise((resolve) => setImmediate(resolve));
      await redactRecordsEverywhere('o1', ['b'], { journal });
      // A run admitted while a's journal pass still runs: its history is cleared of a too.
      redact.resetHistory();
      await admittedHistoryCheck({})({
        orgId: 'o1',
        sessionId: 's1',
        runId: 'run-1',
        sinceMs: Date.now(),
      });
      expect([...(redact.firstCall.args[1] as string[])].sort()).to.deep.equal([
        'a',
        'b',
      ]);
      releaseA();
      await first;

      expect(seen).to.deep.equal({ a: true, b: true });
    });

    it('redact the journal first, so a journal that fails leaves the citations the sweep finds it by', async () => {
      const redact = sinon.stub().resolves({ citations: 2, messages: 3 });
      setConversationRepository({
        requestRedaction: sinon.stub().resolves(),
        redactRecordText: redact,
        finishRedaction: sinon.stub().resolves(),
      } as never);
      setSemanticSearchRepository({
        dropRecords: sinon.stub().resolves(0),
      } as never);
      const journal = {
        redact: sinon.stub().resolves({ events: 4 }),
        recordIds: sinon.stub(),
        indexOlderStreams: sinon.stub(),
      };
      const res = response();
      await redactRecordsInternal(journal)(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        res,
        nextStub(),
      );
      expect(
        journal.redact.calledOnce && journal.redact.firstCall.args.slice(0, 2),
      ).to.deep.equal(['o1', ['r1']]);
      expect(journal.redact.calledBefore(redact)).to.equal(true);
      expect(
        res.json.calledWith({
          citations: 2,
          messages: 3,
          searches: 0,
          journalEvents: 4,
        }),
      ).to.equal(true);

      const failed = sinon.stub();
      journal.redact.rejects(new Error('journal down'));
      await redactRecordsInternal(journal)(
        { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
        response(),
        failed,
      );
      expect((failed.firstCall.args[0] as Error).message).to.equal(
        'journal down',
      );
      expect(redact.calledOnce).to.equal(true);
    });

    it("list the records the token's org's journal names, and index its older streams a batch at a time", async () => {
      const journal = {
        redact: sinon.stub(),
        recordIds: sinon.stub().resolves({ recordIds: ['r2'], next: 'r2' }),
        indexOlderStreams: sinon.stub(),
      };
      journal.indexOlderStreams
        .onFirstCall()
        .resolves({ recordIds: ['r3'], more: true });
      journal.indexOlderStreams
        .onSecondCall()
        .resolves({ recordIds: [], more: false });
      const res = response();
      await citedRecordsInternal(journal)(
        {
          tokenPayload: { orgId: 'o1' },
          body: { source: 'journal', after: 'r1', limit: 10 },
        } as any,
        res,
        nextStub(),
      );
      expect(journal.recordIds.calledOnceWithExactly('o1', 'r1', 10)).to.equal(
        true,
      );
      expect(res.json.calledWith({ recordIds: ['r2'], next: 'r2' })).to.equal(
        true,
      );
      const indexed = response();
      await citedRecordsInternal(journal)(
        {
          tokenPayload: { orgId: 'o1' },
          body: { source: 'journalIndex', limit: 1000 },
        } as any,
        indexed,
        nextStub(),
      );
      expect(journal.indexOlderStreams.firstCall.args).to.deep.equal([
        'o1',
        50,
      ]);
      expect(
        indexed.json.calledWith({ recordIds: ['r3'], next: 'more' }),
      ).to.equal(true);
      const done = response();
      await citedRecordsInternal(journal)(
        {
          tokenPayload: { orgId: 'o1' },
          body: { source: 'journalIndex', after: 'more' },
        } as any,
        done,
        nextStub(),
      );
      expect(done.json.calledWith({ recordIds: [], next: null })).to.equal(
        true,
      );
    });

    it('answer an empty journal page where no harness is composed', async () => {
      for (const source of ['journal', 'journalIndex']) {
        const res = response();
        await citedRecordsInternal()(
          { tokenPayload: { orgId: 'o1' }, body: { source } } as any,
          res,
          nextStub(),
        );
        expect(res.json.calledWith({ recordIds: [], next: null })).to.equal(
          true,
        );
      }
    });

    it("list a page of the token's org's cited records, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listCitedRecordIds: list } as never);
      const res = response();
      await citedRecordsInternal()(
        { tokenPayload: { orgId: 'o1' }, body: {} } as any,
        res,
        nextStub(),
      );
      expect(list.calledOnceWithExactly('o1', null, 5000)).to.equal(true);
      await citedRecordsInternal()(
        {
          tokenPayload: { orgId: 'o1' },
          body: { after: 'r1', limit: 10, source: 'citations' },
        } as any,
        response(),
        nextStub(),
      );
      expect(list.secondCall.args).to.deep.equal(['o1', 'r1', 10]);
      expect(res.json.calledWith({ recordIds: ['r1'], next: null })).to.equal(
        true,
      );
    });

    it("list a page of the records the token's org's answers read, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listReadRecordIds: list } as never);
      const res = response();
      await readRecordsInternal(
        { tokenPayload: { orgId: 'o1' }, body: {} } as any,
        res,
        nextStub(),
      );
      expect(list.calledOnceWithExactly('o1', null, 500)).to.equal(true);
      expect(res.json.calledWith({ recordIds: ['r1'], next: null })).to.equal(
        true,
      );
      const refused = sinon.stub();
      await readRecordsInternal(
        { tokenPayload: {}, body: {} } as any,
        response(),
        refused,
      );
      expect(refused.calledOnce).to.equal(true);
    });

    it("answer which of the token's org's records a redaction already removed", async () => {
      const redacted = sinon.stub().resolves([{ recordId: 'r1', request: 'q1' }]);
      const cited = sinon.stub();
      cited.onFirstCall().resolves({ recordIds: ['r1'], next: 'r1' });
      cited.onSecondCall().resolves({ recordIds: ['r2'], next: null });
      setConversationRepository({
        listRedactionRequests: redacted,
        listCitedRecordIds: cited,
      } as never);
      const res = response();
      await redactedRecordsInternal(
        {
          tokenPayload: { orgId: 'o1' },
          body: { recordIds: ['r1', 'r2'] },
        } as any,
        res,
        nextStub(),
      );
      expect(redacted.calledOnceWithExactly('o1', ['r1', 'r2'])).to.equal(true);
      expect(
        res.json.calledWith({
          redacted: ['r1'],
          requests: [{ recordId: 'r1', request: 'q1' }],
          cited: ['r1', 'r2'],
        }),
      ).to.equal(true);
      expect(cited.args.map(([org, after, , among]) => [org, after, among])).to.deep.equal([
        ['o1', null, ['r1', 'r2']],
        ['o1', 'r1', ['r1', 'r2']],
      ]);
    });

    it("take back only the token's org's requests it was given", async () => {
      const withdraw = sinon.stub().resolves(1);
      setConversationRepository({ withdrawRedactions: withdraw } as never);
      const requests = [{ recordId: 'group-1', request: null }];
      const res = response();
      await withdrawRecordsInternal(
        { tokenPayload: { orgId: 'o1' }, body: { requests } } as any,
        res,
        nextStub(),
      );
      expect(withdraw.calledOnceWithExactly('o1', requests)).to.equal(true);
      expect(res.json.calledWith({ withdrawn: 1 })).to.equal(true);
      const refused = sinon.stub();
      await withdrawRecordsInternal(
        { tokenPayload: {}, body: { requests } } as any,
        response(),
        refused,
      );
      expect(refused.calledOnce && withdraw.calledOnce).to.equal(true);
      withdraw.rejects(new Error('store down'));
      const failed = sinon.stub();
      await withdrawRecordsInternal(
        { tokenPayload: { orgId: 'o1' }, body: { requests } } as any,
        response(),
        failed,
      );
      expect((failed.firstCall.args[0] as Error).message).to.equal('store down');
    });

    it('refuse a token without an org, and pass a store failure on', async () => {
      const redact = sinon.stub().rejects(new Error('store down'));
      const list = sinon.stub().rejects(new Error('store down'));
      setConversationRepository({
        requestRedaction: sinon.stub().resolves(),
        redactRecordText: redact,
        listCitedRecordIds: list,
        listRedactionRequests: list,
      } as never);
      for (const handler of [
        redactRecordsInternal(),
        citedRecordsInternal(),
        redactedRecordsInternal,
      ]) {
        const refused = sinon.stub();
        await handler(
          { tokenPayload: {}, body: { recordIds: ['r1'] } } as any,
          response(),
          refused,
        );
        expect(refused.calledOnce).to.equal(true);
        const failed = sinon.stub();
        await handler(
          { tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any,
          response(),
          failed,
        );
        expect((failed.firstCall.args[0] as Error).message).to.equal(
          'store down',
        );
      }
      expect(redact.calledOnce && list.calledTwice).to.equal(true);
    });
  });
});
