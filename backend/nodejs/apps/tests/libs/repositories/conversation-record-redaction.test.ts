import { expect } from 'chai';
import sinon from 'sinon';
import type { NextFunction } from 'express';
import {
  goneRecordsOf,
  mentionsAny,
  namesGraphRecord,
  partsWithoutToolResults,
  proseWithoutCitations,
  redactionExpiredApprovals,
  uniqueApprovals,
  unknownSourcesOf,
  readRecordIds,
  redactableRecordIds,
  redactedCitationMetadata,
  rowWithoutRecords,
  toolsWithoutResults,
} from '../../../src/libs/repositories/conversation/record-redaction';
import { labelContentHash, labelStateOf } from '../../../src/modules/enterprise_search/services/conversation/privacy/label';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { setSemanticSearchRepository } from '../../../src/libs/repositories/semantic-search';
import {
  citedRecordsInternal,
  readRecordsInternal,
  redactRecordsInternal,
  redactedRecordsInternal,
  finishRecordsInternal,
  unfinishedRecordsInternal,
  admittedHistoryCheck,
  redactRecordsEverywhere,
} from '../../../src/modules/enterprise_search/controller/es_controller';
import { citedRecordsSchema } from '../../../src/modules/enterprise_search/validators/es_validators';

/** What a deleted record leaves in the conversations of its org, and the two internal routes that act on it. */

