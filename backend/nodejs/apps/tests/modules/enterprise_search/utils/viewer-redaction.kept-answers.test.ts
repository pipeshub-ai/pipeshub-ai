import { expect } from 'chai';
import sinon from 'sinon';
import {
  runWithRequestContext,
  setContextIdentity,
  setContextKnowledgeLimit,
} from '../../../../src/libs/context/request-context';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { rowWithoutRecords } from '../../../../src/libs/repositories/conversation/record-redaction';
import { stripMessageForCopy } from '../../../../src/modules/enterprise_search/utils/fork-conversation';
import {
  conversationExtensions,
  useConversationExtensions,
} from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import {
  ANSWER_DELETED,
  ANSWER_LOST,
  ANSWER_UNCONFIRMED,
  newReadable,
  redactConversationFor,
  redactMessagesFor,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { answersWithoutLabels } from '../helpers/unlabelled-store';

/**
 * A run that failed after it answered an added message keeps that answer on its error row, which has no citations. Its
 * asker reads the row while they can read what the run read, as any answer of theirs that shows no source. A list of
 * reads that is not complete withholds only the kept answers.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const DANA = 'd00000000000000000000001';
const FAILED = 'This run took too long.';
const LOST = { content: "This answer is hidden because it used a source you don't have access to" };
type Row = ViewerMessage & Record<string, unknown>;

const settled = (readable: string[], denied: string[] = []): Readable => {
  const known = newReadable();
  for (const id of [...readable, ...denied]) known.asked.add(`i:${id}`);
  for (const id of readable) known.ids.add(id);
  return known;
};
/** What the check could not answer: asked in this read, and still unknown. */
const outage = (): Readable => ({ ...newReadable(), failed: true, askNoOne: true });

const question: Row = { _id: 'q1', sessionId: CHAT, seq: 1, messageType: 'user_query', content: 'Pay?', authorUserId: DANA };
const row = (over: Record<string, unknown> = {}): Row => ({
  _id: 'a2',
  sessionId: CHAT,
  seq: 2,
  messageType: 'error',
  content: FAILED,
  runId: 'run-1',
  requestedBy: DANA,
  citations: [],
  sourcesRead: { recordIds: ['r-1', 'r-2'], complete: true },
  sourcesGiven: undefined,
  parts: [
    { type: 'text', content: 'Carol earns 185k.', keptAnswer: true },
    { type: 'user_input', content: 'And Bob?', messageSeq: 1 } as never,
    { type: 'text', content: FAILED, isFinal: true },
  ],
  ...over,
});
const own = async (a: Row, known: Readable, opts: Record<string, unknown> = {}): Promise<Row> =>
  (await redactMessagesFor(undefined as never, viewerOf(DANA, ORG), [question, a], () => DANA, { known, ...opts }))[1] as Row;
const texts = (r: Row): unknown[] => (r.parts ?? []).map((p) => (p as { content?: unknown }).content);

describe("an answer to another person's question, by its reader's own run", () => {
  beforeEach(() => setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: sinon.stub().resolves([]) } as never));
  afterEach(() => {
    setConversationRepository();
    sinon.restore();
  });

  it('is shown though a source only the question picked could not be checked, and only while all that it read is open', async () => {
    const CARL = 'c00000000000000000000001';
    const asked: Row = { ...question, authorUserId: CARL, appliedFilters: { apps: [], kb: [{ id: 'kb-1', name: 'Plans' }] } };
    const answered: Row = { _id: 'a2', sessionId: CHAT, seq: 2, messageType: 'bot_response', content: 'Twenty days.', requestedBy: DANA, inReplyTo: 'q1', citations: [], sourcesRead: { recordIds: ['r-1'], complete: true }, sourcesGiven: { recordIds: [], complete: true } };
    const read = async (known: Readable, over: Record<string, unknown> = {}): Promise<Row> =>
      (await redactMessagesFor(undefined as never, viewerOf(DANA, ORG), [asked, { ...answered, ...over }], (m) => (m._id === 'q1' ? CARL : DANA), { known }))[1] as Row;
    const unchecked = (known: Readable): Readable => ({ ...known, askNoOne: true });

    expect((await read(unchecked(settled(['r-1'])))).content).to.equal('Twenty days.');
    // One that does not say what its run was given can't tell all its answer rests on.
    expect((await read(unchecked(settled(['r-1'])), { sourcesGiven: undefined })).answerHidden).to.deep.equal({ ...ANSWER_UNCONFIRMED });
    expect((await read(unchecked(settled([], ['r-1'])))).answerHidden).to.deep.equal({ ...ANSWER_LOST });
    expect((await read(unchecked(settled([])))).answerHidden).to.deep.equal({ ...ANSWER_UNCONFIRMED });
  });
});

