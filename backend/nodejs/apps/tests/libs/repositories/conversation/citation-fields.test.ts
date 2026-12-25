import { expect } from 'chai';
import sinon from 'sinon';
import { BSON } from 'mongodb';
import {
  assertNotCitationUpsert,
  citationSourceKind,
  cleanCitation,
  cleanCitationUpdate,
  cleanStoredCitation,
  isChatCitation,
  logDroppedCitationFields,
} from '../../../../src/libs/repositories/conversation/citation-fields';
import { citationRow } from '../../../../src/libs/repositories/conversation/pg-import';
import { citations as citationMapping } from '../../../../src/scripts/docstore-migrate/mapping/conversation';
import { Logger } from '../../../../src/libs/services/logger.service';

/** MEM-V2-CIT-1a: the rules every citation write keeps, on both stores and in the store-to-store copy. */

const HASH = 'sha256-n4bQgYhMfWWaL+qgxVrQFaO/TxsrC4Is0V1sFbDwCgg=';
const GOOD = {
  externalRevisionId: '"0x8DC1"',
  blockId: 'blk-1',
  span: { start: 4, end: 16 },
  quote: { exact: 'ships in May', prefix: 'The plan ', suffix: '.' },
  blockHash: HASH,
  quoteHash: HASH,
  recordHash: 'md5-1B2M2Y8AsgTpgAmY7PhCfg==',
  fetchedAt: '2026-12-15T10:00:00.000Z',
  indexedAt: '2026-12-14T09:30:00Z',
};