/** A route's `next`: a stub the test reads, typed as Express passes it. */
const nextStub = (): sinon.SinonStub & NextFunction => sinon.stub() as sinon.SinonStub & NextFunction;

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
  });

  it("the sweep's cursor may be any stored record id, a web citation's long address included", () => {
    const address = `https://example.test/${'a'.repeat(10_000)}`;
    expect(citedRecordsSchema.safeParse({ body: { after: address, limit: 10 } }).success).to.equal(true);
    expect(citedRecordsSchema.safeParse({ body: { after: '' } }).success).to.equal(false);
    expect(citedRecordsSchema.safeParse({ body: { source: 'journalIndex' } }).success).to.equal(true);
    expect(citedRecordsSchema.safeParse({ body: { source: 'graph' } }).success).to.equal(false);
  });

  describe("an answer's text", () => {
    const gone1 = new Set([1]);
    it('loses each sentence that carries a marker of a deleted citation, keeping the marker and dropping its link', () => {
      expect(proseWithoutCitations('Carol earns 185k [1]. Q3 grew 12.5% [2]. Both hold [1][2].', gone1)).to.equal(
        '[1]. Q3 grew 12.5% [2]. [1].',
      );
      expect(proseWithoutCitations('Pay is set [[1]](https://x.test/gone). Next.', gone1)).to.equal('[1]. Next.');
    });
    it('loses a whole list item, table row, heading or quote line, keeping the table shape', () => {
      expect(proseWithoutCitations('- Carol earns 185k [1](https://x/a)\n- Q3 grew [2]', gone1)).to.equal('- [1]\n- Q3 grew [2]');
      expect(proseWithoutCitations('| Name | Pay |\n|---|---|\n| Carol | 185k [1] |', gone1)).to.equal(
        '| Name | Pay |\n|---|---|\n| [1] | |',
      );
      expect(proseWithoutCitations('## Carol [1]\n> she earns 185k [1]', gone1)).to.equal('## [1]\n> [1]');
    });
    it('keeps a sentence whole across an abbreviation or a decimal, so a split never leaves part of a cited one', () => {
      expect(proseWithoutCitations('As the report says, e.g. Carol earns 185k [1]. Done.', gone1)).to.equal('[1]. Done.');
    });
    it('reads a footnote marker as the marker it names, and keeps the bare marker', () => {
      expect(proseWithoutCitations('Deleted fact [^1]. Retained fact [2].', gone1)).to.equal('[1]. Retained fact [2].');
      expect(proseWithoutCitations('Text.\n\n[^1]: Carol earns 185k', gone1)).to.equal('Text.\n\n[1].');
    });
    it('keeps a marker after the full stop with the sentence it closes, and changes nothing on a rerun', () => {
      const once = proseWithoutCitations('The deleted figure is 185k. [1] Growth was 12% [2].', gone1);
      expect(once).to.equal('[1]. Growth was 12% [2].');
      expect(proseWithoutCitations(once, gone1)).to.equal(null);
    });
    it('takes a soft-wrapped sentence whole across its lines, and keeps the paragraphs and blocks around it', () => {
      expect(proseWithoutCitations('Carol earns 185k\nper year [1]. Q3 grew [2].\n\n- kept item', gone1)).to.equal(
        '[1]. Q3 grew [2].\n\n- kept item',
      );
      expect(proseWithoutCitations('Q3 grew [2].\nCarol earns\n185k [1].', gone1)).to.equal('Q3 grew [2].\n[1].');
    });
    it('changes nothing without a deleted marker, or on what it already left', () => {
      expect(proseWithoutCitations('Q3 grew [2].', gone1)).to.equal(null);
      expect(proseWithoutCitations('[1]. Q3 grew [2].', gone1)).to.equal(null);
      expect(proseWithoutCitations('anything [1]', new Set())).to.equal(null);
      expect(proseWithoutCitations(undefined, gone1)).to.equal(null);
    });
  });

  describe('a row redacted again', () => {
    // Sources 1, 2 and 3 of an answer, cited by c-1, c-2 and c-3, which read r1, r2 and r3.
    const goneOf = (...n: number[]) =>
      goneRecordsOf(new Set(n.map((i) => `r${String(i)}`)), n.map((i) => ({ id: `c-${String(i)}`, chunkIndex: i, metadata: { recordId: `r${String(i)}` } })));
    const row = (content: string): Record<string, unknown> => ({
      messageType: 'bot_response',
      content,
      parts: [{ type: 'text', content, isFinal: true }],
      citations: [1, 2, 3].map((i) => ({ citationId: `c-${String(i)}` })),
    });
    /** A pass of a request, as both stores write it: the row with what changed. */
    const pass = (r: Record<string, unknown>, gone: ReturnType<typeof goneOf>) => ({ ...r, ...rowWithoutRecords(r, gone, false) });

    it('removes the sentence a marker after its full stop supports, and changes nothing on the next pass', () => {
      for (const text of ['Carol earns 185k. [1]. Retained fact [2].', 'Carol earns 185k. [1] Retained fact [2].', 'Fact. [1] Retained fact [2].', 'Fact. [1]. Retained fact [2].']) {
        const once = pass(row(text), goneOf(1));
        expect(once.content, text).to.equal('[1]. Retained fact [2].');
        expect(rowWithoutRecords(once, goneOf(1), false), text).to.equal(null);
      }
    });
    it('keeps the sentences around what a pass left on the next pass of the same request', () => {
      for (const [text, left] of [
        ['Intro [2]. Gone [1]. Tail [2].', 'Intro [2]. [1]. Tail [2].'],
        ['Deleted fact. [1] Retained fact [2].', '[1]. Retained fact [2].'],
      ]) {
        const once = pass(row(text!), goneOf(1));
        expect(once.content, text).to.equal(left);
        expect(rowWithoutRecords(once, goneOf(1), false), text).to.equal(null);
      }
    });
    it('keeps what earlier passes left, and the sentences they kept, when a later request deletes another source', () => {
      const once = pass(pass(row('A [3]. Intro [2]. Gone [1]. Tail [2].'), goneOf(1)), goneOf(1));
      expect(once.content).to.equal('A [3]. Intro [2]. [1]. Tail [2].');
      const later = goneOf(2);
      later.earlier.citations.add('c-1');
      const twice = pass(once, later);
      expect(twice.content).to.equal('A [3]. [2][1]. [2].');
      expect((twice.parts as Array<{ content: string }>)[0]!.content).to.equal('A [3]. [2][1]. [2].');
      expect(twice.sourceRemoved).to.deep.include({ scope: 'part', markers: [1, 2] });
      expect(rowWithoutRecords(twice, later, false)).to.equal(null);
    });
    it('clears an answer whole when nothing but deleted sources\' markers would be left, though it read a kept source', () => {
      // Cited only the deleted source, read a kept one too: the read leaves `everySourceGone` false.
      const cited = (content: string): Record<string, unknown> => ({
        ...row(content),
        citations: [{ citationId: 'c-1' }],
        sourcesRead: { recordIds: ['r1', 'r9'], complete: true },
      });
      for (const text of ['Carol earns 185k [1]. Bob earns 170k [1].', 'Only this. [1]', '- Carol [1]\n- Bob [1]']) {
        const once = { ...cited(text), ...rowWithoutRecords(cited(text), goneOf(1), true) }
        expect(once.content, text).to.equal('')
        expect((once.parts as Array<{ content: string }>)[0]!.content, text).to.equal('')
        expect(once.sourceRemoved, text).to.deep.equal({ scope: 'whole' })
        expect(rowWithoutRecords(once, goneOf(1), true), text).to.equal(null)
      }
    });
    it('keeps the part scope while real kept text remains', () => {
      for (const [text, left] of [
        ['Carol earns 185k [1]. The board meets Monday.', '[1]. The board meets Monday.'],
        ['Carol earns 185k [1].\n\nSee the board pack [2].', '[1].\n\nSee the board pack [2].'],
      ]) {
        const once = pass(row(text!), goneOf(1))
        expect(once.content, text).to.equal(left)
        expect(once.sourceRemoved, text).to.deep.include({ scope: 'part', markers: [1] })
        expect(rowWithoutRecords(once, goneOf(1), false), text).to.equal(null)
      }
    });
    it('reads text written over what a pass left afresh: a sentence that cites a deleted source there still goes', () => {
      const once = pass(row('Intro [2]. Gone [1].'), goneOf(1));
      const rewritten = { ...once, content: 'New claim [1]. Tail [2].', parts: [{ type: 'text', content: 'New claim [1]. Tail [2].' }] };
      expect(pass(rewritten, goneOf(1)).content).to.equal('[1]. Tail [2].');
    });
  });

  describe('a row that cites or read a deleted record', () => {
    const gone = goneRecordsOf(new Set(['gone']), [
      { id: 'c-gone', chunkIndex: 1, metadata: { recordId: 'gone', recordName: 'salaries.pdf', webUrl: 'https://x/salaries' } },
    ]);
    const answer = (over: Record<string, unknown> = {}) => ({
      messageType: 'bot_response',
      content: 'Carol earns 185k [1]. Q3 grew [2].',
      citations: [{ citationId: 'c-gone' }, { citationId: 'c-kept' }],
      sourcesRead: { recordIds: ['gone', 'kept'] },
      parts: [
        { type: 'reasoning', content: 'Carol is paid most' },
        { type: 'tool_call', toolName: 'search', args: '{"q":"Carol pay"}', argsSummary: 'Carol pay', step: { query: 'Carol' }, resultPreview: 'Carol 185k' },
        { type: 'sub_agent', content: 'looked at salaries', parts: [{ type: 'text', content: 'Carol earns 185k [1].' }] },
        { type: 'engine_task', content: 'read salaries', frames: [{ line: 'Carol' }] },
        { type: 'text', content: 'Carol earns 185k [1]. Q3 grew [2].', isFinal: true },
      ],
      reasoning: [{ content: 'Carol is paid most' }],
      followUpQuestions: [{ question: "What is Carol's bonus?" }],
      referenceData: [{ name: 'salaries.pdf', webUrl: 'https://x/salaries' }, { name: 'Q3', id: 'kept' }, { id: 'gone', name: 'other' }],
      ...over,
    });

    it('removes its cited units from the content and every text part alike, and what it read from its steps', () => {
      const change = rowWithoutRecords(answer(), gone, true)!;
      expect(change.content).to.equal('[1]. Q3 grew [2].');
      const parts = change.parts as Array<Record<string, any>>;
      expect(parts[0]).to.deep.equal({ type: 'reasoning', content: '' });
      expect(parts[1]).to.deep.equal({ type: 'tool_call', toolName: 'search' });
      expect(parts[2]).to.deep.equal({ type: 'sub_agent', content: '', parts: [{ type: 'text', content: '[1].' }] });
      expect(parts[3]).to.deep.equal({ type: 'engine_task', content: '' });
      expect(parts[4]).to.deep.equal({ type: 'text', content: '[1]. Q3 grew [2].', isFinal: true });
      expect(change.reasoning).to.deep.equal([]);
      expect(change.followUpQuestions).to.deep.equal([]);
      expect(change.referenceData).to.deep.equal([{ name: 'Q3', id: 'kept' }]);
      expect(change.sourceRemoved).to.include({ scope: 'part' });
    });

    it('replaces the whole answer when every source it used was deleted', () => {
      const change = rowWithoutRecords(
        answer({ citations: [{ citationId: 'c-gone' }], sourcesRead: { recordIds: ['gone'] } }),
        gone,
        true,
      )!;
      expect(change.content).to.equal('');
      expect((change.parts as Array<Record<string, any>>)[4]).to.include({ type: 'text', content: '' });
      expect(change.sourceRemoved).to.deep.equal({ scope: 'whole' });
    });

    it('replaces the whole answer when its last source goes, the others deleted by earlier requests', () => {
      const later = goneRecordsOf(new Set(['gone']), [{ id: 'c-gone', chunkIndex: 1, metadata: { recordId: 'gone' } }]);
      const row = answer({ content: 'Q3 grew [2]. Summary.', parts: [{ type: 'text', content: 'Q3 grew [2]. Summary.' }] });
      // Not known as deleted: the answer keeps what does not cite the record.
      expect(rowWithoutRecords(row, later, true)!.sourceRemoved).to.include({ scope: 'part' });
      later.earlier.citations.add('c-kept');
      later.earlier.records.add('kept');
      const change = rowWithoutRecords(row, later, true)!;
      expect(change.content).to.equal('');
      expect(change.sourceRemoved).to.deep.equal({ scope: 'whole' });
      expect(unknownSourcesOf([answer()], goneRecordsOf(new Set(['gone']), []))).to.deep.equal({
        citations: ['c-gone', 'c-kept'],
        records: ['kept'],
      });
    });

    it('expires an approval a reading answer still asks, and reports it on every pass until its store refuses it', () => {
      const card = { type: 'approval', status: 'pending', interactionId: 'i1', runId: 'r1', args: '{"q":"Carol"}' };
      const classic = { type: 'tool_call', status: 'awaiting_approval', approval: { approvalId: 'a1', arguments: { q: 'Carol' } } };
      const done = { type: 'approval', status: 'expired', interactionId: 'i0' };
      const change = rowWithoutRecords(answer({ parts: [card, classic, done] }), gone, true)!;
      const parts = change.parts as Array<Record<string, unknown>>;
      expect(parts[0]).to.include({ status: 'expired', expiredBy: 'redaction' }).and.not.have.property('args');
      expect(parts[1]).to.include({ status: 'blocked', approvalAnswer: 'expired', expiredBy: 'redaction' });
      expect(redactionExpiredApprovals(change.parts)).to.deep.equal([{ interactionId: 'i1', runId: 'r1' }, { approvalId: 'a1' }]);
      // The next pass changes nothing, and still says which approvals the redaction expired; an expiry by deadline is not one.
      expect(rowWithoutRecords({ ...answer(), parts: change.parts }, gone, true)?.parts).to.equal(undefined);
      expect(uniqueApprovals([...redactionExpiredApprovals(change.parts), { approvalId: 'a1' }])).to.have.length(2);
    });

    it('keeps the steps and follow-ups of a row that only cites the record, and changes nothing a second time', () => {
      const once = rowWithoutRecords(answer({ sourcesRead: { recordIds: ['kept'] } }), gone, false)!;
      expect(once.reasoning).to.equal(undefined);
      expect(once.followUpQuestions).to.equal(undefined);
      expect((once.parts as Array<Record<string, any>>)[1]).to.deep.include({ args: '{"q":"Carol pay"}' });
      const after = { ...answer({ sourcesRead: { recordIds: ['kept'] } }), ...once };
      expect(rowWithoutRecords(after, gone, false)).to.equal(null);
      const read = rowWithoutRecords(answer(), gone, true)!;
      expect(rowWithoutRecords({ ...answer(), ...read }, gone, true)).to.equal(null);
    });

    it('restamps a label that described the text, and never one that no longer did', () => {
      const row = answer();
      const label = {
        v: 5, ver: 'v1', contentHash: labelContentHash(row.content, row.parts), parents: [], complete: true, tagset: 1, pub: false,
        direct: { records: ['gone', 'kept'], vrids: [], nodes: [], saVrids: [], personal: [], agents: [], chat: [], projects: [], marks: [] },
      };
      const fresh = { ...row, labelVer: 'v1', provenance: label };
      expect(labelStateOf(fresh)).to.equal('ok');
      const change = rowWithoutRecords(fresh, gone, true)!;
      expect((change.provenance as { contentHash: string }).contentHash).to.equal(
        labelContentHash(change.content as string, change.parts),
      );
      expect(labelStateOf({ ...fresh, ...change })).to.equal('ok');
      const stale = { ...fresh, provenance: { ...fresh.provenance, contentHash: 'other' } };
      expect(rowWithoutRecords(stale, gone, true)!.provenance).to.equal(undefined);
    });

    it('clears a card\'s results and says whether a stored value names a record', () => {
      expect(toolsWithoutResults([{ toolName: 'x', toolResult: { id: 'gone' } }, { toolName: 'y' }])).to.deep.equal([{ toolName: 'x' }, { toolName: 'y' }]);
      expect(toolsWithoutResults([{ toolName: 'y' }])).to.equal(null);
      expect(mentionsAny([{ toolResult: { recordId: 'gone' } }], new Set(['gone']))).to.equal(true);
      expect(mentionsAny([{ toolResult: { recordId: 'kept' } }], new Set(['gone']))).to.equal(false);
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
      const redact = sinon.stub().callsFake(async (_o: string, _ids: string[], opts?: { beforeMarking?: () => Promise<void> }) => {
        await opts?.beforeMarking?.();
        return { citations: 2, messages: 3 };
      });
      const finish = sinon.stub().resolves();
      const requested = sinon.stub().resolves();
      setConversationRepository({ requestRedaction: requested, redactRecordText: redact, finishRedaction: finish } as never);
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
      // Finished once every step ran, so the sweep does not run it again: for this call's request only.
      const request = (redact.firstCall.args[2] as { request?: string }).request;
      expect(typeof request).to.equal('string');
      // The text pass gets the request recorded first, so the store leaves a later caller's request on the record.
      expect(requested.calledOnceWithExactly('o1', ['r1'], request) && requested.calledBefore(redact)).to.equal(true);
      expect(finish.calledOnceWithExactly('o1', ['r1'], request) && finish.calledAfter(redact)).to.equal(true);
    });

    it("keep the journal's refs until the run histories, approvals and artifacts used them, and answer an answer's earlier deletions", async () => {
      const order: string[] = [];
      const forget = sinon.stub().callsFake(async () => { order.push('forget'); });
      const journal = { redact: sinon.stub().resolves({ events: 4, forget }) };
      const redact = sinon.stub().callsFake(async (_o: string, _ids: string[], opts?: { beforeMarking?: () => Promise<void> }) => {
        await opts?.beforeMarking?.();
        return { citations: 1, messages: 1 };
      });
      const listRedacted = sinon.stub().resolves(['earlier']);
      setConversationRepository({ requestRedaction: sinon.stub().resolves(), redactRecordText: redact, finishRedaction: sinon.stub().resolves(), listRedactedRecordIds: listRedacted } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      const runHistory = { redact: sinon.stub().callsFake(async () => { order.push('history'); return { runIds: ['run-1'] }; }) };
      const approvals = { expire: sinon.stub().callsFake(async () => { order.push('approvals'); }) };
      const res = response();
      await redactRecordsInternal(journal as never, runHistory as never, approvals as never)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, res, nextStub());
      const options = journal.redact.firstCall.args[2] as { keepRefs?: boolean; redacted?: (ids: string[]) => Promise<string[]> };
      expect(options.keepRefs).to.equal(true);
      expect(await options.redacted!(['earlier', 'live'])).to.deep.equal(['earlier']);
      expect(listRedacted.calledWith('o1', ['earlier', 'live'])).to.equal(true);
      expect(order).to.deep.equal(['history', 'approvals', 'forget']);
      expect(res.json.firstCall.args[0]).to.include({ journalEvents: 4 });
    });

    it('leave the records unfinished while saved calls of cards it expired wait to be settled, and answer its request', async () => {
      const redact = sinon.stub().resolves({ citations: 1, messages: 1, approvals: [{ approvalId: 'a1' }, { interactionId: 'i2', runId: 'r' }] });
      const finish = sinon.stub().resolves();
      setConversationRepository({ requestRedaction: sinon.stub().resolves(), redactRecordText: redact, finishRedaction: finish } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      const res = response();
      await redactRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, res, nextStub());
      expect(finish.called).to.equal(false);
      const request = (redact.firstCall.args[2] as { request?: string }).request;
      expect(res.json.firstCall.args[0]).to.include({ finish: request });
      // The caller settles them, then finishes the records for that request.
      const done = response();
      await finishRecordsInternal({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'], request } } as any, done, nextStub());
      expect(finish.calledOnceWithExactly('o1', ['r1'], request)).to.equal(true);
      expect(done.json.calledWith({ finished: 1 })).to.equal(true);
    });

    it('leave the records unfinished when a step fails, so the sweep runs them again', async () => {
      const redact = sinon.stub().callsFake(async (_o: string, _ids: string[], opts?: { beforeMarking?: () => Promise<void> }) => {
        await opts?.beforeMarking?.();
        return { citations: 1, messages: 1 };
      });
      const finish = sinon.stub().resolves();
      setConversationRepository({ requestRedaction: sinon.stub().resolves(), redactRecordText: redact, finishRedaction: finish } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      const runHistory = { redact: sinon.stub().rejects(new Error('history store down')) };
      const failed = sinon.stub();
      await redactRecordsInternal(undefined, runHistory)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, response(), failed);
      expect((failed.firstCall.args[0] as Error).message).to.equal('history store down');
      expect(finish.called).to.equal(false);
    });

    it("tombstone the artifacts inside the redaction, with the runs that read the records, even with no harness; a failure leaves the citations unmarked", async () => {
      const marked = sinon.stub();
      const redact = sinon.stub().callsFake(async (_o: string, _ids: string[], opts?: { beforeMarking?: () => Promise<void> }) => {
        await opts?.beforeMarking?.();
        marked();
        return { citations: 1, messages: 1 };
      });
      const finish = sinon.stub().resolves();
      setConversationRepository({ requestRedaction: sinon.stub().resolves(), redactRecordText: redact, finishRedaction: finish } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      const runHistory = { redact: sinon.stub().resolves({ runs: 1, memories: 0, runIds: ['run-1'] }) };
      const artifacts = { redactRecords: sinon.stub().resolves({ artifacts: 2 }) };
      await redactRecordsInternal(undefined, runHistory, undefined, artifacts)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, response(), nextStub());
      expect(artifacts.redactRecords.calledOnceWithExactly('o1', ['r1'], ['run-1'])).to.equal(true);
      expect(artifacts.redactRecords.calledBefore(marked)).to.equal(true);
      // No harness composed: the artifacts made from the record still go.
      artifacts.redactRecords.resetHistory();
      await redactRecordsInternal(undefined, undefined, undefined, artifacts)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, response(), nextStub());
      expect(artifacts.redactRecords.calledOnceWithExactly('o1', ['r1'], [])).to.equal(true);

      marked.resetHistory();
      finish.resetHistory();
      artifacts.redactRecords.rejects(new Error('query service down'));
      const failed = sinon.stub();
      await redactRecordsInternal(undefined, runHistory, undefined, artifacts)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, response(), failed);
      expect((failed.firstCall.args[0] as Error).message).to.equal('query service down');
      expect(marked.called || finish.called).to.equal(false);
    });

    it("list a page of the token's org's records whose redaction is unfinished, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listUnfinishedRedactions: list } as never);
      const res = response();
      await unfinishedRecordsInternal({ tokenPayload: { orgId: 'o1' }, body: {} } as any, res, nextStub());
      expect(list.calledOnceWithExactly('o1', null, 1000)).to.equal(true);
      expect(res.json.calledWith({ recordIds: ['r1'], next: null })).to.equal(true);
      await unfinishedRecordsInternal({ tokenPayload: { orgId: 'o1' }, body: { after: 'r1', limit: 5 } } as any, response(), nextStub());
      expect(list.secondCall.args).to.deep.equal(['o1', 'r1', 5]);
      const refused = sinon.stub();
      await unfinishedRecordsInternal({ tokenPayload: {}, body: {} } as any, response(), refused);
      expect(refused.calledOnce).to.equal(true);
    });

    it("check an admitted run's conversation only while a redaction is unfinished or finished since, then run every step for the requested records it names", async () => {
      const since = sinon.stub().resolves(false);
      const listMessages = sinon.stub().resolves([
        { dto: { citations: [{ citationId: 'c1' }] } },
        { dto: { sourcesRead: { recordIds: ['read-gone', 'kept'] } } },
      ]);
      const redact = sinon.stub().callsFake(async (_o: string, _ids: string[], opts?: { beforeMarking?: () => Promise<void> }) => {
        await opts?.beforeMarking?.();
        return { citations: 0, messages: 1 };
      });
      const finish = sinon.stub().resolves();
      setConversationRepository({
        redactionsSince: since,
        listMessages,
        getCitations: sinon.stub().resolves([{ _id: 'c1', metadata: { recordId: 'cited-gone' } }]),
        listRedactedRecordIds: sinon.stub().callsFake(async (_o: string, ids: string[]) => ids.filter((id) => id.endsWith('gone'))),
        requestRedaction: sinon.stub().resolves(),
        redactRecordText: redact,
        finishRedaction: finish,
      } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      const runHistory = { redact: sinon.stub().resolves({ runs: 1, memories: 0, runIds: ['run-late'] }) };
      const check = admittedHistoryCheck({ runHistory });
      const admitted = { orgId: 'o1', sessionId: 's1', runId: 'run-late', sinceMs: 1_000_000 };

      await check(admitted);
      // No redaction since (with the clock margin): one flag read, no scan.
      expect(since.calledOnceWithExactly('o1', 1_000_000 - 60_000)).to.equal(true);
      expect(listMessages.called).to.equal(false);

      since.resolves(true);
      await check(admitted);
      expect(listMessages.firstCall.args[0]).to.equal('s1');
      expect([...(redact.firstCall.args[1] as string[])].sort()).to.deep.equal(['cited-gone', 'read-gone']);
      // Every step, the run histories included, and finished after.
      expect(runHistory.redact.calledOnce).to.equal(true);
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

    it("record a delete's request before its journal pass: two deletes of one answer's sources, and a run admitted meanwhile, see each other's records", async () => {
      const requested = new Set<string>();
      const request = async (_o: string, ids: string[]): Promise<void> => {
        for (const id of ids) requested.add(id);
      };
      const redact = sinon.stub().callsFake(async (o: string, ids: string[], opts?: { beforeMarking?: () => Promise<void> }) => {
        await request(o, ids);
        await opts?.beforeMarking?.();
        return { citations: 0, messages: 0 };
      });
      setConversationRepository({
        requestRedaction: sinon.stub().callsFake(request),
        listRedactedRecordIds: sinon.stub().callsFake(async (_o: string, ids: string[]) => ids.filter((id) => requested.has(id))),
        redactionsSince: sinon.stub().callsFake(async () => requested.size > 0),
        // The admitted run's conversation: an answer that read both records.
        listMessages: sinon.stub().resolves([{ dto: { sourcesRead: { recordIds: ['a', 'b'] } } }]),
        getCitations: sinon.stub().resolves([]),
        redactRecordText: redact,
        finishRedaction: sinon.stub().resolves(),
      } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      // What each delete's journal pass saw of the answer's other source; a's pass waits until b's delete is done.
      const seen: Record<string, string[]> = {};
      let releaseA!: () => void;
      const aWaits = new Promise<void>((resolve) => {
        releaseA = resolve;
      });
      const journal = {
        redact: sinon.stub().callsFake(async (_o: string, ids: string[], opts: { redacted: (other: string[]) => Promise<string[]> }) => {
          const [mine] = ids;
          if (mine === 'a') await aWaits;
          seen[mine!] = await opts.redacted([mine === 'a' ? 'b' : 'a']);
          return { events: 0 };
        }),
        recordIds: sinon.stub(),
        indexOlderStreams: sinon.stub(),
      };

      const first = redactRecordsEverywhere('o1', ['a'], { journal });
      await new Promise((resolve) => setImmediate(resolve));
      await redactRecordsEverywhere('o1', ['b'], { journal });
      // A run admitted while a's journal pass still runs: its history is cleared of a too.
      redact.resetHistory();
      await admittedHistoryCheck({})({ orgId: 'o1', sessionId: 's1', runId: 'run-1', sinceMs: Date.now() });
      expect([...(redact.firstCall.args[1] as string[])].sort()).to.deep.equal(['a', 'b']);
      releaseA();
      await first;

      expect(seen).to.deep.equal({ a: ['b'], b: ['a'] });
    });

    it('redact the journal first, so a journal that fails leaves the citations the sweep finds it by', async () => {
      const redact = sinon.stub().resolves({ citations: 2, messages: 3 });
      setConversationRepository({ requestRedaction: sinon.stub().resolves(), redactRecordText: redact, finishRedaction: sinon.stub().resolves() } as never);
      setSemanticSearchRepository({ dropRecords: sinon.stub().resolves(0) } as never);
      const journal = { redact: sinon.stub().resolves({ events: 4 }), recordIds: sinon.stub(), indexOlderStreams: sinon.stub() };
      const res = response();
      await redactRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1'] } } as any, res, nextStub());
      expect(journal.redact.calledOnce && journal.redact.firstCall.args.slice(0, 2)).to.deep.equal(['o1', ['r1']]);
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
      await citedRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { source: 'journal', after: 'r1', limit: 10 } } as any, res, nextStub());
      expect(journal.recordIds.calledOnceWithExactly('o1', 'r1', 10)).to.equal(true);
      expect(res.json.calledWith({ recordIds: ['r2'], next: 'r2' })).to.equal(true);
      const indexed = response();
      await citedRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { source: 'journalIndex', limit: 1000 } } as any, indexed, nextStub());
      expect(journal.indexOlderStreams.firstCall.args).to.deep.equal(['o1', 50]);
      expect(indexed.json.calledWith({ recordIds: ['r3'], next: 'more' })).to.equal(true);
      const done = response();
      await citedRecordsInternal(journal)({ tokenPayload: { orgId: 'o1' }, body: { source: 'journalIndex', after: 'more' } } as any, done, nextStub());
      expect(done.json.calledWith({ recordIds: [], next: null })).to.equal(true);
    });

    it('answer an empty journal page where no harness is composed', async () => {
      for (const source of ['journal', 'journalIndex']) {
        const res = response();
        await citedRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: { source } } as any, res, nextStub());
        expect(res.json.calledWith({ recordIds: [], next: null })).to.equal(true);
      }
    });

    it("list a page of the token's org's cited records, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listCitedRecordIds: list } as never);
      const res = response();
      await citedRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: {} } as any, res, nextStub());
      expect(list.calledOnceWithExactly('o1', null, 5000)).to.equal(true);
      await citedRecordsInternal()({ tokenPayload: { orgId: 'o1' }, body: { after: 'r1', limit: 10, source: 'citations' } } as any, response(), nextStub());
      expect(list.secondCall.args).to.deep.equal(['o1', 'r1', 10]);
      expect(res.json.calledWith({ recordIds: ['r1'], next: null })).to.equal(true);
    });

    it("list a page of the records the token's org's answers read, from the start by default", async () => {
      const list = sinon.stub().resolves({ recordIds: ['r1'], next: null });
      setConversationRepository({ listReadRecordIds: list } as never);
      const res = response();
      await readRecordsInternal({ tokenPayload: { orgId: 'o1' }, body: {} } as any, res, nextStub());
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
      await redactedRecordsInternal({ tokenPayload: { orgId: 'o1' }, body: { recordIds: ['r1', 'r2'] } } as any, res, nextStub());
      expect(redacted.calledOnceWithExactly('o1', ['r1', 'r2'])).to.equal(true);
      expect(res.json.calledWith({ redacted: ['r1'] })).to.equal(true);
    });

    it('refuse a token without an org, and pass a store failure on', async () => {
      const redact = sinon.stub().rejects(new Error('store down'));
      const list = sinon.stub().rejects(new Error('store down'));
      setConversationRepository({ requestRedaction: sinon.stub().resolves(), redactRecordText: redact, listCitedRecordIds: list, listRedactedRecordIds: list } as never);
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
