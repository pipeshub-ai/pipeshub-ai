import { expect } from 'chai';
import sinon from 'sinon';
import { MongoPartRegistry } from '../../../src/libs/repositories/agent-harness/memory-parts/mongo';
import {
  AgentMemoryPartHolderModel,
  AgentMemoryPartModel,
} from '../../../src/libs/repositories/agent-harness/memory-parts/schema/memory-parts.schema';
import { registrationOf } from '../../../src/modules/agent-harness/domain/memory-parts';

/** A standalone MongoDB (no transactions): the holder write and a concurrent first insert of the same holder. */
describe('MongoPartRegistry on a standalone server (review of #8109)', () => {
  const env = process.env.REPLICA_SET_AVAILABLE;
  beforeEach(() => {
    process.env.REPLICA_SET_AVAILABLE = 'false';
  });
  afterEach(() => {
    sinon.restore();
    if (env === undefined) delete process.env.REPLICA_SET_AVAILABLE;
    else process.env.REPLICA_SET_AVAILABLE = env;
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

  it('a current holder whose content went missing gets its content back, and its holder is not written', async () => {
    const stored = { ...item.holder, contentKey: item.part.contentKey };
    const bulk = sinon.stub(AgentMemoryPartModel, 'bulkWrite').resolves({} as never);
    sinon.stub(AgentMemoryPartModel, 'find').returns(lean([]) as never); // its content row is gone
    const replace = sinon.stub(AgentMemoryPartHolderModel, 'findOneAndReplace');
    await new MongoPartRegistry().putHolders('o', [item], [stored]);
    expect(replace.called, 'the holder, possibly replaced since by a newer registration, is left alone').to.equal(false);
    expect(bulk.calledOnce).to.equal(true);
  });

  it('a collision with a holder at a later revision is the stale write: not retried', async () => {
    expect(await run(3)).to.equal(1);
  });
});
