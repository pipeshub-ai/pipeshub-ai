import { expect } from 'chai';
import sinon from 'sinon';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import {
  ANSWER_LOST,
  newReadable,
  redactMessagesFor,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction';

/**
 * A saved citation of a record holds the record's address at its source, and the answer may link it. Both are given
 * only to a reader who can open the record now.
 */

const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const DANA = 'd00000000000000000000001';
const CARL = 'c00000000000000000000001';
const TICKET = 'https://acme.atlassian.net/browse/KAN-1';
type Row = ViewerMessage & Record<string, unknown>;

const checked = (readable: string[], denied: string[] = []): Readable => {
  const known = newReadable();
  for (const id of [...readable, ...denied]) known.asked.add(`i:${id}`);
  for (const id of readable) known.ids.add(id);
  return known;
};

/** Answers that keep no label: a row at every place asked for. */
const listLabelledAnswers = (_org: string, _chat: string, maxSeq: number) => Promise.resolve(Array.from({ length: maxSeq + 1 }, (_, seq) => ({ seq })));

const question: Row = { _id: 'q1', sessionId: CHAT, seq: 1, messageType: 'user_query', content: 'Which is late?', authorUserId: DANA };
const answer: Row = {
  _id: 'a2',
  sessionId: CHAT,
  seq: 2,
  messageType: 'bot_response',
  content: `[KAN-1](${TICKET}) is late.`,
  requestedBy: DANA,
  inReplyTo: 'q1',
  citations: [
    {
      citationId: 'c1',
      citationData: {
        _id: 'c1',
        content: 'type TICKET',
        chunkIndex: 1,
        citationType: 'vectordb|document',
        metadata: { recordId: 'r-1', recordName: '[KAN-1] Task', connector: 'JIRA', blockType: 'listed_facts', webUrl: TICKET, orgId: ORG },
      },
    },
  ] as never,
  sourcesRead: { recordIds: ['r-1'], complete: true },
  sourcesGiven: { recordIds: [], complete: true },
};

describe("a cited record's address at its source", () => {
  beforeEach(() => setConversationRepository({ listLabelledAnswers, listRedactedRecordIds: sinon.stub().resolves([]) } as never));
  afterEach(() => {
    setConversationRepository();
    sinon.restore();
  });

  const read = async (reader: string, known: Readable): Promise<Row> =>
    (await redactMessagesFor(undefined as never, viewerOf(reader, ORG), [question, answer], () => DANA, { known }))[1] as Row;

  for (const [who, reader] of [['the person who asked', DANA], ['another reader of the chat', CARL]] as const) {
    it(`is given to ${who} while they can open the record`, async () => {
      const row = await read(reader, checked(['r-1']));
      expect(row.answerHidden).to.equal(undefined);
      expect(JSON.stringify(row.citations)).to.include(TICKET);
    });

    it(`is not sent to ${who} once they lost access to the record`, async () => {
      const row = await read(reader, checked([], ['r-1']));
      expect(row.answerHidden).to.deep.equal({ ...ANSWER_LOST });
      expect(JSON.stringify(row)).to.not.include('atlassian').and.not.include('KAN-1');
    });
  }
});
