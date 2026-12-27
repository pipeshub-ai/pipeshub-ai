import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import { checkFileAccess } from '../../../../src/modules/projects/services/project-access-mark';
import {
  PROJECT_FILE_ACCESS_NOT_ENDED,
  ProjectFileAccessService,
} from '../../../../src/modules/user_management/services/project-file-access.service';

const ORG = 'org-1';
const U = 'u-1';
const HEIR = 'admin-1';
const READ_AT = 1700000000000;
const TAKEN = [{ id: 'kb-x', role: 'OWNER', listed: true }];
const config = {
  connectorBackend: 'http://connectors:8088',
  jwtSecret: 'user-secret',
  scopedJwtSecret: 'scoped-secret',
};

type Call = { uri: string; body: string; headers: Record<string, string> };

describe('ProjectFileAccessService', () => {
  let calls: Call[];
  let answer: { statusCode: number; data: unknown };
  /** What the store answers; `list` is the person's own projects. */
  let store: Record<string, sinon.SinonStub>;

  beforeEach(() => {
    calls = [];
    answer = { statusCode: 200, data: { closed: 1, taken: TAKEN } };
    store = {
      list: sinon.stub().resolves({ rows: [{ _id: 'own', userId: U, linkedKnowledgeBaseId: 'kb-own', members: [] }, { _id: 'bare', userId: U, members: [] }], total: 2 }),
      listWithLinkedKb: sinon.stub().resolves([]),
      listWithLinkedKbForMember: sinon.stub().resolves([]),
      getLive: sinon.stub().resolves(null),
      accessMark: sinon.stub().resolves(''),
      moveAccessMark: sinon.stub().resolves(true),
    };
    setProjectRepository(store as never);
    setUserRepository({ getAny: async () => ({ isDeleted: false }) } as never);
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: AIServiceCommand<unknown>) {
      calls.push(this as unknown as Call);
      return Promise.resolve(answer as never);
    });
  });

  afterEach(() => {
    sinon.restore();
    setProjectRepository();
    setUserRepository();
  });

  const failureOf = async (work: Promise<unknown>): Promise<{ statusCode?: number; message?: string } | undefined> => {
    try {
      await work;
    } catch (error) {
      return error as { statusCode?: number; message?: string };
    }
    return undefined;
  };

  it("removes on a service token for the person's organisation, and names only the projects they own", async () => {
    store.listWithLinkedKbForMember!.resolves([{ _id: 'other', linkedKnowledgeBaseId: 'kb-other' }]);
    expect(await ProjectFileAccessService.endForRemoval(config, ORG, U)).to.deep.equal(TAKEN);

    expect(calls).to.have.length(1);
    expect(calls[0]!.uri).to.equal('http://connectors:8088/api/v1/entity/internal/project-access/end');
    expect(JSON.parse(calls[0]!.body)).to.deep.equal({ userId: U, keep: ['kb-own'], restore: false });
    const authorization = Object.entries(calls[0]!.headers).find(([name]) => name.toLowerCase() === 'authorization')![1];
    const claims = jwt.verify(authorization.replace('Bearer ', ''), 'scoped-secret') as Record<string, unknown>;
    expect([claims['orgId'], claims['scopes']]).to.deep.equal([ORG, ['principal:erase']]);
    expect(claims).to.not.have.property('userId');
    expect(store.list!.firstCall.args.slice(0, 2)).to.deep.equal([ORG, U]);
  });

  it('asked again once the account is removed, keeps the collections handed over with it: a restore needs them', async () => {
    let account: unknown = { isDeleted: true, purge: { heirUserId: HEIR, handedOverProjects: ['moved'] } };
    setUserRepository({ getAny: async () => account } as never);
    store.list!.resolves({ rows: [], total: 0 });
    // The heir's now, whoever created the collection.
    store.listWithLinkedKb!.withArgs(ORG, ['moved']).resolves([{ _id: 'moved', userId: HEIR, linkedKnowledgeBaseId: 'kb-moved' }]);
    await ProjectFileAccessService.endForRemoval(config, ORG, U);
    expect(JSON.parse(calls[0]!.body)).to.deep.equal({ userId: U, keep: ['kb-moved'], restore: false });

    // The restore is not finished: they may still be with the heir.
    account = { isDeleted: false, purge: { heirUserId: HEIR, handedOverProjects: ['moved'], restoredAt: 7 } };
    await ProjectFileAccessService.endForRemoval(config, ORG, U);
    expect(JSON.parse(calls[1]!.body).keep).to.deep.equal(['kb-moved']);

    // Of an earlier removal: the person is back, and what the heir still has is not theirs.
    account = { isDeleted: false, purge: { heirUserId: HEIR, handedOverProjects: ['moved'] } };
    await ProjectFileAccessService.endForRemoval(config, ORG, U);
    expect(JSON.parse(calls[2]!.body).keep).to.deep.equal([]);
  });

  it('a project handed over while the removal reads what they own is kept', async () => {
    let moved = false;
    setUserRepository({ getAny: async () => ({ isDeleted: true, purge: moved ? { handedOverProjects: ['own'] } : {} }) } as never);
    const own = { _id: 'own', userId: U, linkedKnowledgeBaseId: 'kb-own', members: [] };
    store.list!.callsFake(async () => {
      moved = true;
      return { rows: [], total: 0 };
    });
    store.listWithLinkedKb!.withArgs(ORG, ['own']).resolves([own]);
    await ProjectFileAccessService.endForRemoval(config, ORG, U);
    expect(JSON.parse(calls[0]!.body).keep).to.deep.equal(['kb-own']);
  });

  it('a restore keeps what a project of theirs backs: owned, listed in, or about to come back from the heir', async () => {
    store.listWithLinkedKbForMember!.resolves([{ _id: 'member', linkedKnowledgeBaseId: 'kb-member' }]);
    const handed: Record<string, unknown> = {
      back: { _id: 'back', orgId: ORG, userId: HEIR, linkedKnowledgeBaseId: 'kb-back' },
      moved: { _id: 'moved', orgId: ORG, userId: 'someone-else', linkedKnowledgeBaseId: 'kb-moved' },
      foreign: { _id: 'foreign', orgId: 'org-2', userId: HEIR, linkedKnowledgeBaseId: 'kb-foreign' },
    };
    store.getLive!.callsFake(async (id: string) => handed[id] ?? null);

    await ProjectFileAccessService.endForRestore(config, ORG, U, {
      heirUserId: HEIR,
      handedOverProjects: ['back', 'moved', 'foreign', 'gone'],
    }, READ_AT);

    expect(JSON.parse(calls[0]!.body)).to.deep.equal({
      userId: U,
      keep: ['kb-back', 'kb-own', 'kb-member'],
      restore: true,
      givenBefore: READ_AT,
    });
  });

  it('a project given back while a restore is read is kept: it is the heir\'s first, then theirs', async () => {
    let owner = HEIR;
    const project = (): Record<string, unknown> => ({ _id: 'back', orgId: ORG, userId: owner, linkedKnowledgeBaseId: 'kb-back' });
    const moving = <T>(answer: () => T) => async (): Promise<T> => {
      const now = answer();
      owner = U;
      return now;
    };
    store.getLive!.callsFake(moving(project));
    store.list!.callsFake(moving(() => ({ rows: owner === U ? [project()] : [], total: 1 })));
    const purge = { heirUserId: HEIR, handedOverProjects: ['back'] };
    await ProjectFileAccessService.endForRestore(config, ORG, U, purge, READ_AT);
    expect(JSON.parse(calls[0]!.body).keep).to.deep.equal(['kb-back']);
  });

  describe('giveBack', () => {
    /** Whether the account is removed, each time it is read; the last goes on. */
    let removed: boolean[];

    const member = (principalId: string, role: string, principalType = 'user'): unknown => ({ principalId, role, principalType });
    const listed = (role: string): unknown => ({ _id: 'x', userId: 'owner', linkedKnowledgeBaseId: 'kb-x', members: [member(U, role)] });
    const WRITER = [{ id: 'kb-x', role: 'WRITER', listed: true }];

    beforeEach(() => {
      store.listWithLinkedKbForMember!.resolves([listed('editor')]);
      removed = [false];
      setUserRepository({
        getAny: async () => ({ isDeleted: removed.length > 1 ? removed.shift() : removed[0] }),
      } as never);
    });

    const sent = (): unknown[] => calls.map((call) => [call.uri.split('/').pop(), JSON.parse(call.body)]);

    it('gives an account that stays what was taken, on a service token', async () => {
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, WRITER)).to.equal(true);
      expect(sent()).to.deep.equal([['give-back', { userId: U, taken: WRITER }]]);
    });

    it('is marked before it is given, so what a server that stops then left open is taken by the task', async () => {
      const started = Date.now();
      const clock = sinon.useFakeTimers({ now: started, toFake: ['Date'] });
      try {
        let mark = '';
        store.accessMark!.callsFake(async () => mark);
        store.moveAccessMark!.callsFake(async (_id: string, from: string, to: string) => {
          if (from !== mark) return false;
          mark = to;
          return true;
        });
        const execute = AIServiceCommand.prototype.execute as sinon.SinonStub;
        // The server stops: neither the answer nor its own second check comes.
        const given = new Promise<void>((arrived) => {
          execute.onFirstCall().callsFake(() => {
            arrived();
            return new Promise(() => undefined);
          });
        });
        void ProjectFileAccessService.giveBack(config, ORG, U, WRITER);
        await given;
        expect(store.moveAccessMark!.firstCall.args[0]).to.equal('x');
        expect(mark).to.match(new RegExp(`^${String(started)}:`));

        // They have left the project since.
        clock.tick(2 * 60_000);
        store.getLive!.resolves({ _id: 'x', orgId: ORG, userId: 'owner', visibility: 'private', linkedKnowledgeBaseId: 'kb-x', members: [] });
        answer = { statusCode: 200, data: { found: true, closed: 1, lowered: 0, ownersLeft: 0, owned: true } };
        expect(await checkFileAccess(config, ORG, 'x', mark)).to.equal(1);
        expect(sent()).to.deep.equal([['limit', { collectionId: 'kb-x', users: { owner: 'OWNER' }, teams: {} }]]);
        expect(mark, 'and it is checked again').to.match(new RegExp(`^${String(started)}:`));
      } finally {
        clock.restore();
      }
    });

    it('gives nothing, and says so, when it cannot be marked', async () => {
      store.moveAccessMark!.rejects(new Error('store down'));
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, WRITER)).to.equal(false);
      expect(calls).to.deep.equal([]);
    });

    it('leaves out a project deleted since it was read, and gives the rest', async () => {
      store.accessMark!.withArgs('x').resolves(undefined);
      const own = { id: 'kb-own', role: 'OWNER', listed: true };
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, [own, ...WRITER])).to.equal(true);
      expect(sent()).to.deep.equal([['give-back', { userId: U, taken: [own] }]]);
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, WRITER)).to.equal(true);
      expect(calls).to.have.length(1);
    });

    it('gives an owner exactly what was taken, and a membership without a role as it was', async () => {
      const taken = [{ id: 'kb-own', role: 'OWNER', listed: true }, { id: 'kb-x', role: null, listed: true }];
      await ProjectFileAccessService.giveBack(config, ORG, U, taken);
      expect(sent()).to.deep.equal([['give-back', { userId: U, taken }]]);
    });

    it('gives only what their projects give them now, in the role they have there now', async () => {
      store.listWithLinkedKbForMember!.resolves([listed('viewer')]);
      const left = { id: 'kb-left', role: 'WRITER', listed: true };
      await ProjectFileAccessService.giveBack(config, ORG, U, [...TAKEN, left]);
      expect(sent()).to.deep.equal([['give-back', { userId: U, taken: [{ id: 'kb-x', role: 'READER', listed: true }] }]]);

      store.listWithLinkedKbForMember!.resolves([]);
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, [left])).to.equal(true);
      expect(calls, 'nothing is asked for a project they left').to.have.length(1);
    });

    it('takes it again when they left the project while it was on its way', async () => {
      store.listWithLinkedKbForMember!.onFirstCall().resolves([listed('editor')]);
      store.listWithLinkedKbForMember!.resolves([]);
      answer = { statusCode: 200, data: { closed: 1, taken: WRITER } };
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, WRITER)).to.equal(true);
      expect(sent()).to.deep.equal([
        ['give-back', { userId: U, taken: WRITER }],
        ['end', { userId: U, keep: [], only: ['kb-x'], restore: false }],
      ]);
    });

    it('takes it again, and says so, when their projects cannot be read once it was given', async () => {
      store.listWithLinkedKbForMember!.onFirstCall().resolves([
        listed('editor'),
      ]);
      store.listWithLinkedKbForMember!.rejects(new Error('store down'));
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, WRITER)).to.equal(false);
      expect(sent()).to.deep.equal([
        ['give-back', { userId: U, taken: WRITER }],
        ['end', { userId: U, keep: [], only: ['kb-x'], restore: false }],
      ]);
    });

    for (const gone of [false, true]) {
      it(`what an owner was given ${gone ? 'goes too when the account was removed meanwhile' : 'stays'} after a failure`, async () => {
        const execute = AIServiceCommand.prototype.execute as sinon.SinonStub;
        execute.onCall(gone ? 1 : 0).callsFake(function (this: AIServiceCommand<unknown>) {
          calls.push(this as unknown as Call);
          return Promise.reject(new Error('socket hang up'));
        });
        if (gone) removed = [false, true];
        const own = { id: 'kb-own', role: 'OWNER', listed: true };
        expect(await ProjectFileAccessService.giveBack(config, ORG, U, [own, ...WRITER])).to.equal(false);
        const last = JSON.parse(calls[calls.length - 1]!.body) as unknown;
        expect(last).to.deep.equal({ userId: U, keep: [], only: gone ? ['kb-own', 'kb-x'] : ['kb-x'], restore: false });
      });
    }

    for (const failing of [true, false]) {
      it(`a project joined and one created while it is ${failing ? 'failing' : 'on its way'} stay theirs: only what was given is named`, async () => {
        const execute = AIServiceCommand.prototype.execute as sinon.SinonStub;
        execute.onFirstCall().callsFake(function (this: AIServiceCommand<unknown>) {
          calls.push(this as unknown as Call);
          const role = failing ? 'editor' : 'viewer';
          store.listWithLinkedKbForMember!.resolves([
            listed(role),
            { _id: 'joined', userId: 'owner', linkedKnowledgeBaseId: 'kb-joined', members: [member(U, 'viewer')] },
          ]);
          store.list!.resolves({ rows: [{ _id: 'new', userId: U, linkedKnowledgeBaseId: 'kb-new', members: [] }], total: 1 });
          return failing ? Promise.reject(new Error('socket hang up')) : Promise.resolve(answer as never);
        });
        answer = { statusCode: 200, data: { closed: 1, taken: WRITER } };
        expect(await ProjectFileAccessService.giveBack(config, ORG, U, WRITER)).to.equal(!failing);
        const ends = calls.filter((call) => call.uri.endsWith('/end')).map((call) => JSON.parse(call.body) as unknown);
        expect(ends).to.deep.equal([{ userId: U, keep: [], only: ['kb-x'], restore: false }]);
      });
    }

    it('gives the new role when it changed while the old one was on its way', async () => {
      store.listWithLinkedKbForMember!.onFirstCall().resolves([listed('editor')]);
      store.listWithLinkedKbForMember!.resolves([listed('viewer')]);
      answer = { statusCode: 200, data: { closed: 1, taken: WRITER } };
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, WRITER)).to.equal(true);
      expect(sent()).to.deep.equal([
        ['give-back', { userId: U, taken: WRITER }],
        ['end', { userId: U, keep: [], only: ['kb-x'], restore: false }],
        ['give-back', { userId: U, taken: [{ id: 'kb-x', role: 'READER', listed: true }] }],
      ]);
    });

    it('without an answer, gives what the projects they are a member of give them', async () => {
      store.listWithLinkedKbForMember!.resolves([
        { _id: 'e', linkedKnowledgeBaseId: 'kb-e', members: [member('other', 'viewer'), member(U, 'editor')] },
        { _id: 'v', linkedKnowledgeBaseId: 'kb-v', members: [member(U, 'viewer')] },
        { _id: 't', linkedKnowledgeBaseId: 'kb-t', members: [member(U, 'editor', 'team')] },
      ]);
      await ProjectFileAccessService.giveBack(config, ORG, U, undefined);
      expect(sent()).to.deep.equal([['give-back', { userId: U, taken: [
        { id: 'kb-e', role: 'WRITER', listed: false },
        { id: 'kb-v', role: 'READER', listed: false },
      ] }]]);
    });

    it('gives a removed account nothing, nor asks when nothing was taken', async () => {
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, [])).to.equal(true);
      removed = [true];
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, TAKEN)).to.equal(true);
      expect(calls).to.deep.equal([]);
    });

    it('takes it again when another request removed the account meanwhile', async () => {
      removed = [false, true];
      await ProjectFileAccessService.giveBack(config, ORG, U, TAKEN);
      expect((sent() as string[][]).map(([step]) => step)).to.deep.equal(['give-back', 'end']);
    });

    it('a failure is told, not thrown: the caller answers the one that came first', async () => {
      answer = { statusCode: 503, data: {} };
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, TAKEN)).to.equal(false);
      // It may have been given before the failure: it is asked to go again.
      expect((sent() as string[][]).map(([step]) => step)).to.deep.equal(['give-back', 'end']);
      // A connectors service from before `only` refuses the second call too: nothing is taken, and that is told.
      answer = { statusCode: 422, data: {} };
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, TAKEN)).to.equal(false);
    });
  });

  it('asks for nothing when the projects cannot be read: an owner must not lose theirs', async () => {
    store.list!.rejects(new Error('store down'));
    const removal = await failureOf(ProjectFileAccessService.endForRemoval(config, ORG, U));
    const restore = await failureOf(ProjectFileAccessService.endForRestore(config, ORG, U, undefined, READ_AT));

    for (const failure of [removal, restore]) {
      expect([failure?.statusCode, failure?.message]).to.deep.equal([503, PROJECT_FILE_ACCESS_NOT_ENDED]);
    }
    expect(calls).to.deep.equal([]);
  });

  // 404: a connectors service from before the route.
  for (const statusCode of [404, 500, 503]) {
    it(`a ${String(statusCode)} answer is a failure, never "nothing left"`, async () => {
      answer = { statusCode, data: { detail: 'Not Found' } };
      const failure = await failureOf(ProjectFileAccessService.endForRemoval(config, ORG, U));
      expect([failure?.statusCode, failure?.message]).to.deep.equal([503, PROJECT_FILE_ACCESS_NOT_ENDED]);

      answer = { statusCode: 200, data: { closed: 0, taken: [] } };
      await ProjectFileAccessService.endForRemoval(config, ORG, U);
      expect(calls).to.have.length(2);
    });
  }

  for (const statusCode of [401, 403]) {
    it(`a ${String(statusCode)} answer refuses our own token: 502, not the administrator's refusal`, async () => {
      answer = { statusCode, data: { detail: 'Token lacks the scope' } };
      for (const work of [
        ProjectFileAccessService.endForRemoval(config, ORG, U),
        ProjectFileAccessService.endForRestore(config, ORG, U, undefined, READ_AT),
      ]) {
        const failure = await failureOf(work);
        expect(failure?.statusCode).to.equal(502);
        expect(failure?.message).to.not.contain('scope');
      }
    });
  }
});