describe("the answers an asker's own failed run keeps", () => {
  beforeEach(() => setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: sinon.stub().resolves([]) } as never));
  afterEach(() => {
    setConversationRepository();
    sinon.restore();
  });

  const withheld = (out: Row, marker: object, words: string): void => {
    expect(texts(out)[0]).to.be.a('string').that.includes(words);
    expect(out.parts?.[0]).to.deep.include({ answerHidden: { ...marker } });
    expect(texts(out).slice(1)).to.deep.equal(['And Bob?', FAILED]);
    expect(out.content).to.equal(FAILED);
    expect(out).to.not.have.property('answerHidden');
    expect(JSON.stringify(out)).to.not.include('185k');
  };

  /** The row as a whole, as any answer of the asker's that shows no source (`readUnshown`). */
  const hidden = (out: Row, marker: object, words: string): void => {
    expect(out).to.deep.include({ answerHidden: { ...marker }, parts: [] });
    expect(out.content).to.include(words);
    expect(JSON.stringify(out)).to.not.include('185k');
  };

  it('access kept: every part is shown', async () => {
    expect(texts(await own(row(), settled(['r-1', 'r-2'])))).to.deep.equal(['Carol earns 185k.', 'And Bob?', FAILED]);
  });

  it('a record published to its asker counts as one they can read', async () => {
    const known = settled(['r-1'], ['r-2']);
    known.published = new Set(['r-2']);
    expect(texts(await own(row(), known))[0]).to.equal('Carol earns 185k.');
  });

  it('access lost to one record the run read: the row is hidden', async () => {
    hidden(await own(row(), settled(['r-1'], ['r-2'])), ANSWER_LOST, LOST.content);
  });

  it('a deleted record: the row stays hidden, and its redaction empties the stored answer', async () => {
    hidden(await own(row(), settled(['r-1'], ['r-2'])), ANSWER_LOST, LOST.content);
    const gone = { records: new Set(['r-2']), citations: new Set<string>(), names: new Set<string>() };
    const emptied = { ...row(), ...rowWithoutRecords(row(), gone, true) } as Row;
    expect(texts(emptied)).to.deep.equal(['', 'And Bob?', FAILED]);
    hidden(await own(emptied, settled(['r-1'], ['r-2'])), ANSWER_LOST, LOST.content);
  });

  it('a deleted record says so only where nothing else closes the row, and their own run read it', async () => {
    const known = (denied: string[]) => Object.assign(settled(['r-1'], denied), { deleted: new Set(['r-2']) });
    hidden(await own(row(), known(['r-2'])), ANSWER_DELETED, 'A source it used was deleted.');
    const alsoLost = row({ sourcesRead: { recordIds: ['r-1', 'r-2', 'r-3'], complete: true } });
    hidden(await own(alsoLost, known(['r-2', 'r-3'])), ANSWER_LOST, LOST.content);
    const told = row({ sourcesRead: { recordIds: ['r-1', 'r-2'], complete: true, told: ['r-2'] } });
    hidden(await own(told, known(['r-2'])), ANSWER_LOST, LOST.content);
  });

  it("another organisation's record id answers exactly as an unknown one", async () => {
    const naming = (id: string) => row({ sourcesRead: { recordIds: ['r-1', id], complete: true } });
    const foreign = await own(naming('r-other-org'), settled(['r-1'], ['r-other-org']));
    const unknown = await own(naming('r-nowhere'), settled(['r-1'], ['r-nowhere']));
    hidden(foreign, ANSWER_LOST, LOST.content);
    expect({ ...foreign, sourcesRead: undefined }).to.deep.equal({ ...unknown, sourcesRead: undefined });
  });

  it('a check that cannot answer withholds it as unconfirmed, but not from the run that just made it', async () => {
    hidden(await own(row(), outage()), ANSWER_UNCONFIRMED, "couldn't check your access");
    const fresh = await own(row(), outage(), { fresh: (m: ViewerMessage) => m.runId === 'run-1' });
    expect(texts(fresh)[0]).to.equal('Carol earns 185k.');
    hidden(await own(row(), settled([], ['r-1', 'r-2']), { fresh: () => true }), ANSWER_LOST, LOST.content);
  });

  it('a list that is not complete, or cannot be read, leaves it unconfirmed', async () => {
    for (const sourcesRead of [{ recordIds: ['r-1'], complete: false }, 'x'])
      withheld(await own(row({ sourcesRead }), settled(['r-1'])), ANSWER_UNCONFIRMED, "couldn't check your access");
  });

  describe('on a row that comes without what its run read', () => {
    const bare = (): Row => {
      const rest = row();
      delete (rest as { sourcesRead?: unknown }).sourcesRead;
      return rest;
    };
    const LIMIT = { apps: [], recordGroups: [], records: ['r-1'] };
    const readsOfRows = sinon.stub();
    let before: ReturnType<typeof conversationExtensions>;
    beforeEach(() => {
      readsOfRows.reset();
      readsOfRows.resolves(new Map([['a2', { recordIds: ['r-1', 'r-2'], complete: true }]]));
      before = conversationExtensions();
      useConversationExtensions({ ...before, views: { ...before.views, readsOfRows } });
    });
    afterEach(() => useConversationExtensions(before));

    it("the edition is asked for it, in the asker's organization, and it never leaves with the row", async () => {
      const lost = await own(bare(), settled(['r-1'], ['r-2']));
      hidden(lost, ANSWER_LOST, LOST.content);
      expect(lost).to.not.have.property('sourcesRead');
      const kept = await own(bare(), settled(['r-1', 'r-2']));
      expect(texts(kept)[0]).to.equal('Carol earns 185k.');
      expect(kept).to.not.have.property('sourcesRead');
      sinon.assert.alwaysCalledWithExactly(readsOfRows, ORG, ['a2']);
    });

    it('a deleted record says so as on a row that comes with its list, and not for one an earlier turn told the run', async () => {
      const known = () => Object.assign(settled(['r-1'], ['r-2']), { deleted: new Set(['r-2']) });
      hidden(await own(bare(), known()), ANSWER_DELETED, 'A source it used was deleted.');
      for (const over of [{ told: ['r-2'] }, { asAgent: true, told: ['r-2'] }]) {
        readsOfRows.resolves(new Map([['a2', { recordIds: ['r-1', 'r-2'], complete: true, ...over }]]));
        hidden(await own(bare(), known()), ANSWER_LOST, LOST.content);
      }
    });

    it('a record its run read that was deleted since is told as deleted, as on a row that comes with its list', async () => {
      const known = settled(['r-1'], ['r-2']);
      known.deleted = new Set(['r-2']);
      for (const a of [row(), bare()]) {
        const out = await own(a, known);
        expect(out.answerHidden).to.deep.equal({ ...ANSWER_DELETED });
        expect(JSON.stringify(out)).to.not.include('185k');
      }
      sinon.assert.calledOnce(readsOfRows);
    });

    it('a token limited to some knowledge: an answer the run just gave is judged by it too', async () => {
      const limited = (known: Readable, opts: Parameters<typeof own>[2] = { fresh: () => true }): Promise<Row> =>
        runWithRequestContext({ rootId: 'r' }, () => {
          setContextIdentity({ userId: DANA, orgId: ORG });
          setContextKnowledgeLimit(LIMIT);
          return own(bare(), known, opts);
        });
      const lost = await limited(settled(['r-1'], ['r-2']));
      expect(lost.answerHidden).to.deep.equal({ ...ANSWER_LOST });
      expect(JSON.stringify(lost)).to.not.match(/185k|r-1|r-2/);
      expect(texts(await limited(settled(['r-1', 'r-2'])))[0]).to.equal('Carol earns 185k.');
      // Read again later, it is judged by the same records, whether or not the same limit gave it.
      for (const within of [undefined, LIMIT]) {
        readsOfRows.resolves(new Map([['a2', { recordIds: ['r-1', 'r-2'], complete: true, ...(within && { within }) }]]));
        expect(texts(await limited(settled(['r-1', 'r-2']), {}))[0]).to.equal('Carol earns 185k.');
        expect(JSON.stringify(await limited(settled(['r-1'], ['r-2']), {}))).to.not.match(/185k|r-1|r-2/);
      }
      // One that read nothing still says nothing of where it came from.
      readsOfRows.resolves(new Map([['a2', { recordIds: [], complete: true }]]));
      expect((await limited(settled(['r-1', 'r-2']), {})).answerHidden).to.deep.equal({ ...ANSWER_LOST });
    });

    it('a failure to answer fails the check', async () => {
      readsOfRows.rejects(new Error('store down'));
      expect(await own(bare(), settled(['r-1', 'r-2'])).then(() => false, () => true)).to.equal(true);
    });

    it('it is asked for no other row', async () => {
      await own(row(), settled(['r-1', 'r-2']));
      await own({ ...bare(), parts: [{ type: 'text', content: FAILED, isFinal: true }] }, settled([]));
      sinon.assert.notCalled(readsOfRows);
    });
  });

  it('a run that read no record has none to lose', async () => {
    expect(texts(await own(row({ sourcesRead: undefined }), outage()))[0]).to.equal('Carol earns 185k.');
  });

  it("the asker's own live item is theirs", async () => {
    const live = row({ sourcesRead: { recordIds: ['live:x', 'r-1'], complete: true } });
    expect(texts(await own(live, settled(['r-1'])))[0]).to.equal('Carol earns 185k.');
  });

  it('a row saved before answers were marked is judged the same way', async () => {
    const before = row({ parts: [{ type: 'text', content: 'Let me look.' }, { type: 'text', content: FAILED, isFinal: true }] });
    expect(await own(before, settled(['r-1', 'r-2']))).to.deep.equal(before);
    hidden(await own(before, settled([], ['r-1', 'r-2'])), ANSWER_LOST, LOST.content);
  });

  it('a finished run whose last answer came back empty: the answer before it is judged by what it cites', async () => {
    const empty = row({
      messageType: 'bot_response',
      content: 'Nothing came back.',
      citations: [{ citationId: 'c1', citationData: { metadata: { recordId: 'r-1' } } }],
      parts: [
        { type: 'text', content: 'Carol earns 185k [1].' },
        { type: 'user_input', content: 'And Bob?', messageSeq: 1 },
        { type: 'text', content: 'Nothing came back.', isFinal: true },
      ],
    });
    expect(texts(await own(empty, settled(['r-1', 'r-2'])))).to.deep.equal([
      'Carol earns 185k [1].',
      'And Bob?',
      'Nothing came back.',
    ]);
    const hidden = await own(empty, settled(['r-2'], ['r-1']));
    expect(hidden['answerHidden']).to.deep.equal({ ...ANSWER_LOST });
    expect(JSON.stringify(hidden)).to.not.include('Carol');
  });

  it('a copy of the row is judged as the row is', async () => {
    const copy = { ...stripMessageForCopy(row()), _id: 'a2', sessionId: CHAT, seq: 2 } as unknown as Row;
    hidden(await own(copy, settled(['r-1'], ['r-2'])), ANSWER_LOST, LOST.content);
  });

  it('a conversation read withholds it too, and names no record', async () => {
    const chat = { _id: CHAT, orgId: ORG, userId: DANA, initiator: DANA, messages: [question, row()] };
    const read = async (known: Readable): Promise<Row> =>
      (await redactConversationFor(undefined as never, viewerOf(DANA, ORG), chat, { known })).messages[1] as Row;
    const out = await read(settled(['r-1'], ['r-2']));
    hidden(out, ANSWER_LOST, LOST.content);
    expect(out).to.not.have.property('sourcesRead');
    expect(texts(await read(settled(['r-1', 'r-2'])))[0]).to.equal('Carol earns 185k.');
  });
});