describe('conversation citation fields (MEM-V2-CIT-1a)', () => {
  afterEach(() => sinon.restore());

  describe('cleanCitation', () => {
    it('keeps every well-formed field as written and changes nothing else', () => {
      const m = { recordId: 'r', blockText: 'b', ...GOOD };
      const r = cleanCitation('text', m);
      expect(r).to.deep.equal({ content: 'text', metadata: m, dropped: [] });
      expect(r.metadata).to.not.equal(m);
    });

    it('drops each malformed field by name and keeps the rest', () => {
      const bad = {
        externalRevisionId: '',
        blockId: 7,
        span: { start: 5, end: 2 },
        quote: { exact: 'q', prefix: 3 },
        blockHash: 'deadbeef',
        quoteHash: {},
        recordHash: 'sha256 x',
        fetchedAt: '2026-12-15',
        indexedAt: 1,
      };
      const r = cleanCitation('text', { recordId: 'r', ...bad });
      expect(r.metadata).to.deep.equal({ recordId: 'r' });
      expect(r.dropped).to.have.members(Object.keys(bad));
      expect(r.content).to.equal('text');
    });

    it('keeps only the declared parts of a span and a quote', () => {
      const r = cleanCitation('', { span: { start: 0, end: 1, unit: 'c' }, quote: { exact: 'x', hint: 'y' } });
      expect(r.metadata).to.deep.equal({ span: { start: 0, end: 1 }, quote: { exact: 'x' } });
    });

    it('leaves a chat citation its references and hashes and no text, whatever the case of its kind', () => {
      for (const sourceKind of ['chat', 'Chat', ' CHAT ']) {
        const r = cleanCitation('SECRET', { recordId: 'c', sourceKind, blockText: 'SECRET', ...GOOD });
        const refs = Object.fromEntries(Object.entries(GOOD).filter(([k]) => k !== 'quote'));
        expect(r.content).to.equal('');
        expect(r.metadata).to.deep.equal({ recordId: 'c', sourceKind: 'chat', ...refs });
      }
    });

    it('drops a chat citation\'s link, whose text fragment spells the words (CIT-08); a record citation keeps its link', () => {
      const webUrl = 'https://x.test/c#:~:text=Private%20plan';
      expect(cleanCitation('', { recordId: 'c', sourceKind: 'chat', webUrl }).metadata).to.not.have.property('webUrl');
      expect(cleanCitation('', { recordId: 'r', webUrl }).metadata.webUrl).to.equal(webUrl);
    });

    it('drops a chat citation\'s record name', () => {
      expect(cleanCitation('', { recordId: 'c', sourceKind: 'chat', recordName: 'Private plan' }).metadata).to.deep.equal({
        recordId: 'c',
        sourceKind: 'chat',
      });
      expect(cleanCitation('', { recordId: 'r', recordName: 'kept' }).metadata.recordName).to.equal('kept');
    });

    it('keeps span offsets a strict-EJSON restore reads as BSON numbers', () => {
      const parsed = BSON.EJSON.parse(
        '{"span":{"start":{"$numberInt":"4"},"end":{"$numberLong":"16"}},"x":{"start":{"$numberDouble":"1.0"},"end":{"$numberInt":"-1"}}}',
        { relaxed: false },
      ) as { span: unknown; x: unknown };
      expect(cleanCitation('', { span: parsed.span }).metadata.span).to.deep.equal({ start: 4, end: 16 });
      expect(cleanCitation('', { span: parsed.x }).dropped).to.deep.equal(['span']);
    });

    it('drops a span whose offsets only look like BSON numbers, never throwing', () => {
      const fake = { span: { start: { _bsontype: 'Int32', valueOf: 1 }, end: 5 } };
      expect(() => cleanCitation('', fake)).to.not.throw();
      expect(cleanCitation('', fake).dropped).to.deep.equal(['span']);
    });

    it('counts lengths in code points, as the contract does', () => {
      const emoji = '\u{1F600}';
      expect(cleanCitation('', { blockId: `${'a'.repeat(1023)}${emoji}` }).dropped).to.deep.equal([]);
      expect(cleanCitation('', { externalRevisionId: 'a'.repeat(1025) }).dropped).to.deep.equal(['externalRevisionId']);
      expect(cleanCitation('', { quote: { exact: `${'a'.repeat(8191)}${emoji}`, prefix: `${'a'.repeat(1023)}${emoji}` } }).dropped).to.deep.equal([]);
      expect(cleanCitation('', { quote: { exact: 'a', suffix: 'a'.repeat(1025) } }).dropped).to.deep.equal(['quote']);
    });

    it('keeps only times that name a real instant', () => {
      for (const bad of ['2026-02-30T10:00:00Z', '2026-12-15T25:61:61Z', '2026-13-01T00:00:00Z', '2026-12-15T23:59:60Z'])
        expect(cleanCitation('', { fetchedAt: bad }).dropped, bad).to.deep.equal(['fetchedAt']);
      for (const good of ['2024-02-29T23:59:59Z', '2026-12-15T10:00:00.123456789Z'])
        expect(cleanCitation('', { indexedAt: good }).dropped, good).to.deep.equal([]);
    });

    it('normalises a known kind and keeps an unknown one as given', () => {
      expect(citationSourceKind(' Live')).to.equal('live');
      expect(citationSourceKind('Something-New')).to.equal('Something-New');
      expect(isChatCitation({ sourceKind: 'chat ' })).to.equal(true);
      expect(isChatCitation({ sourceKind: 'chatter' })).to.equal(false);
      expect(isChatCitation(undefined)).to.equal(false);
    });

    it('logs the names of dropped fields and never their values', () => {
      const warn = sinon.stub(Logger.prototype, 'warn');
      logDroppedCitationFields([], 'mongo');
      expect(warn.called).to.equal(false);
      logDroppedCitationFields(cleanCitation('', { quote: { exact: 7 }, blockHash: 'SECRET VALUE' }).dropped, 'postgres');
      expect(warn.calledOnce).to.equal(true);
      expect(warn.firstCall.args[0]).to.equal('citation.fields_dropped');
      expect(warn.firstCall.args[1]).to.deep.equal({ store: 'postgres', dropped_fields: 'blockHash,quote', dropped_count: 2 });
      expect(JSON.stringify(warn.firstCall.args)).to.not.include('SECRET');
    });
  });

  describe('cleanCitationUpdate (every MongoDB update form)', () => {
    it('cleans a whole metadata document in $set and $setOnInsert, chat text included', () => {
      const update = cleanCitationUpdate({
        $set: { content: 'SECRET', metadata: { sourceKind: 'Chat', quote: { exact: 'SECRET' }, blockText: 'SECRET', span: 'x' } },
        $setOnInsert: { metadata: { sourceKind: 'indexed', quote: { exact: 'kept' } } },
      }).update as Record<string, Record<string, unknown>>;
      expect(update.$set).to.deep.equal({ content: '', metadata: { sourceKind: 'chat' } });
      expect(update.$setOnInsert).to.deep.equal({ metadata: { sourceKind: 'indexed', quote: { exact: 'kept' } } });
    });

    it('cleans a replacement as a whole citation', () => {
      const { update } = cleanCitationUpdate({ content: 'SECRET', metadata: { sourceKind: 'chat', quote: { exact: 'q' } } }, true);
      expect(update).to.deep.equal({ content: '', metadata: { sourceKind: 'chat' } });
    });

    it('cleans single verification fields and drops malformed ones', () => {
      const r = cleanCitationUpdate({ $set: { 'metadata.blockId': 'b', 'metadata.blockHash': 'bad', isDeleted: true } });
      expect(r.update).to.deep.equal({ $set: { 'metadata.blockId': 'b', isDeleted: true } });
      expect(r.dropped).to.deep.equal(['blockHash']);
    });

    it('strips text from a chat citation named in the same update, and keeps it for a record citation', () => {
      expect(
        cleanCitationUpdate({ $set: { 'metadata.sourceKind': 'chat', content: 'S', 'metadata.quote': { exact: 'S' }, 'metadata.blockText': 'S' } }).update,
      ).to.deep.equal({
        $set: { 'metadata.sourceKind': 'chat', content: '' },
        $unset: { 'metadata.quote': '', 'metadata.blockText': '', 'metadata.recordName': '', 'metadata.webUrl': '' },
      });
      expect(
        cleanCitationUpdate({ $set: { 'metadata.sourceKind': 'web', 'metadata.quote': { exact: 'S' } } }).update,
      ).to.deep.equal({ $set: { 'metadata.sourceKind': 'web', 'metadata.quote': { exact: 'S' } } });
    });

    it('clears the text a citation held when an update turns it into a chat citation (QA r2 N2)', () => {
      expect(cleanCitationUpdate({ $set: { 'metadata.sourceKind': ' Chat ' }, $unset: { x: 1 } }).update).to.deep.equal({
        $set: { 'metadata.sourceKind': 'chat', content: '' },
        $unset: { x: 1, 'metadata.quote': '', 'metadata.blockText': '', 'metadata.recordName': '', 'metadata.webUrl': '' },
      });
      // On insert only there is no stored text to clear.
      expect(cleanCitationUpdate({ $setOnInsert: { 'metadata.sourceKind': 'chat' } }).update).to.deep.equal({
        $setOnInsert: { 'metadata.sourceKind': 'chat' },
      });
    });

    it('refuses text written without the kind, a partial verification field and a pipeline', () => {
      for (const u of [{ $set: { content: 'S' } }, { $set: { 'metadata.quote': { exact: 'S' } } }, { $set: { 'metadata.blockText.x': 'S' } }])
        expect(() => cleanCitationUpdate(u), JSON.stringify(u)).to.throw('citation.text_update_needs_source_kind');
      expect(() => cleanCitationUpdate({ $set: { 'metadata.span.start': 1 } })).to.throw('citation.partial_field_update_refused');
      expect(() => cleanCitationUpdate([{ $set: { content: 'S' } }])).to.throw('citation.pipeline_update_refused');
    });

    it('reads an operator-free update as a $set (never a new metadata), and only a replacement as a whole citation', () => {
      expect(cleanCitationUpdate({ citationType: 'new' }).update).to.deep.equal({ $set: { citationType: 'new' } });
      expect(() => cleanCitationUpdate({ content: 'S' })).to.throw('citation.text_update_needs_source_kind');
      expect(cleanCitationUpdate({ citationType: 'new' }, true).update).to.deep.equal({ citationType: 'new', metadata: {} });
    });

    it('a whole metadata it sets defines the kind: text is kept for a record citation, never for a chat one', () => {
      expect(cleanCitationUpdate({ $set: { content: 'c', metadata: { recordId: 'r', quote: { exact: 'c' } } } }).update).to.deep.equal({
        $set: { content: 'c', metadata: { recordId: 'r', quote: { exact: 'c' } } },
      });
      expect(cleanCitationUpdate({ $set: { metadata: { recordId: 'r', sourceKind: 'chat', recordName: 'n' } } }).update).to.deep.equal({
        $set: { content: '', metadata: { recordId: 'r', sourceKind: 'chat' } },
      });
    });

    it('keeps a chat citation nameless: a name needs the kind, and a chat update drops it', () => {
      expect(() => cleanCitationUpdate({ $set: { 'metadata.recordName': 'n' } })).to.throw('citation.text_update_needs_source_kind');
      expect(cleanCitationUpdate({ $set: { 'metadata.sourceKind': 'chat', 'metadata.recordName': 'n' } }).update).to.deep.equal({
        $set: { 'metadata.sourceKind': 'chat', content: '' },
        $unset: { 'metadata.quote': '', 'metadata.blockText': '', 'metadata.recordName': '', 'metadata.webUrl': '' },
      });
      expect(cleanCitationUpdate({ $set: { 'metadata.recordName': '' } }).update).to.deep.equal({ $set: { 'metadata.recordName': '' } });
    });

    it('refuses any other operator on the text or metadata, $rename into or out of it included', () => {
      for (const u of [
        { $rename: { 'metadata.externalRevisionId': 'content' } },
        { $rename: { legacy: 'metadata.quote' } },
        { $max: { content: 'zzz' } },
        { $push: { 'metadata.topics': 'x' } },
        { $inc: { 'metadata.recordVersion': 1 } },
      ])
        expect(() => cleanCitationUpdate(u), JSON.stringify(u)).to.throw('citation.operator_update_refused');
      expect(cleanCitationUpdate({ $inc: { __v: 1 } }).update).to.deep.equal({ $inc: { __v: 1 } });
    });

    it('refuses a partial $unset inside a verification field and allows removing a whole one', () => {
      for (const u of [{ $unset: { 'metadata.span.start': '' } }, { $unset: { 'metadata.quote.exact': '' } }])
        expect(() => cleanCitationUpdate(u), JSON.stringify(u)).to.throw('citation.partial_field_update_refused');
      expect(cleanCitationUpdate({ $unset: { 'metadata.span': '' } }).update).to.deep.equal({ $unset: { 'metadata.span': '' } });
    });

    it('refuses every citation upsert (its filter can feed the insert in forms no check sees)', () => {
      expect(() => assertNotCitationUpsert(true)).to.throw('citation.upsert_refused');
      expect(() => assertNotCitationUpsert(undefined)).to.not.throw();
      expect(() => assertNotCitationUpsert(false)).to.not.throw();
    });

    it('reads plain keys beside operators as $set keys', () => {
      expect(() => cleanCitationUpdate({ content: 'SECRET', $inc: { __v: 1 } })).to.throw('citation.text_update_needs_source_kind');
      expect(cleanCitationUpdate({ citationType: 't', $set: { chunkIndex: 1 }, $inc: { __v: 1 } }).update).to.deep.equal({
        $inc: { __v: 1 },
        $set: { chunkIndex: 1, citationType: 't' },
      });
    });

    it('reads a kind given as undefined as no kind', () => {
      expect(() => cleanCitationUpdate({ $set: { content: 'SECRET', 'metadata.sourceKind': undefined } })).to.throw(
        'citation.text_update_needs_source_kind',
      );
    });

    it('passes updates that write no citation text unchanged (what the repositories send today)', () => {
      const u = { $set: { isDeleted: true, deletedBy: 'u', content: '' }, $unset: { x: 1 } };
      expect(cleanCitationUpdate(u).update).to.deep.equal(u);
    });
  });

  describe('copies of stored citations (QA r2 N1)', () => {
    it('the PostgreSQL import row of a chat citation holds no text, and a clean one is copied as it is', () => {
      const base = { _id: '0123456789abcdef01234567', chunkIndex: 0, citationType: 't', createdAt: new Date(0) };
      const chat = citationRow({
        ...base,
        content: 'SECRET',
        metadata: { orgId: '0123456789abcdef01234568', recordId: 'chat-1', sourceKind: 'chat', quote: { exact: 'SECRET' }, blockText: 'SECRET' },
      } as never)!;
      expect(chat.content).to.equal('');
      expect(chat.metadata).to.deep.equal({ orgId: '0123456789abcdef01234568', recordId: 'chat-1', sourceKind: 'chat' });
      const meta = { orgId: '0123456789abcdef01234568', recordId: 'r', ...GOOD };
      const kept = citationRow({ ...base, content: 'c', metadata: meta } as never)!;
      expect(kept.content).to.equal('c');
      expect(kept.metadata).to.deep.equal(meta);
    });

    it('cleanStoredCitation reports whether it changed anything and never changes its input', () => {
      const doc = { _id: 'x', content: 'S', metadata: { sourceKind: 'chat', quote: { exact: 'S' } } };
      const r = cleanStoredCitation(doc);
      expect(r).to.deep.equal({ changed: true, doc: { _id: 'x', content: '', metadata: { sourceKind: 'chat' } } });
      expect(doc.content).to.equal('S');
      const clean = { content: 'c', metadata: { recordId: 'r' } };
      expect(cleanStoredCitation(clean)).to.deep.equal({ changed: false, doc: clean });
      expect(cleanStoredCitation({ _id: 'no-metadata' })).to.deep.equal({ changed: false, doc: { _id: 'no-metadata' } });
    });
  });

  describe('the MongoDB-to-PostgreSQL copy', () => {
    const transform = citationMapping.transforms!.find((t) => t.name === 'citation fields cleaned')!;

    it('copies a chat row a raw write left with text as references and hashes only', () => {
      const doc: Record<string, unknown> = {
        content: 'SECRET',
        metadata: { recordId: 'c', sourceKind: 'chat', quote: { exact: 'SECRET' }, blockText: 'SECRET', blockHash: {}, blockId: 'b' },
      };
      expect(transform.apply(doc)).to.equal(true);
      expect(doc).to.deep.equal({ content: '', metadata: { recordId: 'c', sourceKind: 'chat', blockId: 'b' } });
    });

    it('leaves a clean row untouched', () => {
      const doc = { content: 'c', metadata: { recordId: 'r', ...GOOD } };
      const before = JSON.stringify(doc);
      expect(transform.apply(doc)).to.equal(false);
      expect(JSON.stringify(doc)).to.equal(before);
    });
  });
});
