import { expect } from 'chai';
import sinon from 'sinon';
import { envGuard } from '../../helpers/env-guard';
import { MongoPartRegistry } from '../../../src/libs/repositories/agent-harness/memory-parts/mongo';
import {
  AgentMemoryPartHolderModel,
  AgentMemoryPartModel,
} from '../../../src/libs/repositories/agent-harness/memory-parts/schema/memory-parts.schema';
import { registrationOf } from '../../../src/modules/agent-harness/domain/memory-parts';

/** A standalone MongoDB (no transactions): the holder write and a concurrent first insert of the same holder. */
describe('MongoPartRegistry on a standalone server (review of #8109)', () => {
  const env = envGuard();
  beforeEach(() => {
    env.snapshot();
    process.env.REPLICA_SET_AVAILABLE = 'false';
  });
  afterEach(() => {
    sinon.restore();
    env.restore();
  });
  const lean = <T>(value: T) => ({ lean: () => Promise.resolve(value) });
  const item = registrationOf('s', 'author', { messageId: 'm', messageType: 'user_query', content: 'v2', createdAt: 1 }, {
    contentRev: 2,
    suspended: false,
    projectId: null,
    agentKey: null,
  })!;

  const run = async (storedRev: number) => {
    sinon.stub(AgentMemoryPartHolderModel, 'find').returns({ session: () => lean([]) } as never);
    sinon.stub(AgentMemoryPartModel, 'bulkWrite').resolves({} as never);
    sinon.stub(AgentMemoryPartModel, 'find').returns(lean([]) as never);
    const replace = sinon.stub(AgentMemoryPartHolderModel, 'findOneAndReplace');
    replace.onFirstCall().returns({ lean: () => Promise.reject(Object.assign(new Error('E11000'), { code: 11000 })) } as never);
    replace.returns(lean(null) as never);
    sinon.stub(AgentMemoryPartHolderModel, 'distinct').returns({ session: () => Promise.resolve([]) } as never);
    sinon.stub(AgentMemoryPartModel, 'findOneAndDelete').returns(lean(null) as never);
    sinon.stub(AgentMemoryPartHolderModel, 'findById').returns(lean({ contentRev: storedRev }) as never);
    await new MongoPartRegistry().putHolders('o', [item]);
    return replace.callCount;
  };

  it('a collision with a holder an older put just inserted is retried, so the later revision is written', async () => {
    expect(await run(1)).to.equal(2);
  });

  it('a current holder whose content went missing gets its content back, and its holder is rewritten by revision', async () => {
    const stored = { ...item.holder, contentKey: item.part.contentKey };
    const bulk = sinon.stub(AgentMemoryPartModel, 'bulkWrite').resolves({} as never);
    sinon.stub(AgentMemoryPartModel, 'find').returns(lean([]) as never); // its content row is gone
    const replace = sinon.stub(AgentMemoryPartHolderModel, 'findOneAndReplace').returns(lean(stored) as never);
    await new MongoPartRegistry().putHolders('o', [item], [stored]);
    // The rewrite drops a concurrent repair's claim, so that repair cannot delete the holder whose content came back;
    // guarded by revision, it never overwrites a newer registration.
    expect(replace.calledOnce).to.equal(true);
    expect(replace.firstCall.args[0]).to.deep.include({ contentRev: { $lte: item.holder.contentRev } });
    expect(bulk.called).to.equal(true);
  });

  it('a removal cleans the content the deleted holder names now, not the one it named when read', async () => {
    // Read naming K1; a put moved the holder to K2 before the delete.
    sinon.stub(AgentMemoryPartHolderModel, 'find').returns({ session: () => lean([{ _id: 'o:s:m', contentKey: 'K1' }]) } as never);
    sinon.stub(AgentMemoryPartHolderModel, 'findOneAndDelete').returns(lean({ _id: 'o:s:m', contentKey: 'K2' }) as never);
    sinon.stub(AgentMemoryPartHolderModel, 'deleteMany').resolves({ deletedCount: 1 } as never);
    const asked: unknown[] = [];
    sinon.stub(AgentMemoryPartHolderModel, 'distinct').callsFake(((_f: string, q: { contentKey: { $in: string[] } }) => {
      asked.push(...q.contentKey.$in);
      return { session: () => Promise.resolve(['K1', 'K2']) };
    }) as never);
    expect(await new MongoPartRegistry().removeHolders('o', 's')).to.equal(1);
    expect(asked).to.include('K2');
  });

  it('a collision with a holder at a later revision is the stale write: not retried', async () => {
    expect(await run(3)).to.equal(1);
  });
});
