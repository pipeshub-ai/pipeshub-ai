import { expect } from 'chai';
import sinon from 'sinon';
import { MongoServerError } from 'mongodb';
import {
  OWN_PROJECT_CHATS_INDEX,
  PROJECT_LIST_INDEX,
  SHARED_PROJECT_CHATS_INDEX,
  forgetMissingIndexWarnings,
  readWithHint,
  type ListIndex,
} from '../../../src/libs/repositories/conversation/list/mongo-hints';
import { Logger } from '../../../src/libs/services/logger.service';

const NOT_BUILT = 'A chat list index is not built yet: lists read without it';
const ids = { orgId: '64b000000000000000000001', projectId: '64b000000000000000000002' };

/** A read that fails as MongoDB does when it is sent a hint the collection has no index for. */
const missingIndexRead = () =>
  sinon.spy(async (options: { hint?: ListIndex }): Promise<string> => {
    if (options.hint !== undefined) {
      throw new MongoServerError({
        errmsg: 'error processing query: ns=chat.chatsessions planner returned error :: caused by :: hint provided does not correspond to an existing index',
        code: 2,
      });
    }
    return 'rows';
  });

describe('libs/repositories/conversation/list/mongo-hints: readWithHint', () => {
  let warn: sinon.SinonStub;
  beforeEach(() => {
    forgetMissingIndexWarnings();
    warn = sinon.stub(Logger.prototype, 'warn');
  });
  afterEach(() => {
    warn.restore();
    forgetMissingIndexWarnings();
  });
  const notBuiltLines = () => warn.getCalls().filter((c) => c.args[0] === NOT_BUILT);

  it('reads again without the hint while its index is missing, and says so once for that index however often', async () => {
    const read = missingIndexRead();
    for (let i = 0; i < 3; i++) {
      expect(await readWithHint(OWN_PROJECT_CHATS_INDEX, read, ids)).to.equal('rows');
    }
    // The scenario: each list was sent the hint, refused, and read once more without it.
    expect(read.getCalls().map((c) => c.args[0])).to.deep.equal([
      { hint: OWN_PROJECT_CHATS_INDEX }, {},
      { hint: OWN_PROJECT_CHATS_INDEX }, {},
      { hint: OWN_PROJECT_CHATS_INDEX }, {},
    ]);
    expect(notBuiltLines().map((c) => c.args[1])).to.deep.equal([
      { index: 'userId_1_projectId_1_orgId_1_isDeleted_1_lastActivityAt_-1__id_-1', org_id: ids.orgId, project_id: ids.projectId },
    ]);
  });

  it('says so again for a second missing index, once, and not again for the first', async () => {
    const read = missingIndexRead();
    await readWithHint(OWN_PROJECT_CHATS_INDEX, read, ids);
    await readWithHint(SHARED_PROJECT_CHATS_INDEX, read, ids);
    await readWithHint(SHARED_PROJECT_CHATS_INDEX, read, ids);
    await readWithHint(PROJECT_LIST_INDEX, read, { orgId: ids.orgId });
    await readWithHint(OWN_PROJECT_CHATS_INDEX, read, ids);
    expect(read.callCount, 'each read sent with its hint and again without').to.equal(10);
    expect(notBuiltLines().map((c) => c.args[1])).to.deep.equal([
      { index: 'userId_1_projectId_1_orgId_1_isDeleted_1_lastActivityAt_-1__id_-1', org_id: ids.orgId, project_id: ids.projectId },
      { index: 'project_shared_chats', org_id: ids.orgId, project_id: ids.projectId },
      { index: 'projectId_1_orgId_1_isDeleted_1_lastActivityAt_-1__id_-1', org_id: ids.orgId },
    ]);
  });

  it('throws any other error as it is, after one read, and says nothing about an index', async () => {
    const timedOut = new MongoServerError({ errmsg: 'operation exceeded time limit', code: 50 });
    const read = sinon.spy((async () => {
      throw timedOut;
    }) as (options: { hint?: ListIndex }) => Promise<string>);
    let thrown: unknown;
    try {
      await readWithHint(SHARED_PROJECT_CHATS_INDEX, read, ids);
    } catch (error) {
      thrown = error;
    }
    // The scenario: the hinted read was sent and failed for a reason of its own.
    expect(read.getCalls().map((c) => c.args[0])).to.deep.equal([{ hint: SHARED_PROJECT_CHATS_INDEX }]);
    expect(thrown).to.equal(timedOut);
    expect(warn.callCount).to.equal(0);
  });

  it('reads once, without a hint, when it is given none', async () => {
    const read = missingIndexRead();
    expect(await readWithHint(undefined, read, ids)).to.equal('rows');
    expect(read.getCalls().map((c) => c.args[0])).to.deep.equal([{}]);
    expect(warn.callCount).to.equal(0);
  });
});
