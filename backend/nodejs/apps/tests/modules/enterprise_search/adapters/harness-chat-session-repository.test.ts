import { expect } from 'chai';
import sinon from 'sinon';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import { HarnessChatSessionRepository } from '../../../../src/libs/repositories/agent-harness/chat-session-repository/mongo';
import { HarnessChatTitles } from '../../../../src/libs/repositories/agent-harness/audit-names/mongo';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';

describe('HarnessChatSessionRepository', () => {
  afterEach(() => sinon.restore());

  it('loads a pinned execution binding with the complete authority predicate', async () => {
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
      agentKey: 'research-agent',
    };
    const lean = sinon.stub().resolves({ harnessVersion: 'durable-v1' });
    const select = sinon.stub().returns({ lean });
    const find = sinon
      .stub(ChatSession, 'findOne')
      .returns({ select } as never);

    expect(
      await new HarnessChatSessionRepository().findExecutionBinding(scope),
    ).to.deep.equal({ ...scope, harnessVersion: 'durable-v1' });
    expect(
      find.calledOnceWithExactly({
        _id: scope.sessionId,
        orgId: scope.orgId,
        userId: scope.actorId,
        agentKey: scope.agentKey,
        sessionType: 'agent',
        isDeleted: false,
      }),
    ).to.equal(true);
    expect(select.calledWith('+sessionType +harnessVersion')).to.equal(true);
  });

  it('binds and pins the version with tenant, owner, type, agent and deletion checks in one predicate', async () => {
    const lean = sinon.stub().resolves({
      _id: 'ignored',
      userId: '507f191e810c19729de860ea',
      isShared: true,
      sharedWith: [{ userId: 'u2', accessLevel: 'read' }],
      nextSeq: 4,
      harnessLedger: { seq: 4, digest: 'd4', _id: 'junk' },
      rev: 9,
    });
    const select = sinon.stub().returns({ lean });
    const update = sinon
      .stub(ChatSession, 'findOneAndUpdate')
      .returns({ select } as never);
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
      agentKey: 'research-agent',
    };

    const tx = { id: 'tx' };
    expect(
      await new HarnessChatSessionRepository().bindDurableSession(
        scope,
        1_000,
        tx as never,
      ),
    ).to.deep.equal({
      ownerId: scope.actorId,
      shared: true,
      // Its session names no hand-over: the turn's history need not look for one.
      neverHandedOver: true,
      // Shared with someone as the turn starts: its run is given the earlier answers only.
      readByOthers: true,
      // PERF-E3: what the turn's write needs, so it does not read the session again.
      accounted: { lastSeq: 4, ledger: { seq: 4, digest: 'd4' }, rev: 9 },
    });

    const [filter, mutation, options] = update.firstCall.args;
    expect(filter).to.include({
      _id: scope.sessionId,
      orgId: scope.orgId,
      userId: scope.actorId,
      agentKey: scope.agentKey,
      sessionType: 'agent',
      isDeleted: false,
    });
    expect(filter!.$or).to.deep.equal([
      { harnessVersion: { $exists: false } },
      { harnessVersion: 'durable-v1' },
    ]);
    expect(mutation).to.deep.equal({
      $set: {
        harnessVersion: 'durable-v1',
        status: 'Inprogress',
        lastActivityAt: 1_000,
      },
      // The run that took the chat before is not the last one any more.
      $unset: { activeRunId: 1 },
    });
    expect(options).to.deep.equal({ returnDocument: 'after', session: tx });
    expect(
      select.calledWith('+sessionType +harnessVersion +nextSeq +harnessLedger userId isShared sharedWith projectVisibility rev metadata'),
    ).to.equal(true);
  });

  it('says whether others read the chat as the turn starts: shared now, or open to its project', async () => {
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
    };
    const bound = async (session: Record<string, unknown>): Promise<boolean | undefined> => {
      sinon.restore();
      const lean = sinon.stub().resolves({ userId: scope.actorId, rev: 1, ...session });
      sinon.stub(ChatSession, 'findOneAndUpdate').returns({ select: sinon.stub().returns({ lean }) } as never);
      return (await new HarnessChatSessionRepository().bindDurableSession(scope, 1_000, { id: 'tx' } as never))
        ?.readByOthers;
    };
    expect(await bound({ projectId: 'p1', projectVisibility: 'project' })).to.equal(true);
    expect(await bound({ isShared: true, sharedWith: [{ userId: 'u2', accessLevel: 'read' }] })).to.equal(true);
    expect(await bound({})).to.equal(false);
    expect(await bound({ projectId: 'p1', projectVisibility: 'private' })).to.equal(false);
    // Unshared, its share rows kept: nobody can read it.
    expect(await bound({ isShared: false, sharedWith: [{ userId: 'u2', accessLevel: 'read' }] })).to.equal(false);
  });

  it('a chat handed over: its owner was not its first, or got it back, and some of its turns may be somebody else\'s', async () => {
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
    };
    const read = async (from: string[]) => {
      sinon.restore();
      const session = { userId: scope.actorId, metadata: { handedOver: from.map((by, i) => ({ from: by, seq: i + 1 })) } };
      const query = { select: sinon.stub().returns({ lean: sinon.stub().resolves(session) }) };
      sinon.stub(ChatSession, 'findOneAndUpdate').returns(query as never);
      sinon.stub(ChatSession, 'findOne').returns(query as never);
      const repo = new HarnessChatSessionRepository();
      const bound = await repo.bindDurableSession(scope, 1_000, { id: 'tx' } as never);
      const access = await repo.findStreamAccess(scope);
      return { shared: bound?.shared, takenOver: bound?.takenOver, seen: access?.takenOver };
    };
    expect(await read(['someone'])).to.deep.equal({ shared: true, takenOver: true, seen: true });
    expect(await read([scope.actorId, 'someone'])).to.deep.equal({ shared: true, takenOver: undefined, seen: undefined });
    expect(await read([])).to.deep.equal({ shared: false, takenOver: undefined, seen: undefined });
  });

  it('only a session with no hand-over key at all is said to have had one owner: an odd or empty one is still looked up', async () => {
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
    };
    const said = async (metadata: unknown): Promise<boolean | undefined> => {
      sinon.restore();
      const lean = sinon.stub().resolves({ userId: scope.actorId, metadata });
      sinon.stub(ChatSession, 'findOneAndUpdate').returns({ select: sinon.stub().returns({ lean }) } as never);
      return (await new HarnessChatSessionRepository().bindDurableSession(scope, 1_000, { id: 'tx' } as never))
        ?.neverHandedOver;
    };
    for (const none of [undefined, null, {}, { other: 1 }]) expect(await said(none), JSON.stringify(none)).to.equal(true);
    for (const kept of [null, [], 'odd', {}, 0, [{ from: 'someone', seq: 1 }]])
      expect(await said({ handedOver: kept }), JSON.stringify(kept)).to.equal(undefined);
  });

  it('says whether others read the chat now, from the primary, only for a live chat of the org', async () => {
    const orgId = '507f1f77bcf86cd799439011';
    const sessionId = '507f1f77bcf86cd799439012';
    let row: object | null = null;
    const read = sinon.stub().returns({ lean: async () => row });
    const find = sinon.stub(ChatSession, 'findOne').returns({ select: () => ({ read }) } as never);
    const chats = new HarnessChatSessionRepository();
    for (const [stored, expected] of [
      [null, null],
      [{}, false],
      [{ isShared: true, sharedWith: [] }, false],
      [{ isShared: true, sharedWith: [{ userId: 'u2', accessLevel: 'read' }] }, true],
      [{ projectVisibility: 'project' }, true],
    ] as const) {
      row = stored;
      expect(await chats.readByOthers(orgId, sessionId), JSON.stringify(stored)).to.equal(expected);
    }
    for (const [asked] of find.args) expect(asked).to.deep.equal({ _id: sessionId, orgId, isDeleted: false });
    expect(read.alwaysCalledWithExactly('primary')).to.equal(true);
    find.resetHistory();
    expect(await chats.readByOthers('not-an-org', sessionId)).to.equal(null);
    expect(find.called).to.equal(false);
  });

  it('CA-5: binds a collaborator only through a write share of a shared session, in the transaction', async () => {
    const lean = sinon.stub().resolves({
      userId: 'owner-1',
      isShared: true,
      sharedWith: [{ userId: '507f191e810c19729de860eb', accessLevel: 'write' }],
    });
    const update = sinon
      .stub(ChatSession, 'findOneAndUpdate')
      .returns({ select: sinon.stub().returns({ lean }) } as never);
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860eb',
      sessionId: '507f1f77bcf86cd799439012',
    };
    const tx = { id: 'tx' };
    expect(
      await new HarnessChatSessionRepository().bindDurableSession(
        scope,
        1_000,
        tx as never,
        'collaborator',
      ),
    ).to.deep.equal({ ownerId: 'owner-1', shared: true, neverHandedOver: true, readByOthers: true, accounted: { lastSeq: 0, ledger: null, rev: 0 } });
    const [filter, , options] = update.firstCall.args;
    expect(filter).to.not.have.property('userId');
    expect(filter).to.include({ isShared: true, isDeleted: false });
    expect(filter!.sharedWith).to.deep.equal({
      $elemMatch: { userId: scope.actorId, accessLevel: 'write' },
    });
    expect(options).to.deep.equal({ returnDocument: 'after', session: tx });
  });

  it('fails closed before querying for malformed authority identifiers', async () => {
    const update = sinon.stub(ChatSession, 'findOneAndUpdate');
    const result = await new HarnessChatSessionRepository().bindDurableSession(
      {
        orgId: 'org-from-request-body',
        actorId: 'user-from-request-body',
        sessionId: 'invalid',
        agentKey: 'agent',
      },
      1_000,
      {} as never,
    );
    expect(result).to.equal(null);
    expect(update.called).to.equal(false);
  });

  it('binds built-in chat sessions by owner and chat type', async () => {
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
    };
    const lean = sinon.stub().resolves({ harnessVersion: 'durable-v1' });
    const select = sinon.stub().returns({ lean });
    const find = sinon
      .stub(ChatSession, 'findOne')
      .returns({ select } as never);

    expect(
      await new HarnessChatSessionRepository().findExecutionBinding(scope),
    ).to.deep.equal({ ...scope, harnessVersion: 'durable-v1' });
    expect(find.firstCall.args[0]).to.deep.equal({
      _id: scope.sessionId,
      orgId: scope.orgId,
      userId: scope.actorId,
      sessionType: 'chat',
      isDeleted: false,
    });
  });

  it('does not distinguish unauthorized, deleted, and version-conflicting sessions', async () => {
    const lean = sinon.stub().resolves(null);
    sinon.stub(ChatSession, 'findOneAndUpdate').returns({
      select: sinon.stub().returns({ lean }),
    } as never);
    const result = await new HarnessChatSessionRepository().bindDurableSession(
      {
        orgId: '507f1f77bcf86cd799439011',
        actorId: '507f191e810c19729de860ea',
        sessionId: '507f1f77bcf86cd799439012',
        agentKey: 'agent',
      },
      1_000,
      {} as never,
    );
    expect(result).to.equal(null);
  });

  it('creates an agent session pinned to durable-v1 inside the caller transaction', async () => {
    const create = sinon.stub(ChatSession, 'create').resolves([] as never);
    const tx = { id: 'tx' };
    await new HarnessChatSessionRepository().createDurableSession(
      {
        orgId: '507f1f77bcf86cd799439011',
        actorId: '507f191e810c19729de860ea',
        sessionId: '507f1f77bcf86cd799439012',
        agentKey: 'research-agent',
        title: 'hello',
        model: { chatMode: 'auto' },
        now: 5,
      },
      tx as never,
    );
    const [documents, options] = create.firstCall.args as unknown as [
      Array<Record<string, unknown>>,
      Record<string, unknown>,
    ];
    expect(documents[0]).to.include({
      _id: '507f1f77bcf86cd799439012',
      userId: '507f191e810c19729de860ea',
      sessionType: 'agent',
      agentKey: 'research-agent',
      conversationSource: 'agent_chat',
      harnessVersion: 'durable-v1',
      status: 'Inprogress',
    });
    expect(options).to.deep.equal({ session: tx, ordered: true });
  });

  describe('findStreamAccess', () => {
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
    };
    const stubFind = (row: unknown) => {
      const lean = sinon.stub().resolves(row);
      const select = sinon.stub().returns({ lean });
      return sinon.stub(ChatSession, 'findOne').returns({ select } as never);
    };

    it('admits the owner or a user the session is shared with, in the org, durable sessions only', async () => {
      const find = stubFind({ userId: scope.actorId, title: 'Plan' });
      expect(
        await new HarnessChatSessionRepository().findStreamAccess(scope),
      ).to.deep.equal({ audience: 'owner', title: 'Plan' });
      expect(find.firstCall.args[0]).to.deep.equal({
        _id: scope.sessionId,
        orgId: scope.orgId,
        sessionType: 'chat',
        isDeleted: false,
        harnessVersion: 'durable-v1',
        $or: [
          { userId: scope.actorId },
          { isShared: true, 'sharedWith.userId': scope.actorId },
        ],
      });
    });

    it('marks a non-owner reader as shared, without the title, and scopes agent sessions to the agent', async () => {
      // A member's view of the title may differ from the owner's ("From now on"): the stream leaves it to their app.
      const find = stubFind({ userId: '507f191e810c19729de860ff', title: 'Plan' });
      expect(
        await new HarnessChatSessionRepository().findStreamAccess({
          ...scope,
          agentKey: 'research-agent',
        }),
      ).to.deep.equal({ audience: 'shared' });
      expect(find.firstCall.args[0]).to.include({
        agentKey: 'research-agent',
        sessionType: 'agent',
      });
    });

    it('returns null for an unknown session or malformed ids', async () => {
      const find = stubFind(null);
      const repository = new HarnessChatSessionRepository();
      expect(await repository.findStreamAccess(scope)).to.equal(null);
      expect(
        await repository.findStreamAccess({ ...scope, actorId: 'nope' }),
      ).to.equal(null);
      expect(find.calledOnce).to.equal(true);
    });
  });

  describe('chat titles for a person (BUG-H1)', () => {
    const orgId = '507f1f77bcf86cd799439011';
    const chatId = '507f1f77bcf86cd799439012';
    const stubFind = (rows: unknown[]) => {
      const lean = sinon.stub().resolves(rows);
      const select = sinon.stub().returns({ lean });
      sinon.stub(ChatSession, 'find').returns({ select } as never);
      return select;
    };

    it('an admin page gets the titles as stored; a person gets them through the view, with what it reads', async () => {
      const select = stubFind([{ _id: chatId, title: 'Plan', userId: 'owner' }]);
      const view = sinon.stub().returns(undefined);
      const reader = new HarnessChatTitles(view);
      expect([...(await reader.titles(orgId, [chatId]))]).to.deep.equal([[chatId, 'Plan']]);
      expect(select.firstCall.args[0]).to.equal('title');
      expect([...(await reader.titles(orgId, [chatId], 'late'))]).to.deep.equal([[chatId, '']]);
      expect(view.firstCall.args).to.deep.equal(['Plan', { _id: chatId, title: 'Plan', userId: 'owner' }, 'late']);
      expect(select.secondCall.args[0]).to.equal('-activeRun -conversationErrors -compactedSummary -metadata');
    });
  });

  describe('placement', () => {
    const scope = {
      orgId: '507f1f77bcf86cd799439011',
      actorId: '507f191e810c19729de860ea',
      sessionId: '507f1f77bcf86cd799439012',
    };
    const place = async (session: Record<string, unknown>, rows: unknown[]) => {
      sinon.restore();
      const lean = sinon.stub().resolves(session);
      sinon.stub(ChatSession, 'findOne').returns({ select: sinon.stub().returns({ lean }) } as never);
      const listMessages = sinon.stub().resolves(rows);
      setConversationRepository({ listMessages } as never);
      try {
        return { placement: await new HarnessChatSessionRepository().placement(scope), listMessages };
      } finally {
        setConversationRepository();
      }
    };

    it('an unpinned chat with nothing answered yet (a group chat made empty) is unanswered', async () => {
      const { placement, listMessages } = await place({}, []);
      expect(placement).to.deep.equal({ inProject: false, durable: false, unanswered: true });
      expect(listMessages.firstCall.args[0]).to.equal(scope.sessionId);
      expect(listMessages.firstCall.args[1]).to.deep.include({ orgId: scope.orgId, limit: 1, messageTypes: ['bot_response', 'error'] });
    });

    it('an answer, or a pin either way, makes it no longer unanswered', async () => {
      expect((await place({}, [{ messageType: 'bot_response' }])).placement).to.deep.equal({ inProject: false, durable: false });
      expect((await place({ harnessVersion: 'legacy' }, [])).placement).to.deep.equal({ inProject: false, durable: false });
      const durable = await place({ harnessVersion: 'durable-v1' }, []);
      expect(durable.placement).to.deep.equal({ inProject: false, durable: true });
      expect(durable.listMessages.called).to.equal(false);
    });
  });
});
