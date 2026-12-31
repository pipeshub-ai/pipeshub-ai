import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { newestMatchingAnswers } from '../../../src/libs/repositories/conversation/list/mongo';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';

describe('libs/repositories/conversation/list/mongo: newestMatchingAnswers', () => {
  afterEach(() => sinon.restore());

  const oid = (n: number): Types.ObjectId => new Types.ObjectId(n.toString(16).padStart(24, '0'));
  interface Row { _id: Types.ObjectId; sessionId: Types.ObjectId; seq: number }

  /** The collection, newest first, as `find` reads it here; counts the rows it hands out. */
  const collection = (rows: Row[]): { read: number } => {
    const count = { read: 0 };
    sinon.stub(ChatSessionMessage, 'find').callsFake(((filter: { $and?: Array<Record<string, { $nin?: unknown[]; $lt?: unknown }>> }) => {
      const without = new Set<string>();
      let before = Infinity;
      for (const { sessionId, _id } of filter.$and ?? []) {
        for (const id of sessionId?.$nin ?? []) without.add(String(id));
        if (_id?.$lt) before = parseInt(String(_id.$lt), 16);
      }
      let matching = rows.filter((r) => !without.has(String(r.sessionId)) && parseInt(String(r._id), 16) < before);
      const query = {
        sort: () => query,
        select: () => query,
        lean: () => query,
        limit: (n: number) => ((matching = matching.slice(0, n)), query),
        exec: async () => ((count.read += matching.length), matching),
        cursor: async function* () {
          for (const row of matching) {
            count.read += 1;
            yield row;
          }
        },
      };
      return query;
    }) as never);
    return count;
  };

  it('gives the newest of each chat without reading a chat full of matches to its end', async () => {
    const [full, older] = [oid(1), oid(2)];
    const rows = Array.from({ length: 5000 }, (_, i): Row => ({ _id: oid(9000 - i), sessionId: full, seq: 5000 - i }));
    rows.push({ _id: oid(20), sessionId: older, seq: 2 }, { _id: oid(10), sessionId: older, seq: 1 });
    const count = collection(rows);
    const found = await newestMatchingAnswers({}, { answers: 200, answersPerSession: 3 });
    expect(found.map((a) => [a.sessionId, a.seq])).to.deep.equal([
      [String(full), 5000], [String(full), 4999], [String(full), 4998], [String(older), 2], [String(older), 1],
    ]);
    expect(count.read).to.be.at.most(400);
  });

  it('stops at the number of answers asked for', async () => {
    collection(Array.from({ length: 50 }, (_, i): Row => ({ _id: oid(100 - i), sessionId: oid(1 + (i % 10)), seq: 100 - i })));
    const found = await newestMatchingAnswers({}, { answers: 12, answersPerSession: 2 });
    expect(found.map((a) => a.seq)).to.deep.equal(Array.from({ length: 12 }, (_, i) => 100 - i));
    expect(await newestMatchingAnswers({}, { answers: 0, answersPerSession: 2 })).to.deep.equal([]);
  });
});
