import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { setUserRepository } from '../../../../src/libs/repositories/user';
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
      list: sinon.stub().resolves({ rows: [{ _id: 'own', linkedKnowledgeBaseId: 'kb-own' }, { _id: 'bare' }], total: 2 }),
      listWithLinkedKbForMember: sinon.stub().resolves([]),
      getLive: sinon.stub().resolves(null),
    };
    setProjectRepository(store as never);
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: AIServiceCommand<unknown>) {
      calls.push(this as unknown as Call);
      return Promise.resolve(answer as never);
    });
  });

  afterEach(() => {
    sinon.restore();
    setProjectRepository();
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

    beforeEach(() => {
      removed = [false];
      setUserRepository({
        getAny: async () => ({ isDeleted: removed.length > 1 ? removed.shift() : removed[0] }),
      } as never);
    });

    afterEach(() => setUserRepository());

    const sent = (): unknown[] => calls.map((call) => [call.uri.split('/').pop(), JSON.parse(call.body)]);

    it('gives an account that stays exactly what was taken, on a service token', async () => {
      expect(await ProjectFileAccessService.giveBack(config, ORG, U, TAKEN)).to.equal(true);
      expect(sent()).to.deep.equal([['give-back', { userId: U, taken: TAKEN }]]);
    });

    it('without an answer, gives what the projects they are a member of give them', async () => {
      const member = (principalId: string, role: string, principalType = 'user'): unknown => ({ principalId, role, principalType });
      store.listWithLinkedKbForMember!.resolves([
        { linkedKnowledgeBaseId: 'kb-e', members: [member('other', 'viewer'), member(U, 'editor')] },
        { linkedKnowledgeBaseId: 'kb-v', members: [member(U, 'viewer')] },
        { linkedKnowledgeBaseId: 'kb-t', members: [member(U, 'editor', 'team')] },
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
      expect(calls).to.have.length(1);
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
