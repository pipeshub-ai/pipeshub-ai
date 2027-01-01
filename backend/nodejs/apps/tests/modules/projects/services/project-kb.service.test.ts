import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import {
  ProjectKnowledgeBaseService,
  ProjectSharingChangedError,
} from '../../../../src/modules/projects/services/project-kb.service';
import { Logger } from '../../../../src/libs/services/logger.service';
import { Project } from '../../../../src/modules/projects/schema/project.schema';
import { getProjectRepository } from '../../../../src/libs/repositories/project';
import * as connectorUtils from '../../../../src/modules/tokens_manager/utils/connector.utils';
import jwt from 'jsonwebtoken';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { checkFileAccess, checkOwnedSoon, LONGEST_GRANT_MS, markAccess } from '../../../../src/modules/projects/services/project-access-mark';
import { HttpMethod } from '../../../../src/libs/enums/http-methods.enum';
import {
  BadGatewayError,
  ConflictError,
  ForbiddenError,
  InternalServerError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../../../src/libs/errors/http.errors';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';
import { runWithRequestContext, setContextKnowledgeLimit } from '../../../../src/libs/context/request-context';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import { itAsOrg } from '../../../helpers/request-org-context';

/** Awaits `promise`, asserts it rejects with an instance of `ErrorType`
 * (optionally matching `messagePattern`), and returns the error. */
async function expectRejection(
  promise: Promise<unknown>,
  ErrorType: new (...args: any[]) => Error,
  messagePattern?: RegExp,
): Promise<Error> {
  let caught: Error | undefined;
  try {
    await promise;
  } catch (error: any) {
    caught = error;
  }
  if (!caught) {
    expect.fail('Expected promise to reject');
  }
  expect(caught).to.be.instanceOf(ErrorType);
  if (messagePattern) {
    expect(caught.message).to.match(messagePattern);
  }
  return caught;
}

const ORG_ID = new mongoose.Types.ObjectId().toString();
// The services act for the org the request runs as.
const OWNER_ID = new mongoose.Types.ObjectId().toString();
const it = itAsOrg(ORG_ID, OWNER_ID);
const OTHER_ORG_ID = new mongoose.Types.ObjectId().toString();
const PROJECT_ID = new mongoose.Types.ObjectId().toString();

const CONNECTOR_BACKEND = 'http://localhost:8088';
const KB_URL = `${CONNECTOR_BACKEND}/api/v1/kb`;
const appConfig = {
  connectorBackend: CONNECTOR_BACKEND, jwtSecret: 'j'.repeat(32), scopedJwtSecret: 's'.repeat(32),
} as any;
const HEADERS = { authorization: 'Bearer test-token' };

function permissionsUrl(kbId: string): string {
  return `${KB_URL}/${kbId}/permissions`;
}

function respond(statusCode: number, data?: unknown): any {
  return { statusCode, data };
}

function makeProject(overrides: Record<string, any> = {}): any {
  return {
    _id: PROJECT_ID,
    orgId: ORG_ID,
    userId: OWNER_ID,
    linkedKnowledgeBaseId: null,
    members: [],
    visibility: 'private',
    ...overrides,
  };
}

function userMember(role: 'editor' | 'viewer'): { member: any; id: string } {
  const id = new mongoose.Types.ObjectId().toString();
  return {
    id,
    member: { principalType: 'user', principalId: id, role },
  };
}

function teamMember(role: 'editor' | 'viewer'): { member: any; id: string } {
  const id = new mongoose.Types.ObjectId().toString();
  return {
    id,
    member: { principalType: 'team', principalId: id, role },
  };
}

/** What the service token of a request says. */
function claimsOf(headers: Record<string, string>): Record<string, unknown> {
  const value = Object.entries(headers).find(([k]) => k.toLowerCase() === 'authorization')![1];
  return jwt.verify(value.replace('Bearer ', ''), appConfig.scopedJwtSecret) as Record<string, unknown>;
}

/** Bodies of every call the stub received for `method uri`, in call order. */
function bodiesSentTo(exec: sinon.SinonStub, uri: string, method: HttpMethod): any[] {
  return exec
    .getCalls()
    .filter((call) => call.args[0] === uri && call.args[1] === method)
    .map((call) => call.args[3]);
}

describe('ProjectKnowledgeBaseService', () => {
  // Unmatched calls resolve `undefined`, so a request the test did not expect
  // fails loudly on `response.statusCode` instead of passing silently.
  let exec: sinon.SinonStub;
  /** The note stored on the project, see `project-access-mark.ts`. */
  let mark: string | null;

  beforeEach(() => {
    exec = sinon.stub(connectorUtils, 'executeConnectorCommand');
    mark = null;
    sinon.stub(getProjectRepository(), 'accessMark').callsFake(async () => mark);
    sinon.stub(getProjectRepository(), 'moveAccessMark').callsFake(async (_id, from, to) => {
      if (mark !== from) return false;
      mark = to;
      return true;
    });
    setUserRepository({ getAny: async () => ({ _id: OWNER_ID }) } as never);
  });

  afterEach(() => {
    sinon.restore();
    setUserRepository();
  });

  describe('ensureLinkedKb', () => {
    it('throws NotFoundError when the project does not exist, without calling the KB service', async () => {
      const findOneStub = sinon.stub(Project, 'findOne').resolves(null);

      await expectRejection(
        ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID),
        NotFoundError,
        /Project not found/,
      );

      expect(findOneStub.firstCall.args[0]).to.deep.equal({ _id: PROJECT_ID, orgId: ORG_ID, isDeleted: false });
      expect(exec.called).to.equal(false);
    });

    it('throws NotFoundError for a project in another org, without calling the KB service', async () => {
      sinon
        .stub(Project, 'findOne')
        .resolves(makeProject({ orgId: OTHER_ORG_ID, linkedKnowledgeBaseId: 'kb-1' }));
      const linkStub = sinon.stub(Project, 'findOneAndUpdate');

      await expectRejection(
        ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID),
        NotFoundError,
      );

      expect(exec.called).to.equal(false);
      expect(linkStub.called).to.equal(false);
    });

    it('returns the already-linked KB id when it still exists upstream, without creating another', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-1' }));
      const linkStub = sinon.stub(Project, 'findOneAndUpdate');
      exec.withArgs(`${KB_URL}/kb-1`, HttpMethod.GET).resolves(respond(200, { id: 'kb-1' }));

      const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(kbId).to.equal('kb-1');
      expect(exec.calledOnce).to.equal(true);
      expect(exec.firstCall.args[2]).to.equal(HEADERS);
      expect(linkStub.called).to.equal(false);
    });

    it('keeps the linked KB id when the existence check fails with anything other than 404', async () => {
      // Only a 404 proves the KB is gone; recreating on a transient 5xx would
      // orphan the real KB and every file already indexed into it.
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-1' }));
      const linkStub = sinon.stub(Project, 'findOneAndUpdate');
      exec.withArgs(`${KB_URL}/kb-1`, HttpMethod.GET).resolves(respond(503));

      const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(kbId).to.equal('kb-1');
      expect(bodiesSentTo(exec, `${KB_URL}/`, HttpMethod.POST)).to.have.length(0);
      expect(linkStub.called).to.equal(false);
    });

    it('creates a hidden KB named after the project and links it when none is linked yet', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject());
      const linkStub = sinon
        .stub(Project, 'findOneAndUpdate')
        .resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
      exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, { id: 'kb-new' }));
      exec.withArgs(permissionsUrl('kb-new'), HttpMethod.POST).resolves(respond(200));

      const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(kbId).to.equal('kb-new');
      expect(exec.getCalls().some((call) => call.args[1] === HttpMethod.GET)).to.equal(false);
      expect(bodiesSentTo(exec, `${KB_URL}/`, HttpMethod.POST)).to.deep.equal([
        { name: `project:${PROJECT_ID}`, isHidden: true, ownerUserId: OWNER_ID },
      ]);
      // Only while the project is shared as it was when the collection was made.
      expect(linkStub.firstCall.args[0]).to.deep.include({
        _id: PROJECT_ID,
        orgId: ORG_ID,
        linkedKnowledgeBaseId: null,
        isDeleted: false,
        visibility: { $ne: 'org' },
        'members.0': { $exists: false },
      });
      expect(linkStub.firstCall.args.slice(1)).to.deep.equal([
        { $set: { linkedKnowledgeBaseId: 'kb-new' } },
        { returnDocument: 'after' },
      ]);
    });

    it('creates the hidden KB as the project owner and does not grant with the caller\'s headers', async () => {
      const editor = userMember('editor');
      const viewer = userMember('viewer');
      const team = teamMember('viewer');
      const editorTeam = teamMember('editor');
      sinon.stub(Project, 'findOne').resolves(
        makeProject({
          members: [editor.member, viewer.member, team.member, editorTeam.member],
          visibility: 'org',
        }),
      );
      sinon.stub(Project, 'findOneAndUpdate').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
      exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(200, { id: 'kb-new' }));

      await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(bodiesSentTo(exec, `${KB_URL}/`, HttpMethod.POST)).to.deep.equal([
        {
          name: `project:${PROJECT_ID}`,
          isHidden: true,
          ownerUserId: OWNER_ID,
          writerUserIds: [editor.id],
          readerUserIds: [viewer.id],
          teamIds: [team.id, editorTeam.id, `all_${ORG_ID}`],
          writerTeamIds: [editorTeam.id],
        },
      ]);
      expect(bodiesSentTo(exec, permissionsUrl('kb-new'), HttpMethod.POST)).to.have.length(0);
    });

    it('does not send the project owner as a WRITER even if they also appear in members', async () => {
      sinon.stub(Project, 'findOne').resolves(
        makeProject({
          members: [{ principalType: 'user', principalId: OWNER_ID, role: 'editor' }],
        }),
      );
      sinon.stub(Project, 'findOneAndUpdate').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
      exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, { id: 'kb-new' }));

      await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(bodiesSentTo(exec, `${KB_URL}/`, HttpMethod.POST)).to.deep.equal([
        { name: `project:${PROJECT_ID}`, isHidden: true, ownerUserId: OWNER_ID },
      ]);
    });

    it(
      'keeps a direct viewer who opens first at READER, whatever a team gives them',
      async () => {
      const viewerCaller = userMember('viewer');
      const otherViewer = userMember('viewer');
      sinon.stub(Project, 'findOne').resolves(
        makeProject({
          members: [viewerCaller.member, otherViewer.member],
        }),
      );
      sinon
        .stub(Project, 'findOneAndUpdate')
        .resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
      exec
        .withArgs(`${KB_URL}/`, HttpMethod.POST)
        .resolves(respond(200, { id: 'kb-new' }));

      await ProjectKnowledgeBaseService.ensureLinkedKb(
        appConfig,
        HEADERS,
        ORG_ID,
        PROJECT_ID,
      );

      expect(bodiesSentTo(exec, `${KB_URL}/`, HttpMethod.POST)).to.deep.equal([
        {
          name: `project:${PROJECT_ID}`,
          isHidden: true,
          ownerUserId: OWNER_ID,
          readerUserIds: [viewerCaller.id, otherViewer.id],
        },
      ]);
    });

    it('repairs an already-linked KB when the caller is still OWNER, and ignores a failed repair', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-1' }));
      exec.withArgs(`${KB_URL}/kb-1`, HttpMethod.GET).resolves(respond(200, { id: 'kb-1', userRole: 'OWNER' }));
      exec
        .withArgs(permissionsUrl('kb-1'), HttpMethod.GET)
        .resolves(respond(200, { permissions: [{ id: 'k', userId: 'first-opener', role: 'OWNER' }] }));
      exec.withArgs(permissionsUrl('kb-1'), HttpMethod.POST).resolves(respond(403));

      const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(kbId).to.equal('kb-1');
      expect(bodiesSentTo(exec, permissionsUrl('kb-1'), HttpMethod.POST)).to.have.length.greaterThan(0);
    });

    it('gives the organization its missing access when the owner adds a file', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-1', visibility: 'org' }));
      exec.withArgs(`${KB_URL}/kb-1`, HttpMethod.GET).resolves(respond(200, { id: 'kb-1', userRole: 'OWNER' }));
      const owner = { id: 'k', userId: OWNER_ID, role: 'OWNER' };
      const list = exec.withArgs(permissionsUrl('kb-1'), HttpMethod.GET);
      // Listed once it was given.
      list.resolves(respond(200, { permissions: [owner, { id: `all_${ORG_ID}`, type: 'TEAM' }] }));
      list.onFirstCall().resolves(respond(200, { permissions: [owner] }));
      exec.withArgs(permissionsUrl('kb-1'), HttpMethod.POST).resolves(respond(200));

      await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID, OWNER_ID);

      expect(bodiesSentTo(exec, permissionsUrl('kb-1'), HttpMethod.POST)).to.deep.equal([
        { userIds: [], teamIds: [`all_${ORG_ID}`], role: 'READER', byProject: true },
      ]);
    });

    it('does not re-grant when the already-linked caller is only a WRITER', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-1' }));
      exec.withArgs(`${KB_URL}/kb-1`, HttpMethod.GET).resolves(respond(200, { id: 'kb-1', userRole: 'WRITER' }));

      const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(kbId).to.equal('kb-1');
      expect(bodiesSentTo(exec, permissionsUrl('kb-1'), HttpMethod.POST)).to.have.length(0);
    });

    it('makes no second KB while the owner\'s restore is open and the linked one is not back with them', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-1' }));
      const linkStub = sinon.stub(Project, 'findOneAndUpdate');
      exec.withArgs(`${KB_URL}/kb-1`, HttpMethod.GET).resolves(respond(404));
      const getAny = sinon.stub().resolves({ _id: OWNER_ID, purge: { restoredAt: 7 } });
      setUserRepository({ getAny } as never);

      await expectRejection(
        ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID),
        ConflictError,
        /try again/,
      );

      expect(getAny.firstCall.args).to.deep.equal([ORG_ID, OWNER_ID]);
      expect(bodiesSentTo(exec, `${KB_URL}/`, HttpMethod.POST)).to.have.length(0);
      expect(linkStub.called).to.equal(false);
    });

    it('keeps the linked KB when it exists but the caller has no role on it yet', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-1' }));
      const linkStub = sinon.stub(Project, 'findOneAndUpdate');
      exec.withArgs(`${KB_URL}/kb-1`, HttpMethod.GET).resolves(respond(404));
      // What the create answers for a KB that is still there. A create that does not name it would go through.
      exec.withArgs(`${KB_URL}/`, HttpMethod.POST).callsFake(async (...args: unknown[]) =>
        (args[3] as { replacesId?: string }).replacesId === 'kb-1' ? respond(409, { detail: 'still there' }) : respond(201, { id: 'kb-new' }));

      await expectRejection(
        ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID),
        ConflictError,
        /still there/,
      );

      expect(linkStub.called).to.equal(false);
    });

    it('self-heals a stale link: recreates on 404 and guards the swap on the stale id', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-gone' }));
      const linkStub = sinon
        .stub(Project, 'findOneAndUpdate')
        .resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
      exec.withArgs(`${KB_URL}/kb-gone`, HttpMethod.GET).resolves(respond(404));
      exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, { id: 'kb-new' }));
      exec.withArgs(permissionsUrl('kb-new'), HttpMethod.POST).resolves(respond(200));

      const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(kbId).to.equal('kb-new');
      // A concurrent healer that already swapped the stale id must win, so the
      // filter compares against the value read above rather than against null.
      expect(linkStub.firstCall.args[0]).to.deep.include({ _id: PROJECT_ID, orgId: ORG_ID, linkedKnowledgeBaseId: 'kb-gone' });
    });

    const creationFailures: Array<{ status: number; ErrorType: new (...args: any[]) => Error }> = [
      { status: 403, ErrorType: ForbiddenError },
      { status: 500, ErrorType: BadGatewayError },
    ];
    for (const { status, ErrorType } of creationFailures) {
      it(`maps a ${status} from KB creation to ${ErrorType.name} and leaves Mongo untouched`, async () => {
        sinon.stub(Project, 'findOne').resolves(makeProject());
        const linkStub = sinon.stub(Project, 'findOneAndUpdate');
        exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(status, { detail: 'nope' }));

        await expectRejection(
          ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID),
          ErrorType,
        );

        expect(linkStub.called).to.equal(false);
      });
    }

    for (const [label, data] of [
      ['no body', undefined],
      ['a body without an id', { name: 'project:x' }],
    ] as const) {
      it(`throws InternalServerError when creation succeeds with ${label}`, async () => {
        sinon.stub(Project, 'findOne').resolves(makeProject());
        const linkStub = sinon.stub(Project, 'findOneAndUpdate');
        exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, data));

        await expectRejection(
          ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID),
          InternalServerError,
          /did not return an id/,
        );

        expect(linkStub.called).to.equal(false);
      });
    }

    describe('when a concurrent caller links a KB first', () => {
      function stubLostRace(winner: any): void {
        sinon
          .stub(Project, 'findOne')
          .onFirstCall()
          .resolves(makeProject())
          .onSecondCall()
          .resolves(winner);
        sinon.stub(Project, 'findOneAndUpdate').resolves(null);
        exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, { id: 'kb-orphan' }));
      }

      it('deletes its orphaned KB and returns the winner\'s id without granting anything', async () => {
        stubLostRace(makeProject({ linkedKnowledgeBaseId: 'kb-winner' }));
        exec.withArgs(`${KB_URL}/kb-orphan`, HttpMethod.DELETE).resolves(respond(200));

        const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

        expect(kbId).to.equal('kb-winner');
        expect(exec.calledWith(`${KB_URL}/kb-orphan`, HttpMethod.DELETE, HEADERS)).to.equal(true);
        expect(exec.getCalls().some((call) => String(call.args[0]).endsWith('/permissions'))).to.equal(false);
      });

      it('still returns the winner\'s id when deleting the orphan fails', async () => {
        stubLostRace(makeProject({ linkedKnowledgeBaseId: 'kb-winner' }));
        exec.withArgs(`${KB_URL}/kb-orphan`, HttpMethod.DELETE).rejects(new Error('socket hang up'));

        const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

        expect(kbId).to.equal('kb-winner');
      });

      for (const [label, winner] of [
        ['the project vanished', null],
        ['the winner holds no link', makeProject({ linkedKnowledgeBaseId: null })],
      ] as const) {
        it(`throws InternalServerError when ${label} on re-read`, async () => {
          stubLostRace(winner);
          exec.withArgs(`${KB_URL}/kb-orphan`, HttpMethod.DELETE).resolves(respond(200));

          await expectRejection(
            ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID),
            InternalServerError,
            /Failed to link project knowledge base/,
          );
        });
      }
    });

    it('removes the new collection when the sharing changed before it was linked', async () => {
      const member = userMember('editor');
      const find = sinon.stub(Project, 'findOne').resolves(makeProject());
      sinon.stub(Project, 'findOneAndUpdate').resolves(null);
      exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, { id: 'kb-orphan' }));
      const drop = exec.withArgs(`${KB_URL}/kb-orphan`, HttpMethod.DELETE);
      drop.onFirstCall().rejects(new Error('socket hang up'));
      drop.resolves(respond(200));

      await expectRejection(
        ProjectKnowledgeBaseService.ensureLinkedKb(
          appConfig, HEADERS, ORG_ID, PROJECT_ID, member.id, makeProject({ members: [member.member], visibility: 'org' }),
        ),
        ProjectSharingChangedError,
      );

      // Made as the caller's access was checked, not as the project is now.
      expect(bodiesSentTo(exec, `${KB_URL}/`, HttpMethod.POST)[0].teamIds).to.deep.equal([`all_${ORG_ID}`]);
      expect(find.calledOnce).to.equal(true);
      expect(drop.calledTwice).to.equal(true);
    });

    describe('when the answer to linking it is lost', () => {
      const open = () => ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);
      let link: sinon.SinonStub;
      let drop: sinon.SinonStub;

      beforeEach(() => {
        sinon.stub(Project, 'findOne').resolves(makeProject());
        link = sinon.stub(Project, 'findOneAndUpdate');
        link.onFirstCall().rejects(new Error('answer lost'));
        exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, { id: 'kb-new' }));
        drop = exec.withArgs(`${KB_URL}/kb-new`, HttpMethod.DELETE).resolves(respond(200));
      });

      it('keeps the collection that was linked all the same', async () => {
        link.onSecondCall().callsFake((async () => {
          (Project.findOne as unknown as sinon.SinonStub).resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
          return null;
        }) as never);
        expect(await open()).to.equal('kb-new');
        expect(drop.called).to.equal(false);
      });

      it('links it when it was not', async () => {
        link.onSecondCall().resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
        expect(await open()).to.equal('kb-new');
        expect(drop.called).to.equal(false);
      });

      it('removes it when another one was linked', async () => {
        link.onSecondCall().callsFake((async () => {
          (Project.findOne as unknown as sinon.SinonStub).resolves(makeProject({ linkedKnowledgeBaseId: 'kb-other' }));
          return null;
        }) as never);
        expect(await open()).to.equal('kb-other');
        expect(drop.calledOnce).to.equal(true);
      });

      it('keeps it when that can not be found out: somebody may be uploading into it', async () => {
        link.rejects(new Error('store down'));
        await expectRejection(open(), Error, /store down/);
        expect(drop.called).to.equal(false);
      });
    });

    it('does not require a follow-up permission grant after a successful create', async () => {
      sinon.stub(Project, 'findOne').resolves(makeProject());
      sinon.stub(Project, 'findOneAndUpdate').resolves(makeProject({ linkedKnowledgeBaseId: 'kb-new' }));
      exec.withArgs(`${KB_URL}/`, HttpMethod.POST).resolves(respond(201, { id: 'kb-new' }));

      const kbId = await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID);

      expect(kbId).to.equal('kb-new');
      expect(bodiesSentTo(exec, permissionsUrl('kb-new'), HttpMethod.POST)).to.have.length(0);
    });
  });

  describe('access after a save', () => {
    const ALL = `all_${ORG_ID}`;
    const KB = 'kb-1';
    let stored: any;
    let users: Map<string, string>;
    let teams: Set<string>;
    /** Runs once, right after the next request of that method was answered. */
    let after: { method: HttpMethod; run: () => Promise<void> | void } | undefined;
    /** The connector service answers 400 to these people, and to losing its last owner. */
    let unknown: Set<string>;
    const refused = (method: HttpMethod, body: any): boolean =>
      body.userIds.some((id: string) => unknown.has(id)) ||
      ((method === HttpMethod.DELETE || body.role !== 'OWNER') &&
        body.userIds.some((id: string) => users.get(id) === 'OWNER') &&
        [...users].every(([id, role]) => role !== 'OWNER' || body.userIds.includes(id)));

    const project = (overrides: Record<string, any> = {}) =>
      makeProject({ linkedKnowledgeBaseId: KB, ...overrides });
    const sync = (callerUserId?: string, gives?: 'all' | 'members' | 'nothing') =>
      ProjectKnowledgeBaseService.syncMemberPermissions(appConfig, HEADERS, project(), gives, callerUserId);
    const writes = () =>
      exec.getCalls().filter((c) => c.args[1] !== HttpMethod.GET).map((c) => [c.args[1], c.args[3]]);
    const state = () => ({ users: Object.fromEntries(users), teams: [...teams].sort() });

    beforeEach(() => {
      stored = project();
      users = new Map([[OWNER_ID, 'OWNER']]);
      teams = new Set();
      after = undefined;
      unknown = new Set();
      sinon.stub(Project, 'findOne').callsFake((async () => stored) as any);
      exec.callsFake(async (_uri: string, method: HttpMethod, _headers: unknown, body: any) => {
        let answer = respond(200);
        if (method === HttpMethod.GET) {
          answer = respond(200, {
            permissions: [
              ...[...users].map(([userId, role]) => ({ id: `key-${userId}`, type: 'USER', userId, role })),
              ...[...teams].map((id) => ({ id, type: 'TEAM', userId: null, role: null })),
            ],
          });
        } else if (refused(method, body)) {
          answer = respond(400, { detail: 'refused by the collection' });
        } else if (method === HttpMethod.POST) {
          body.userIds.forEach((id: string) => users.set(id, body.role));
          body.teamIds.forEach((id: string) => teams.add(id));
        } else {
          body.userIds.forEach((id: string) => users.delete(id));
          body.teamIds.forEach((id: string) => teams.delete(id));
        }
        const next = after;
        if (next?.method === method) {
          after = undefined;
          await next.run();
        }
        return answer;
      });
    });

    it('is a no-op when the stored project has no linked KB', async () => {
      stored = makeProject();
      await ProjectKnowledgeBaseService.syncMemberPermissions(appConfig, HEADERS, makeProject());
      expect(exec.called).to.equal(false);
    });

    it('uses the collection that was linked while the project was being saved', async () => {
      const left = userMember('editor');
      const saved = makeProject();
      teams.add(ALL);
      users.set(left.id, 'WRITER');

      await ProjectKnowledgeBaseService.closeToRemovedMember(appConfig, HEADERS, saved, left.id, left.id, 'user');
      expect(users.has(left.id)).to.equal(false);
      await ProjectKnowledgeBaseService.syncMemberPermissions(appConfig, HEADERS, saved);
      expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER' }, teams: [] });
    });

    it('a deleted team holds up nothing else: removals, new members and the other teams go through', async () => {
      const editor = userMember('editor');
      const gone = teamMember('viewer');
      const team = teamMember('viewer');
      stored = project({ members: [gone.member, team.member, editor.member] });
      users.set('outsider', 'READER');
      teams.add(ALL);
      exec
        .withArgs(permissionsUrl(KB), HttpMethod.POST, sinon.match.object, sinon.match({ teamIds: sinon.match.some(sinon.match(gone.id)) }))
        .resolves(respond(404, { detail: 'One or more of the selected teams no longer exists' }));
      const warn = sinon.stub(Logger.prototype, 'warn');

      await sync();

      expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER', [editor.id]: 'WRITER' }, teams: [team.id] });
      const logged = warn.getCalls().find((c) => c.args[0].includes('was not found'));
      expect(logged?.args[1]).to.deep.equal({ knowledgeBaseId: KB, teamId: gone.id });
    });

    it('still answers an error when a team could not be given access for another reason', async () => {
      const team = teamMember('viewer');
      stored = project({ members: [team.member] });
      exec.withArgs(permissionsUrl(KB), HttpMethod.POST).resolves(respond(500));
      await expectRejection(sync(), ServiceUnavailableError);
    });

    it('lowers people in one call, and a former owner alone', async () => {
      const [a, b, former] = [userMember('viewer'), userMember('viewer'), userMember('viewer')];
      stored = project({ members: [a.member, b.member, former.member] });
      users.set(a.id, 'WRITER').set(b.id, 'WRITER').set(former.id, 'OWNER');

      await sync();

      expect(writes().map(([, body]) => (body as any).userIds)).to.deep.equal([[a.id, b.id], [former.id]]);
      expect(state().users).to.deep.equal({
        [OWNER_ID]: 'OWNER', [a.id]: 'READER', [b.id]: 'READER', [former.id]: 'READER',
      });
    });

    it('gives editors, viewers, teams and the organization what the project says', async () => {
      const editor = userMember('editor');
      const viewer = userMember('viewer');
      const team = teamMember('editor');
      stored = project({
        visibility: 'org',
        // The owner in the list as well does not lower the owner.
        members: [editor.member, viewer.member, team.member, { principalType: 'user', principalId: OWNER_ID, role: 'viewer' }],
      });

      await sync();

      // The collection takes such a change from its project only.
      expect(writes().every(([, body]) => (body as any).byProject === true)).to.equal(true);
      expect(state()).to.deep.equal({
        users: { [OWNER_ID]: 'OWNER', [editor.id]: 'WRITER', [viewer.id]: 'READER' },
        teams: [team.id, ALL].sort(),
      });
      // A grant names who gives it on a service token, never on their own; everything else is asked as them.
      for (const { args } of exec.getCalls()) {
        if (args[1] !== HttpMethod.POST) expect(args[2]).to.equal(HEADERS);
        else expect(claimsOf(args[2])).to.deep.include({ orgId: ORG_ID, userId: OWNER_ID, scopes: ['project-files:grant'] });
      }
      // The team as the project says, the organization to read only.
      const given = writes().map(([, body]) => body as any).filter((body) => body.teamIds.length > 0);
      expect(Object.fromEntries(given.map((body) => [body.teamIds[0], body.role]))).to.deep.equal({
        [team.id]: 'WRITER', [ALL]: 'READER',
      });
    });

    it("tells the collection whether a team may change the project's files or only read them", async () => {
      const sent = async (role: 'editor' | 'viewer') => {
        const id = 'team-1';
        const members = [{ principalType: 'team', principalId: id, role }];
        exec.resetHistory();
        teams.clear();
        stored = project({ members });
        await sync();
        return writes().map(([, body]) => body);
      };
      expect(await sent('viewer')).to.not.deep.equal(await sent('editor'));
    });

    it('takes away what the project does not give, and logs how many', async () => {
      const lowered = userMember('viewer');
      stored = project({ members: [lowered.member] });
      users.set(lowered.id, 'WRITER').set('outsider', 'READER').set('other-owner', 'OWNER');
      teams.add('team-x').add(ALL);
      const info = sinon.stub(Logger.prototype, 'info');

      await sync();

      expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER', [lowered.id]: 'READER' }, teams: [] });
      const logged = info.getCalls().find((c) => c.args[0].includes('taken away'));
      expect(logged?.args[1]).to.deep.equal({
        projectId: PROJECT_ID, knowledgeBaseId: KB, users: 2, teams: 2, lowered: 1,
      });
    });

    it('one person who is gone does not keep the access of the others open, and is tried again', async () => {
      const lowered = userMember('viewer');
      stored = project({ members: [lowered.member] });
      users.set('gone', 'READER').set('viewer', 'READER').set('former', 'OWNER').set(lowered.id, 'WRITER');
      teams.add('team-x');
      unknown.add('gone');
      const error = sinon.stub(Logger.prototype, 'error');

      await expectRejection(sync(), ServiceUnavailableError, /Make the same change again\. .*no longer in the workspace/);

      expect(state()).to.deep.equal({
        users: { [OWNER_ID]: 'OWNER', gone: 'READER', [lowered.id]: 'READER' }, teams: [],
      });
      const logged = error.getCalls().find((c) => c.args[0].includes('could not be brought up to date'));
      expect(logged?.args[1]).to.deep.equal({
        projectId: PROJECT_ID, knowledgeBaseId: KB, statusCode: 400, reason: 'refused by the collection',
      });

      unknown.clear();
      await sync();
      expect(state().users).to.not.have.property('gone');
    });

    it('one new member who cannot be found keeps nobody else from their access, and the caller is told', async () => {
      const [gone, viewer, editor] = [userMember('viewer'), userMember('viewer'), userMember('editor')];
      const team = teamMember('viewer');
      stored = project({ members: [gone.member, viewer.member, editor.member, team.member] });
      unknown.add(gone.id);

      await expectRejection(sync(), ServiceUnavailableError, /no longer in the workspace/);

      expect(state()).to.deep.equal({
        users: { [OWNER_ID]: 'OWNER', [viewer.id]: 'READER', [editor.id]: 'WRITER' }, teams: [team.id],
      });
    });

    it('is done when the one who was gone is no longer listed at the next look', async () => {
      users.set('gone', 'READER').set('viewer', 'READER');
      unknown.add('gone');
      after = { method: HttpMethod.DELETE, run: () => { users.delete('gone'); } };
      await sync();
      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
    });

    it('takes the others off while the owner is being restored, and leaves the caller\'s grant to the restore', async () => {
      stored = project({ userId: 'restored' });
      users.set('viewer', 'READER');
      unknown.add('restored');

      await sync();
      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });

      // A former owner whose access nobody could take is still an error.
      users.set('former', 'OWNER');
      await expectRejection(sync(), ServiceUnavailableError);
      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', former: 'OWNER' });

      unknown.clear();
      await sync();
      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', restored: 'OWNER' });
    });

    it('writes nothing when nothing changed', async () => {
      await sync();
      expect(writes()).to.deep.equal([]);
      expect(exec.calledOnce).to.equal(true);
    });

    it('changes nothing of a collection the project no longer links', async () => {
      users.set('outsider', 'READER');
      after = { method: HttpMethod.DELETE, run: () => { stored = project({ linkedKnowledgeBaseId: 'kb-2' }); } };
      await sync();
      expect(exec.callCount, 'one read and one write').to.equal(2);
      stored = null;
      await sync();
      expect(exec.callCount).to.equal(2);
    });

    for (const [label, first, last] of [
      ['private is stored last', 'org', 'private'],
      ['org is stored last', 'private', 'org'],
    ] as const) {
      for (const method of [HttpMethod.GET, HttpMethod.POST, HttpMethod.DELETE]) {
        it(`ends in the project stored last: ${label}, seen after a ${method}`, async () => {
          stored = project({ visibility: first });
          // Something to give and to take, so that every kind of request is sent.
          users.set('outsider', 'READER');
          stored.members = [userMember('viewer').member];
          if (first === 'private') teams.add(ALL);
          after = {
            method,
            run: async () => {
              stored = { ...stored, visibility: last };
              await sync();
            },
          };

          await sync();

          expect(after).to.equal(undefined);
          expect(teams.has(ALL)).to.equal(last === 'org');
          expect(users.has('outsider')).to.equal(false);
        });
      }
    }

    // A save to private takes the access away, is stored, and brings the access up to date.
    const makePrivate = async () => {
      teams.delete(ALL);
      stored = { ...stored, visibility: 'private' };
      await sync();
    };

    for (const method of [HttpMethod.GET, HttpMethod.POST]) {
      it(`an older save for the organization ends closed when the newer one to private finishes after its ${method}`, async () => {
        stored = project({ visibility: 'org' });
        after = { method, run: makePrivate };
        await sync();
        expect(after).to.equal(undefined);
        expect(teams.has(ALL)).to.equal(false);
      });
    }

    describe('beside a save to private, when nothing more can be taken away', () => {
      beforeEach(() => {
        stored = project({ visibility: 'org' });
        exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).resolves(respond(503));
      });

      const background: Array<[string, () => Promise<unknown>]> = [
        ['opening the project', () => sync(undefined, 'nothing')],
        ['listing the projects', () => {
          sinon.stub(getProjectRepository(), 'list').resolves({ rows: [stored], total: 1 });
          return ProjectKnowledgeBaseService.reconcileOwnedOnce(appConfig, HEADERS, `org-${Math.random()}`, OWNER_ID);
        }],
        ['removing a member', () =>
          ProjectKnowledgeBaseService.closeToRemovedMember(appConfig, HEADERS, stored, OWNER_ID, 'gone', 'user')],
        ['saving a member', () => sync(undefined, 'members')],
      ];
      for (const [label, run] of background) {
        it(`${label} leaves the files closed to the organization, before, during and after it`, async () => {
          // Before it is stored: the access is gone and the project still says "organization".
          await run();
          expect(teams.has(ALL), 'before').to.equal(false);

          after = { method: HttpMethod.GET, run: makePrivate };
          (getProjectRepository().list as any).restore?.();
          await run();
          expect(after).to.equal(undefined);
          expect(teams.has(ALL), 'during').to.equal(false);

          (getProjectRepository().list as any).restore?.();
          await run();
          expect(teams.has(ALL), 'after').to.equal(false);
          expect(writes()).to.deep.equal([]);
        });
      }
    });

    it('gives the members theirs when they are saved, and nothing without a save', async () => {
      const [viewer, team] = [userMember('viewer'), teamMember('viewer')];
      stored = project({ visibility: 'org', members: [viewer.member, team.member] });

      await sync(undefined, 'nothing');
      expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER' }, teams: [] });
      await sync(undefined, 'members');
      expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER', [viewer.id]: 'READER' }, teams: [team.id] });
      await sync();
      expect(state().teams).to.deep.equal([team.id, ALL].sort());
    });

    it('does not leave access to a member removed while it runs', async () => {
      const gone = userMember('editor');
      stored = project({ members: [gone.member] });
      after = { method: HttpMethod.POST, run: () => { stored = project(); } };

      await sync();

      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
    });

    for (const gives of ['all', 'nothing'] as const) {
      it(`gives back what it took from a person and a team that a save names again meanwhile (gives ${gives})`, async () => {
        const [person, team] = [userMember('editor'), teamMember('viewer')];
        users.set(person.id, 'WRITER');
        teams.add(team.id);
        // The save finds both still there, so it sends nothing.
        after = { method: HttpMethod.DELETE, run: () => { stored = project({ members: [person.member, team.member] }); } };

        await sync(OWNER_ID, gives);

        expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER', [person.id]: 'WRITER' }, teams: [team.id] });
      });

      it(`raises a person it lowered again when a save makes them an editor meanwhile (gives ${gives})`, async () => {
        const person = userMember('viewer');
        users.set(person.id, 'WRITER');
        stored = project({ members: [person.member] });
        after = { method: HttpMethod.POST, run: () => { stored = project({ members: [{ ...person.member, role: 'editor' }] }); } };

        await sync(OWNER_ID, gives);

        expect(users.get(person.id)).to.equal('WRITER');
      });
    }

    it('gives a team its access once more when an earlier removal of it arrives after the grant', async () => {
      const team = teamMember('viewer');
      stored = project({ members: [team.member] });
      after = { method: HttpMethod.POST, run: () => { teams.delete(team.id); } };

      await sync(OWNER_ID, 'members');

      expect(state().teams).to.deep.equal([team.id]);
    });

    describe('when a save to private closes the files just after they were opened to the organization', () => {
      const orgGrants = () => bodiesSentTo(exec, permissionsUrl(KB), HttpMethod.POST).filter((b) => b.teamIds.includes(ALL));
      beforeEach(() => { stored = project({ visibility: 'org' }); });

      it('opens them again when that save could not be stored', async () => {
        after = { method: HttpMethod.POST, run: () => { teams.delete(ALL); } };
        await sync();
        expect(state().teams).to.deep.equal([ALL]);
        expect(orgGrants()).to.have.length(2);
      });

      it('leaves them closed, and sends no second grant, when it is stored before the next look', async () => {
        after = { method: HttpMethod.POST, run: () => { teams.delete(ALL); stored = project(); } };
        await sync();
        expect(state().teams).to.deep.equal([]);
        expect(orgGrants()).to.have.length(1);
      });

      it('closes them again when it is stored while the second grant is sent', async () => {
        after = {
          method: HttpMethod.POST,
          run: () => {
            teams.delete(ALL);
            after = { method: HttpMethod.POST, run: () => { stored = project(); } };
          },
        };
        await sync();
        expect(orgGrants()).to.have.length(2);
        expect(state().teams).to.deep.equal([]);
      });

      it('leaves a note for the background check when it is stored after the last look and can take nothing more away', async () => {
        after = { method: HttpMethod.POST, run: () => { teams.delete(ALL); } };
        await sync();
        stored = project();
        const deletes = exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).resolves(respond(503));
        const marks = getProjectRepository().moveAccessMark as sinon.SinonStub;
        marks.resetHistory();
        await expectRejection(sync(), ServiceUnavailableError);
        expect(deletes.called).to.equal(true);
        expect(marks.called, 'noted for the check').to.equal(true);
      });
    });

    it('gives nobody else anything after a removal', async () => {
      const [gone, other] = [userMember('viewer'), userMember('viewer')];
      users.set(gone.id, 'READER');
      after = { method: HttpMethod.DELETE, run: () => { stored = project({ members: [other.member] }); } };

      await sync(OWNER_ID, 'nothing');

      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
    });

    it('gives a person their access again who was given it, removed and added again while it runs', async () => {
      const person = userMember('viewer');
      const named = project({ members: [person.member] });
      stored = named;
      after = {
        method: HttpMethod.POST,
        run: () => {
          stored = project();
          after = { method: HttpMethod.DELETE, run: () => { stored = named; } };
        },
      };

      await sync();

      expect(users.get(person.id)).to.equal('READER');
    });

    it('takes back what it added when the project cannot be read again', async () => {
      const added = userMember('viewer');
      const team = teamMember('viewer');
      stored = project({ visibility: 'org', members: [added.member, team.member] });
      after = {
        method: HttpMethod.POST,
        run: () => { (Project.findOne as unknown as sinon.SinonStub).rejects(new Error('store down')); },
      };

      await expectRejection(sync(), ServiceUnavailableError);

      expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER' }, teams: [] });
    });

    it('takes back only what the project no longer gives when the access cannot be read again', async () => {
      const added = userMember('viewer');
      stored = project({ visibility: 'org', members: [added.member] });
      after = {
        method: HttpMethod.POST,
        run: () => {
          after = {
            method: HttpMethod.POST,
            run: () => {
              stored = { ...stored, visibility: 'private' };
              exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(respond(500));
            },
          };
        },
      };

      await expectRejection(sync(), ServiceUnavailableError);

      expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER', [added.id]: 'READER' }, teams: [] });
    });

    for (const onlyOne of [false, true])
      it(`gives those it took back from their access again when a save named them meanwhile${onlyOne ? ', and only them' : ''}`, async () => {
        const [added, other] = [userMember('editor'), userMember('viewer')];
        const team = teamMember('viewer');
        stored = project({ members: [added.member, other.member, team.member] });
        // The project no longer names them when the sync fails; a save names them again while they are taken off.
        const failing = () => {
          stored = project();
          exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(respond(500));
          after = {
            method: HttpMethod.DELETE,
            run: () => { stored = project({ members: onlyOne ? [added.member] : [added.member, team.member, other.member] }); },
          };
        };
        let grants = 0;
        const count = () => {
          grants += 1;
          if (grants === 3) failing();
          else after = { method: HttpMethod.POST, run: count };
        };
        after = { method: HttpMethod.POST, run: count };

        await expectRejection(sync(), ServiceUnavailableError);

        expect(state()).to.deep.equal(onlyOne
          ? { users: { [OWNER_ID]: 'OWNER', [added.id]: 'WRITER' }, teams: [] }
          : { users: { [OWNER_ID]: 'OWNER', [added.id]: 'WRITER', [other.id]: 'READER' }, teams: [team.id] });
      });

    describe('when it gives those named meanwhile their access again', () => {
      /**
       * A sync for these members that fails after the last grant; the project names nobody then, and `meanwhile` once their
       * access is taken back. `next` runs after the first grant that follows.
       */
      const failingSync = (members: any[], meanwhile: any, next?: () => void) => {
        stored = project({ members });
        const nth = (method: HttpMethod, n: number, run: () => void) => {
          after = { method, run: () => (n > 1 ? nth(method, n - 1, run) : run()) };
        };
        const grants = new Set(members.map((m) => (m.principalType === 'team' ? m.principalId : m.role))).size;
        nth(HttpMethod.POST, grants, () => {
          stored = project();
          exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(respond(500));
          nth(HttpMethod.DELETE, 1, () => {
            stored = project(meanwhile);
            if (next) after = { method: HttpMethod.POST, run: next };
          });
        });
        return expectRejection(sync(), ServiceUnavailableError);
      };

      for (const [label, later] of [
        ['is no longer named', () => project()],
        ['is named by a project that keeps its files elsewhere', (members: any[]) => project({ members, linkedKnowledgeBaseId: 'kb-2' })],
      ] as Array<[string, (members: any[]) => any]>)
        it(`takes back a person and a team that ${label} once they have it`, async () => {
          const members = [userMember('editor').member, teamMember('viewer').member];
          await failingSync(members, { members }, () => {
            after = { method: HttpMethod.POST, run: () => { stored = later(members); } };
          });
          expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER' }, teams: [] });
        });

      it('leaves a person the lower role that a save gave them while the higher one was sent', async () => {
        const person = userMember('editor');
        await failingSync([person.member], { members: [person.member] }, () => {
          stored = project({ members: [{ ...person.member, role: 'viewer' }] });
        });
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', [person.id]: 'READER' });
      });

      it('takes back what can no longer be compared with the project', async () => {
        const person = userMember('viewer');
        await failingSync([person.member], { members: [person.member] }, () => {
          (Project.findOne as unknown as sinon.SinonStub).rejects(new Error('store down'));
        });
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
      });

      it('takes back a grant whose answer was lost when the person is no longer named', async () => {
        const person = userMember('viewer');
        await failingSync([person.member], { members: [person.member] }, () => {
          stored = project();
          throw new Error('socket hang up');
        });
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
      });

      for (const [label, last, role] of [
        ['an editor', { role: 'editor' }, 'WRITER'],
        ['the owner', null, 'OWNER'],
      ] as Array<[string, any, string]>)
        it(`leaves the higher access to a person whom a save made ${label} just before the lower grant arrived`, async () => {
          const person = userMember('viewer');
          await failingSync([person.member], { members: [person.member] }, () => {
            stored = project(last ? { members: [{ ...person.member, ...last }] } : { userId: person.id });
          });
          expect(users.get(person.id)).to.equal(role);
          // Never taken off in between.
          expect(bodiesSentTo(exec, permissionsUrl(KB), HttpMethod.DELETE).filter((b) => b.userIds.includes(person.id))).to.have.length(1);
        });

      it('leaves the owner role to a person who became the owner of the project meanwhile', async () => {
        const person = userMember('viewer');
        await failingSync([person.member], { userId: person.id, members: [person.member] });
        expect(users.get(person.id)).to.equal('OWNER');
      });

      it('one person who cannot be found holds up nobody else, no editor and no team', async () => {
        const [gone, viewer, editor] = [userMember('viewer'), userMember('viewer'), userMember('editor')];
        const team = teamMember('viewer');
        const members = [gone.member, viewer.member, editor.member, team.member];
        // The first of them is the sync's own.
        exec
          .withArgs(permissionsUrl(KB), HttpMethod.POST, sinon.match.any, sinon.match((body: any) => body.userIds.includes(gone.id)))
          .onSecondCall()
          .resolves(respond(400, { detail: 'refused by the collection' }));
        await failingSync(members, { members });
        expect(state()).to.deep.equal({
          users: { [OWNER_ID]: 'OWNER', [viewer.id]: 'READER', [editor.id]: 'WRITER' }, teams: [team.id],
        });
      });
    });

    it('takes back a raised role from a person removed meanwhile, and leaves it when the project cannot be read', async () => {
      const raised = userMember('editor');
      const start = () => {
        users.set(raised.id, 'READER');
        stored = project({ members: [raised.member] });
      };

      start();
      after = {
        method: HttpMethod.POST,
        run: () => { (Project.findOne as unknown as sinon.SinonStub).onCall(1).rejects(new Error('store down')); stored = project(); },
      };
      await expectRejection(sync(), ServiceUnavailableError);
      expect(users.has(raised.id), 'read again: no longer a member').to.equal(false);

      start();
      after = {
        method: HttpMethod.POST,
        run: () => { (Project.findOne as unknown as sinon.SinonStub).rejects(new Error('store down')); },
      };
      await expectRejection(sync(), ServiceUnavailableError);
      expect(users.has(raised.id), 'not readable: had access before').to.equal(true);
    });

    it('takes the others back when one of the people it added is gone', async () => {
      const [gone, added] = [userMember('viewer'), userMember('viewer')];
      stored = project({ members: [gone.member, added.member] });
      exec
        .withArgs(permissionsUrl(KB), HttpMethod.DELETE, sinon.match.any, sinon.match((body: any) => body.userIds.includes(gone.id)))
        .resolves(respond(400));
      after = {
        method: HttpMethod.POST,
        run: () => {
          stored = project();
          exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(respond(500));
        },
      };

      await expectRejection(sync(), ServiceUnavailableError);

      expect(users.has(added.id)).to.equal(false);
    });

    it('says so when it can no longer take back what it added, as the caller lost their own access', async () => {
      const added = userMember('viewer');
      stored = project({ members: [added.member] });
      after = {
        method: HttpMethod.POST,
        run: () => {
          stored = project({ userId: 'restored' });
          exec.withArgs(permissionsUrl(KB)).resolves(respond(404));
        },
      };
      const error = sinon.stub(Logger.prototype, 'error');

      await expectRejection(sync(), ServiceUnavailableError);

      expect(users.get(added.id)).to.equal('READER');
      expect(error.getCalls().some((c) => c.args[0].includes('could not be taken back'))).to.equal(true);
    });

    it('stops after a bounded number of passes when the access keeps changing', async () => {
      users.set('outsider', 'READER');
      const again = () => {
        users.set('outsider', 'READER');
        after = { method: HttpMethod.DELETE, run: again };
      };
      after = { method: HttpMethod.DELETE, run: again };

      await expectRejection(sync(), ServiceUnavailableError, /was saved, but access to its files may not match/);

      expect(writes()).to.have.length(5);
    });

    for (const [what, between] of [
      ['lowered', ['viewer']],
      ['taken off', []],
    ] as const) {
      it(`gives a person ${what} while it runs their access again when the project does`, async () => {
        const { id, member } = userMember('editor');
        const saves = [between.map((role) => ({ ...member, role })), [member]];
        const next = () => {
          stored = project({ members: saves.shift() });
          if (saves.length > 0) after = { method: what === 'lowered' ? HttpMethod.POST : HttpMethod.DELETE, run: next };
        };
        stored = project({ members: [member] });
        after = { method: HttpMethod.POST, run: next };

        await sync();

        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', [id]: 'WRITER' });
      });
    }

    it('does not repeat a grant that the list leaves out', async () => {
      const inactive = userMember('viewer');
      stored = project({ members: [inactive.member] });
      after = { method: HttpMethod.POST, run: () => { users.delete(inactive.id); } };

      await sync();

      expect(writes()).to.have.length(1);
    });

    for (const [label, answer] of [
      ['fails', respond(500)],
      ['is empty', respond(200, { permissions: [] })],
      ['has no list', respond(200)],
    ] as const) {
      it(`takes nothing away when the read of the access ${label}`, async () => {
        users.set('outsider', 'READER');
        exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(answer);
        const error = sinon.stub(Logger.prototype, 'error');

        await expectRejection(sync(), ServiceUnavailableError, /Make the same change again/);

        expect(writes()).to.deep.equal([]);
        const logged = error.getCalls().find((c) => c.args[0].includes('could not be brought up to date'));
        expect(logged?.args[1]).to.deep.equal({ projectId: PROJECT_ID, knowledgeBaseId: KB });
      });
    }

    it('takes nothing away when the project cannot be read', async () => {
      users.set('outsider', 'READER');
      (Project.findOne as unknown as sinon.SinonStub).rejects(new Error('store down'));
      await expectRejection(sync(), ServiceUnavailableError);
      expect(exec.called).to.equal(false);
    });

    it('sends no grant when a token may not read who has access, as one limited to other collections', async () => {
      stored = project({ visibility: 'org', members: [userMember('viewer').member] });
      exec.withArgs(permissionsUrl(KB), HttpMethod.GET, HEADERS).resolves(respond(403, { detail: 'outside the connection' }));
      await expectRejection(sync(), ForbiddenError);
      expect(writes()).to.deep.equal([]);
    });

    describe('the limit of the token a project is shared with', () => {
      const limit = { apps: [KB], recordGroups: [], records: [] };
      const sent = () =>
        exec.getCalls().filter((c) => c.args[1] === HttpMethod.POST).map((c) => claimsOf(c.args[2]));
      beforeEach(() => {
        stored = project({ visibility: 'org', members: [userMember('viewer').member] });
      });

      ([
        ['goes with every grant', limit, limit],
        ['that names nothing reaches nothing', {}, { apps: [], recordGroups: [], records: [] }],
        ['that cannot be read reaches nothing', 'all', { apps: [], recordGroups: [], records: [] }],
        ['is said to be none when there is none', null, null],
      ] as const).forEach(([title, given, expected]) => {
        it(title, async () => {
          setContextKnowledgeLimit(given);
          await sync();
          expect(sent()).to.have.length(2);
          for (const claims of sent()) expect(claims.knowledgeLimit).to.deep.equal(expected);
        });
      });

      it('has to be known: nothing is sent without the context of the request', async () => {
        await runWithRequestContext({ rootId: 'other' }, () => expectRejection(sync(), ServiceUnavailableError));
        expect(sent()).to.deep.equal([]);
      });
    });

    it('says that the project is saved when a token may not change the access, and a repeat finishes it', async () => {
      teams.add(ALL);
      const refuse = exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE);
      refuse.onFirstCall().resolves(respond(403, { detail: 'Insufficient scope' }));
      refuse.callsFake(async () => { teams.clear(); return respond(200); });

      await expectRejection(sync(), ForbiddenError, /^The project was saved, but/);
      await sync();

      expect(teams.size).to.equal(0);
    });

    it('leaves the grant of a caller who is not the project owner, and gives the owner theirs', async () => {
      users = new Map([['first-opener', 'OWNER'], ['outsider', 'READER']]);

      await sync('first-opener');

      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', 'first-opener': 'OWNER' });
      await sync();
      expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
    });

    describe('the check that needs nobody', () => {
      const MINUTE = 60_000;
      let clock: sinon.SinonFakeTimers;
      /** Requests to limit the access, as sent. */
      let limits: Array<{ headers: Record<string, string>; body: any }>;
      /** Runs once, before the connectors service answers the next limit. */
      let meanwhile: (() => Promise<void> | void) | undefined;
      let ownersLeft: number;
      /** Grants the check itself sent, with the note that stood then. */
      let gifts: Array<{ uri: string; headers: Record<string, string>; body: any; mark: string | null }>;
      /** People who are gone or deactivated: the connectors service answers 410. */
      let gone: Set<string>;
      const RANK: Record<string, number> = { READER: 1, WRITER: 2, OWNER: 3 };
      const check = () => checkFileAccess(appConfig, ORG_ID, PROJECT_ID, mark);
      /** The process ends right after a request of the save was answered: nothing after it runs. */
      const endsAfterGrant = async () => {
        stored = project({ visibility: 'org' });
        after = { method: HttpMethod.POST, run: () => new Promise<void>(() => undefined) };
        void sync();
        for (let i = 0; i < 50 && !teams.has(ALL); i++) await new Promise((resolve) => setImmediate(resolve));
        expect([...teams], 'left open').to.deep.equal([ALL]);
        stored = project();
      };

      beforeEach(() => {
        clock = sinon.useFakeTimers({ now: Date.now(), toFake: ['Date'] });
        limits = [];
        meanwhile = undefined;
        ownersLeft = 0;
        gifts = [];
        gone = new Set();
        sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
          const body = JSON.parse(this.body);
          if (this.uri === permissionsUrl(KB)) {
            gifts.push({ uri: this.uri, headers: this.headers, body, mark });
            if (gone.has(body.userIds[0])) return respond(410, { detail: 'gone' });
            if (refused(HttpMethod.POST, body)) return respond(400, { detail: 'refused by the collection' });
            body.userIds.forEach((id: string) => users.set(id, body.role));
            return respond(200);
          }
          limits.push({ headers: this.headers, body });
          const run = meanwhile;
          meanwhile = undefined;
          await run?.();
          let closed = 0;
          let lowered = 0;
          const owned = [...users].some(([id, role]) => role === 'OWNER' && body.users[id] === 'OWNER');
          const kept = [...users].filter(([id, role]) => !owned && !body.ownerGone && role === 'OWNER' && body.users[id] !== 'OWNER');
          ownersLeft = Math.max(ownersLeft, kept.length);
          for (const [id, role] of [...users]) {
            const most = body.users[id];
            if (kept.some(([who]) => who === id)) continue;
            if (!most) closed += Number(users.delete(id));
            else if (RANK[role]! > RANK[most]!) { users.set(id, most); lowered += 1; }
          }
          for (const id of [...teams]) if (!(id in body.teams)) closed += Number(teams.delete(id));
          return respond(200, { found: true, closed, lowered, ownersLeft: body.ownerGone ? 0 : ownersLeft, owned });
        });
      });

      it('notes every grant before it is sent, and ends each after 30 seconds', async () => {
        const viewer = userMember('viewer');
        const team = teamMember('viewer');
        stored = project({ members: [viewer.member, team.member] });
        const seen: Array<string | null> = [];
        const answer = exec.getCall.bind(exec);
        exec.withArgs(permissionsUrl(KB), HttpMethod.POST).callsFake(async (_u, _m, _h, body: any) => {
          seen.push(mark);
          body.userIds.forEach((id: string) => users.set(id, body.role));
          body.teamIds.forEach((id: string) => teams.add(id));
          return respond(200);
        });
        await sync();
        expect(seen).to.have.length(2);
        expect(new Set(seen).size, 'one of its own each').to.equal(2);
        for (const m of seen) expect(m).to.match(/^\d+:[0-9a-f-]+$/);
        for (let i = 0; i < exec.callCount; i++) expect(answer(i).args[4]).to.deep.equal({ timeoutMs: 30_000 });
      });

      it('sends no grant when the note cannot be stored', async () => {
        stored = project({ visibility: 'org', members: [userMember('viewer').member] });
        (getProjectRepository().moveAccessMark as sinon.SinonStub).rejects(new Error('store down'));
        await expectRejection(sync(), ServiceUnavailableError, /Make the same change again/);
        expect(bodiesSentTo(exec, permissionsUrl(KB), HttpMethod.POST)).to.deep.equal([]);
        expect(teams.size).to.equal(0);
      });

      it('notes nothing when nothing is given', async () => {
        await sync();
        expect(mark).to.equal(null);
      });

      it('takes away what a process that ended had given, without a sign-in of anybody', async () => {
        await endsAfterGrant();
        clock.tick(MINUTE);
        expect(await check()).to.equal(1);
        expect([...teams]).to.deep.equal([]);
        const { headers, body } = limits[0]!;
        expect(body).to.deep.equal({ collectionId: KB, users: { [OWNER_ID]: 'OWNER' }, teams: {} });
        const claims = claimsOf(headers);
        expect(claims).to.include({ orgId: ORG_ID });
        expect(claims.scopes).to.deep.equal(['principal:erase']);
        expect(claims).to.not.have.property('userId');
      });

      it('takes away a grant that is written only after a check, and is done once none can be', async () => {
        await endsAfterGrant();
        teams.clear();
        const noted = mark;
        clock.tick(MINUTE);
        await check();
        expect(mark, 'still to check').to.equal(noted);
        teams.add(ALL);
        clock.tick(LONGEST_GRANT_MS);
        await check();
        expect([...teams]).to.deep.equal([]);
        expect(mark).to.equal('');
      });

      it('lowers a role that a sync which could not finish left on somebody who may only view by now', async () => {
        const person = userMember('editor');
        stored = project({ members: [person.member] });
        after = {
          method: HttpMethod.POST,
          run: () => {
            stored = project({ members: [{ ...person.member, role: 'viewer' }] });
            exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(respond(500));
          },
        };
        await expectRejection(sync(), ServiceUnavailableError);
        expect(users.get(person.id)).to.equal('WRITER');
        clock.tick(MINUTE);
        await check();
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', [person.id]: 'READER' });
      });

      it('leaves a project alone that was noted a moment ago, as its save is still at work', async () => {
        await endsAfterGrant();
        const noted = mark;
        clock.tick(MINUTE - 1);
        expect(await check()).to.equal(0);
        expect(limits).to.have.length(0);
        expect(mark).to.equal(noted);
      });

      it('names the most that the project gives, and is done with one never checked', async () => {
        const editor = userMember('editor');
        const viewer = userMember('viewer');
        const team = teamMember('editor');
        const readers = teamMember('viewer');
        stored = project({
          visibility: 'org',
          members: [editor.member, viewer.member, team.member, readers.member, { principalType: 'user', principalId: OWNER_ID, role: 'viewer' }],
        });
        users.set(viewer.id, 'WRITER');
        expect(await check()).to.equal(1);
        expect(limits[0]!.body).to.deep.equal({
          collectionId: KB,
          users: { [editor.id]: 'WRITER', [viewer.id]: 'READER', [OWNER_ID]: 'OWNER' },
          teams: { [team.id]: 'WRITER', [readers.id]: 'READER', [ALL]: 'READER' },
        });
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', [viewer.id]: 'READER' });
        expect(mark).to.equal('');
      });

      it('keeps the access of a project shared again while the check runs', async () => {
        teams.add(ALL);
        let saved: Promise<void> | undefined;
        meanwhile = async () => {
          // Saved after the check read the project, before the check takes anything away.
          stored = project({ visibility: 'org' });
          saved = sync();
          await new Promise((resolve) => setTimeout(resolve, 50));
          expect(exec.called, 'the save waits').to.equal(false);
        };
        await check();
        expect([...teams]).to.deep.equal([]);
        await saved;
        expect([...teams]).to.deep.equal([ALL]);
        expect(mark, 'checked again, as access was given').to.match(/^\d+:/);
      });

      it('takes nothing away that the project gives when the save came first', async () => {
        stored = project({ visibility: 'org' });
        await sync();
        clock.tick(MINUTE);
        expect(await check()).to.equal(0);
        expect([...teams]).to.deep.equal([ALL]);
      });

      it('does not clear the note of a grant that came after a check stopped counting', async () => {
        let newer: string | null = null;
        meanwhile = async () => {
          clock.tick(2 * MINUTE);
          await markAccess(PROJECT_ID);
          newer = mark;
        };
        await check();
        expect(newer).to.match(/^\d+:/);
        expect(mark).to.equal(newer);
      });

      it('two servers check a project once', async () => {
        const seen = mark;
        await Promise.all([1, 2].map(() => checkFileAccess(appConfig, ORG_ID, PROJECT_ID, seen)));
        expect(limits).to.have.length(1);
      });

      it('is taken over when the server that checked it ended', async () => {
        await endsAfterGrant();
        const noted = mark;
        clock.tick(MINUTE);
        mark = `checking:${Date.now()}:${noted}`;
        expect(await check(), 'the other one still counts').to.equal(0);
        clock.tick(MINUTE);
        expect(await check()).to.equal(1);
        expect(mark).to.equal(noted);
      });

      it('stays to be checked after a failure, and while an owner the project does not name is kept', async () => {
        await endsAfterGrant();
        const noted = mark;
        clock.tick(2 * LONGEST_GRANT_MS);
        const execute = AIServiceCommand.prototype.execute as sinon.SinonStub;
        execute.onCall(0).resolves(respond(503));
        await expectRejection(check(), Error, /answered 503/);
        expect(mark).to.equal(`checking:${Date.now()}:${noted}`);
        clock.tick(MINUTE);
        ownersLeft = 1;
        await check();
        expect(mark).to.equal(`wait:${Date.now() + 2 * MINUTE}:0:${noted}`);
        ownersLeft = 0;
        await check();
        expect(mark).to.equal('');
      });

      it("gives the project's stored owner, and nobody else, the owner's grant, and then the former owner's goes", async () => {
        const viewer = userMember('viewer');
        stored = project({ userId: 'next', members: [viewer.member] });
        clock.tick(2 * LONGEST_GRANT_MS);

        await check();

        expect(gifts).to.have.length(1);
        expect(gifts[0]!.body).to.deep.equal({ userIds: ['next'], teamIds: [], role: 'OWNER', byProject: true });
        const claims = claimsOf(gifts[0]!.headers);
        expect(claims).to.deep.include({ orgId: ORG_ID, scopes: ['project-files:grant'] });
        expect(claims).to.not.have.property('userId');
        // Noted before it was sent, and to be checked as long as any grant.
        expect(gifts[0]!.mark).to.equal(`checking:${Date.now()}:${mark}`);
        expect(mark).to.match(new RegExp(`^${Date.now()}:`));
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER', next: 'OWNER' });

        ownersLeft = 0;
        clock.tick(MINUTE);
        expect(await check()).to.equal(1);
        expect(state().users).to.deep.equal({ next: 'OWNER' });
        clock.tick(LONGEST_GRANT_MS);
        await check();
        expect(mark).to.equal('');
        expect(gifts).to.have.length(1);
      });

      it('keeps no other owner for one who is gone, waits longer each time, and gives them the files once they are back', async () => {
        const viewer = userMember('viewer');
        stored = project({ userId: 'gone', members: [viewer.member, { principalType: 'user', principalId: OWNER_ID, role: 'viewer' }] });
        users.set('other', 'OWNER');
        users.set('gone', 'READER');
        gone.add('gone');
        sinon.stub(Logger.prototype, 'warn');
        expect(await check()).to.equal(2);
        expect(limits.map((l) => l.body.ownerGone)).to.deep.equal([undefined, true]);
        expect(limits[1]!.body).to.deep.equal({ ...limits[0]!.body, ownerGone: true });
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'READER', gone: 'READER' });

        ownersLeft = 0;
        const waits: number[] = [];
        for (let i = 0; i < 12; i++) {
          const [, until, checks] = mark!.split(':');
          expect(checks).to.equal(String(i + 1));
          waits.push((Number(until) - Date.now()) / MINUTE);
          clock.tick(Number(until) - Date.now());
          await check();
        }
        expect(waits).to.deep.equal([2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 1440, 1440]);
        expect(limits, 'with no other owner left, one request a check').to.have.length(14);

        const list = sinon.stub(getProjectRepository(), 'list').resolves({ total: 1, rows: [project({ userId: 'gone' })] } as any);
        await checkOwnedSoon(ORG_ID, 'gone');
        expect(list.firstCall.args.slice(0, 2)).to.deep.equal([ORG_ID, 'gone']);
        expect(mark).to.equal('0:');
        gone.clear();
        await check();
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'READER', gone: 'OWNER' });
        expect(mark).to.match(new RegExp(`^${Date.now()}:`));
      });

      [400, 403, 404, 409, 429].forEach((statusCode) => {
        it(`keeps the other owner, and the note, when the grant is refused with ${statusCode}`, async () => {
          stored = project({ userId: 'next' });
          const warn = sinon.stub(Logger.prototype, 'warn');
          const execute = AIServiceCommand.prototype.execute as sinon.SinonStub;
          execute.onCall(1).resolves(respond(statusCode));
          await check();
          expect(limits).to.have.length(1);
          expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
          expect(mark).to.equal(`wait:${Date.now() + 2 * MINUTE}:0:0:`);
          expect(warn.firstCall.args[1]).to.deep.equal({ projectId: PROJECT_ID, statusCode });
        });
      });

      it('waits no longer each time while another owner is left, and does once nobody holds the role', async () => {
        stored = project({ userId: 'next' });
        unknown.add('next');
        sinon.stub(Logger.prototype, 'warn');
        const waits: number[] = [];
        const again = async () => {
          clock.tick(Math.max(0, Number(mark?.split(':')[1]) - Date.now()) || 0);
          await check();
          waits.push((Number(mark!.split(':')[1]) - Date.now()) / MINUTE);
        };
        for (let i = 0; i < 3; i++) await again();
        expect(waits).to.deep.equal([2, 2, 2]);
        users.clear();
        ownersLeft = 0;
        for (let i = 0; i < 3; i++) await again();
        expect(waits.slice(3)).to.deep.equal([2, 4, 8]);
      });

      it('ends the wait that a check stores while the person returns', async () => {
        sinon.stub(getProjectRepository(), 'list').resolves({ total: 1, rows: [project()] } as any);
        mark = `checking:${Date.now()}:wait:5:3:0:`;
        const soon = checkOwnedSoon(ORG_ID, OWNER_ID);
        await new Promise((resolve) => setTimeout(resolve, 20));
        mark = `wait:${Date.now() + MINUTE}:4:0:`;
        await soon;
        expect(mark).to.equal('0:');
      });

      it('is not done with files that have no owner, and the next save ends the wait', async () => {
        stored = project({ userId: 'next' });
        users.clear();
        unknown.add('next');
        sinon.stub(Logger.prototype, 'warn');
        await check();
        expect(mark).to.match(/^wait:\d+:1:0:$/);
        unknown.clear();
        // Nobody can read who has access, so the save can't give it; its note has the files checked.
        await expectRejection(sync(), ServiceUnavailableError);
        expect(mark).to.match(/^\d+:/);
        clock.tick(MINUTE);
        await check();
        expect(state().users).to.deep.equal({ next: 'OWNER' });
      });

      it('does not wait while a grant sent before can still be written', async () => {
        await endsAfterGrant();
        const noted = mark;
        stored = project({ userId: 'gone' });
        gone.add('gone');
        sinon.stub(Logger.prototype, 'warn');
        clock.tick(MINUTE);
        await check();
        expect(mark).to.equal(noted);
      });

      it('leaves another note alone when a person is back, and does not fail their return', async () => {
        const list = sinon.stub(getProjectRepository(), 'list').resolves({ total: 1, rows: [project()] } as any);
        for (const m of [null, '', '5:x', 'checking:5:0:']) {
          mark = m;
          await checkOwnedSoon(ORG_ID, OWNER_ID);
          expect(mark).to.equal(m);
        }
        list.rejects(new Error('store down'));
        sinon.stub(Logger.prototype, 'warn');
        await checkOwnedSoon(ORG_ID, OWNER_ID);
      });

      it('asks an older connectors service for no grant', async () => {
        stored = project({ userId: 'next' });
        const execute = AIServiceCommand.prototype.execute as sinon.SinonStub;
        execute.onCall(0).resolves(respond(200, { found: true, closed: 0, lowered: 0, ownersLeft: 1 }));
        await check();
        expect(gifts).to.have.length(0);
        expect(mark).to.match(/^wait:\d+:0:0:$/);
      });

      it('sends no grant when another save or check has noted the project meanwhile', async () => {
        stored = project({ userId: 'next' });
        meanwhile = async () => {
          clock.tick(2 * MINUTE);
          await markAccess(PROJECT_ID);
        };
        await check();
        expect(gifts).to.have.length(0);
        expect(mark).to.match(/^\d+:/);
      });

      it('stays noted when the answer to the grant is lost', async () => {
        stored = project({ userId: 'next' });
        const execute = AIServiceCommand.prototype.execute as sinon.SinonStub;
        execute.onCall(1).resolves(respond(503));
        await expectRejection(check(), Error, /answered 503/);
        expect(mark).to.match(new RegExp(`^checking:${Date.now()}:${Date.now()}:`));
      });

      it("touches nothing of another organization's project", async () => {
        stored = project({ orgId: OTHER_ORG_ID });
        expect(await check()).to.equal(0);
        expect(limits).to.have.length(0);
      });

      it('a save whose access could not be taken away is noted, for a server that knows nothing of it', async () => {
        teams.add(ALL);
        exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).resolves(respond(503));
        await expectRejection(sync(), ServiceUnavailableError);
        expect(mark).to.match(/^\d+:/);
        clock.tick(MINUTE);
        await check();
        expect([...teams]).to.deep.equal([]);
      });

      it('so is a removed member who could not be taken off', async () => {
        stored = project({ userId: 'restored' });
        users.set('viewer', 'READER').set('restored', 'OWNER');
        exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).resolves(respond(503));
        await expectRejection(
          ProjectKnowledgeBaseService.closeToRemovedMember(appConfig, HEADERS, stored, OWNER_ID, 'viewer', 'user'),
          ServiceUnavailableError,
        );
        expect(mark).to.match(/^\d+:/);
      });

      it('so are files that could not be closed while one is added', async () => {
        teams.add(ALL);
        exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).resolves(respond(503));
        exec.withArgs(`${KB_URL}/${KB}`, HttpMethod.GET).resolves(respond(200, { id: KB, userRole: 'OWNER' }));
        expect(await ProjectKnowledgeBaseService.ensureLinkedKb(appConfig, HEADERS, ORG_ID, PROJECT_ID)).to.equal(KB);
        expect(mark).to.match(/^\d+:/);
      });

      it("the owner's next list takes it away too", async () => {
        sinon.stub(getProjectRepository(), 'list').callsFake(async () => ({ rows: [stored], total: 1 }));
        const list = () => ProjectKnowledgeBaseService.reconcileOwnedOnce(appConfig, HEADERS, ORG_ID, OWNER_ID);
        await list();
        teams.add(ALL);
        exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).onFirstCall().resolves(respond(503));
        await expectRejection(sync(), ServiceUnavailableError);
        await list();
        expect(exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).callCount).to.equal(2);
      });
    });

    describe('reconcileOwnedOnce', () => {
      const check = (orgId: string) =>
        ProjectKnowledgeBaseService.reconcileOwnedOnce(appConfig, HEADERS, orgId, OWNER_ID);
      const reads = () => exec.getCalls().filter((c) => c.args[1] === HttpMethod.GET).length;
      const stubProjects = () =>
        sinon.stub(getProjectRepository(), 'list').callsFake(async (_org, _user, q) => ({
          rows: q.skip === 0 ? [makeProject()] : [stored],
          total: 101,
        }));

      beforeEach(() => {
        users.set('outsider', 'WRITER');
        teams.add('team-x').add(ALL);
      });

      it('takes a person, a team and the organization off a private project, once for all projects of the owner', async () => {
        const list = stubProjects();

        await check('org-listed');

        expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER' }, teams: [] });
        expect(list.getCalls().map((c) => c.args[2].skip)).to.deep.equal([0, 100]);
        expect(list.firstCall.args.slice(0, 2)).to.deep.equal(['org-listed', OWNER_ID]);
        expect(list.firstCall.args[2]).to.include({ scope: 'mine', includeArchived: true });
        await check('org-listed');
        expect(list.callCount, 'not asked again').to.equal(2);
      });

      for (const status of [403, 503]) {
        it(`tries again at the next list after a ${status}`, async () => {
          stubProjects();
          let refusing = true;
          exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).callsFake(async (_uri, _method, _headers, body: any) => {
            if (refusing) return respond(status);
            body.userIds.forEach((id: string) => users.delete(id));
            body.teamIds.forEach((id: string) => teams.delete(id));
            return respond(200);
          });

          await check(`org-${status}`);

          expect(state().teams).to.deep.equal([ALL, 'team-x'].sort());
          refusing = false;
          await check(`org-${status}`);
          expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER' }, teams: [] });
          const asked = reads();
          await check(`org-${status}`);
          expect(reads()).to.equal(asked);
        });
      }

      it('one project that is refused does not hold up the next one', async () => {
        const other = '507f1f77bcf86cd799439099';
        sinon.stub(getProjectRepository(), 'list').resolves({
          rows: [project({ _id: other }), stored], total: 2,
        });
        exec.onFirstCall().resolves(respond(403));

        await check('org-two');

        expect(state()).to.deep.equal({ users: { [OWNER_ID]: 'OWNER' }, teams: [] });
      });

      it('does not throw when the projects cannot be listed', async () => {
        sinon.stub(getProjectRepository(), 'list').rejects(new Error('down'));
        await check('org-down');
        expect(exec.called).to.equal(false);
      });
    });

    describe('closeToRemovedMember', () => {
      const close = (callerUserId: string, memberId = callerUserId, saved = project()) =>
        ProjectKnowledgeBaseService.closeToRemovedMember(appConfig, HEADERS, saved, callerUserId, memberId, 'user');

      it('brings all access up to date for the owner', async () => {
        users.set('outsider', 'READER');
        await close(OWNER_ID);
        expect(state().users).to.deep.equal({ [OWNER_ID]: 'OWNER' });
      });

      it('takes only their own access from somebody who left, without reading the others', async () => {
        const left = userMember('editor');
        users.set(left.id, 'WRITER').set('outsider', 'READER');

        await close(left.id);

        expect(writes()).to.deep.equal([[HttpMethod.DELETE, { userIds: [left.id], teamIds: [], byProject: true }]]);
        expect(exec.calledOnce).to.equal(true);
      });

      it('takes only the removed member when the project went back to a restored owner meanwhile', async () => {
        // The project is back with them; their grant follows when the restore gets to the collection.
        stored = project({ userId: 'restored' });

        await close(OWNER_ID, 'viewer', stored);
        expect(state().users, 'already gone').to.deep.equal({ [OWNER_ID]: 'OWNER' });

        users.set('viewer', 'READER');
        await close(OWNER_ID, 'viewer', stored);
        expect(state().users, 'given back by a sync under way').to.deep.equal({ [OWNER_ID]: 'OWNER' });
        expect(writes().every(([, body]) => !(body as any).userIds.includes(OWNER_ID))).to.equal(true);

        users.delete(OWNER_ID);
        users.set('restored', 'OWNER');
        await ProjectKnowledgeBaseService.syncMemberPermissions(appConfig, HEADERS, stored);
        expect(state().users).to.deep.equal({ restored: 'OWNER' });
      });

      it('leaves the access of a removed person who is the owner now', async () => {
        stored = project({ userId: 'restored' });
        await close(OWNER_ID, 'restored', stored);
        expect(exec.called).to.equal(false);
      });

      it('leaves the access of somebody who was added again', async () => {
        const back = userMember('viewer');
        stored = project({ members: [back.member] });
        await close(back.id);
        expect(exec.called).to.equal(false);
      });

      describe('when the connector service answers 404 to the removal', () => {
        const deleteAnswers404 = () => exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).resolves(respond(404));
        const handedBack = () => {
          stored = project({ userId: 'restored' });
          users.set('viewer', 'READER');
        };

        it('is an error when the caller has no access to the files any more: the member may still have theirs', async () => {
          handedBack();
          exec.withArgs(permissionsUrl(KB)).resolves(respond(404));
          const error = sinon.stub(Logger.prototype, 'error');

          await expectRejection(close(OWNER_ID, 'viewer', stored), ForbiddenError, /was saved, but .* You can't change that access/);

          const logged = error.getCalls().find((c) => c.args[0].includes('could not be brought up to date'));
          expect(logged?.args[1]).to.include({ projectId: PROJECT_ID, knowledgeBaseId: KB, statusCode: 404 });
        });

        it('is an error when the list still names the member', async () => {
          handedBack();
          deleteAnswers404();
          await expectRejection(close(OWNER_ID, 'viewer', stored), ServiceUnavailableError);
        });

        it('is done when the list does not name the member', async () => {
          handedBack();
          users.delete('viewer');
          deleteAnswers404();
          await close(OWNER_ID, 'viewer', stored);
        });

        it('is done for somebody who left, without reading the list', async () => {
          deleteAnswers404();
          await close('left');
          expect(exec.calledOnce).to.equal(true);
        });
      });

      it('answers an error when their access could not be taken', async () => {
        exec.withArgs(permissionsUrl(KB), HttpMethod.DELETE).resolves(respond(500));
        await expectRejection(close('left'), ServiceUnavailableError);
      });
    });
  });

  describe('what a project gives a team on its files', () => {
    const ALL = `all_${ORG_ID}`;
    const KB = 'kb-1';
    let stored: any;
    /** Each team's grant: the level it names, or null when it was made without one. */
    let grants: Map<string, string | null>;
    /** False: a connector service from before levels, which lists none and has no route to set one. */
    let knowsLevels: boolean;
    let after: { uri: string; run: () => Promise<void> | void } | undefined;

    const team = (id: string, role: 'editor' | 'viewer') => ({ principalType: 'team', principalId: id, role });
    const project = (...members: any[]) => makeProject({ linkedKnowledgeBaseId: KB, members });
    const levelUrl = `${KB_URL}/${KB}/internal/team-level`;
    const sync = (gives: 'all' | 'members' | 'nothing') =>
      ProjectKnowledgeBaseService.syncMemberPermissions(appConfig, HEADERS, stored, gives);
    const open = () => ProjectKnowledgeBaseService.giveTeamsTheirLevel(appConfig, stored);
    const sent = () => exec.getCalls().filter((c) => c.args[1] !== HttpMethod.GET);

    beforeEach(() => {
      (ProjectKnowledgeBaseService as any).levelledTeams.clear();
      stored = project();
      grants = new Map();
      knowsLevels = true;
      after = undefined;
      sinon.stub(Project, 'findOne').callsFake((async () => stored) as any);
      exec.callsFake(async (uri: string, method: HttpMethod, _headers: unknown, body: any) => {
        let answer = respond(200);
        if (method === HttpMethod.GET) {
          answer = respond(200, {
            permissions: [
              { id: 'key-owner', type: 'USER', userId: OWNER_ID, role: 'OWNER' },
              ...[...grants].map(([id, teamRole]) => ({
                id, type: 'TEAM', userId: null, role: null, ...(knowsLevels && { teamRole }),
              })),
            ],
          });
        } else if (uri === levelUrl && !knowsLevels) {
          answer = respond(404, { detail: 'Not Found' });
        } else if (uri === levelUrl) {
          const changedTeams = body.teamIds.filter((id: string) =>
            body.role === 'READER' ? grants.has(id) && grants.get(id) !== 'READER' : grants.get(id) === null,
          );
          changedTeams.forEach((id: string) => grants.set(id, body.role));
          answer = respond(200, { changedTeams });
        } else if (method === HttpMethod.POST) {
          // The organization's team never gets more than READER.
          body.teamIds.forEach((id: string) => grants.set(id, knowsLevels ? (id === ALL ? 'READER' : body.role) : null));
        } else {
          body.teamIds.forEach((id: string) => grants.delete(id));
        }
        const next = after;
        if (next?.uri === uri) {
          after = undefined;
          await next.run();
        }
        return answer;
      });
    });

    it('a sharing change moves a team between "Can edit" and "Can view", both ways', async () => {
      stored = project(team('t', 'editor'));
      await sync('members');
      expect(grants.get('t')).to.equal('WRITER');
      stored = project(team('t', 'viewer'));
      await sync('members');
      expect(grants.get('t')).to.equal('READER');
      stored = project(team('t', 'editor'));
      await sync('members');
      expect(grants.get('t')).to.equal('WRITER');
    });

    for (const role of ['viewer', 'editor'] as const) {
      for (const gives of ['members', 'all'] as const) {
        it(`opens the files to the organization's team when it is a member as ${role}, asked for once (gives ${gives})`, async () => {
          stored = project(team(ALL, role));
          await sync(gives);
          expect(Object.fromEntries(grants)).to.deep.equal({ [ALL]: 'READER' });
          expect(sent().map((c) => c.args[3])).to.deep.equal([
            { userIds: [], teamIds: [ALL], role: 'READER', byProject: true },
          ]);
        });
      }

      it(`closes the files to the organization's team when it is no longer a member (was ${role})`, async () => {
        stored = project(team(ALL, role));
        await sync('members');
        expect(grants.has(ALL)).to.equal(true);
        stored = project();
        await ProjectKnowledgeBaseService.closeToRemovedMember(appConfig, HEADERS, stored, OWNER_ID, ALL, 'team');
        expect(grants.has(ALL)).to.equal(false);
      });
    }

    it('opening a project with very many teams asks for at most 500 at once', async () => {
      const ids = Array.from({ length: 501 }, (_, i) => `t${i}`);
      ids.forEach((id) => grants.set(id, null));
      stored = project(...ids.map((id) => team(id, 'editor')));
      await open();
      expect(sent().map((c) => c.args[3].teamIds.length)).to.deep.equal([500, 1]);
      expect([...grants.values()].every((level) => level === 'WRITER')).to.equal(true);

      // None may edit any more by the time they are raised: all are lowered again.
      (ProjectKnowledgeBaseService as any).levelledTeams.clear();
      ids.forEach((id) => grants.set(id, null));
      after = { uri: levelUrl, run: () => { stored = project(...ids.map((id) => team(id, 'viewer'))); } };
      exec.resetHistory();
      await open();
      expect(sent().map((c) => [c.args[3].role, c.args[3].teamIds.length]))
        .to.deep.equal([['WRITER', 500], ['WRITER', 1], ['READER', 500], ['READER', 1]]);
      expect([...grants.values()].every((level) => level === 'READER')).to.equal(true);
    });

    it('raises a team again that was lowered while it runs', async () => {
      const saves = [project(team('t', 'viewer')), project(team('t', 'editor'))];
      const next = () => {
        // Reads and writes have one address: only a write is followed by a save.
        const wrote = exec.lastCall.args[1] !== HttpMethod.GET;
        if (wrote) stored = saves.shift();
        if (saves.length > 0) after = { uri: wrote ? levelUrl : permissionsUrl(KB), run: next };
      };
      stored = project(team('t', 'editor'));
      after = { uri: permissionsUrl(KB), run: next };
      await sync('members');
      expect(sent().map((c) => c.args[3].role)).to.deep.equal(['WRITER', 'READER', 'WRITER']);
      expect(grants.get('t')).to.equal('WRITER');
    });

    it('lowering gives no access back that was taken away since the list was read', async () => {
      stored = project(team('t', 'viewer'));
      grants = new Map([['t', 'WRITER']]);
      after = { uri: permissionsUrl(KB), run: () => { grants.delete('t'); } };
      await sync('nothing');
      expect(sent().map((c) => c.args[0])).to.deep.equal([levelUrl]);
      expect(grants.has('t')).to.equal(false);
    });

    describe('a team left reading by a lowering that arrived after a newer save made it an editor', () => {
      beforeEach(() => {
        stored = project(team('t', 'editor'));
        grants = new Map([['t', 'READER']]);
      });

      it('may edit again once the owner opens the project', async () => {
        await sync('nothing');
        expect(grants.get('t')).to.equal('WRITER');
      });

      it('is raised once more when it is lowered again in the same call', async () => {
        after = { uri: permissionsUrl(KB), run: () => { after = { uri: permissionsUrl(KB), run: () => { grants.set('t', 'READER'); } }; } };
        await sync('members');
        expect(grants.get('t')).to.equal('WRITER');
      });

      for (const gives of ['all', 'members', 'nothing'] as const)
        it(`is asked for once and holds up no save when the team itself is not found (${gives})`, async () => {
          exec
            .withArgs(permissionsUrl(KB), HttpMethod.POST, sinon.match.object, sinon.match({ teamIds: ['t'] }))
            .resolves(respond(404, { detail: 'One or more of the selected teams no longer exists' }));
          await sync(gives);
          expect(sent()).to.have.length(1);
        });

      it('is not raised when a save makes it a viewer before the look', async () => {
        const seen = stored;
        stored = project(team('t', 'viewer'));
        await ProjectKnowledgeBaseService.syncMemberPermissions(appConfig, HEADERS, seen, 'nothing');
        expect(sent()).to.deep.equal([]);
        expect(grants.get('t')).to.equal('READER');
      });

      for (const [label, later, level] of [
        ['makes it a viewer', () => project(team('t', 'viewer')), 'READER'],
        ['takes it off', () => project(), undefined],
      ] as const)
        it(`ends as the save says that ${label} while it is raised`, async () => {
          after = { uri: permissionsUrl(KB), run: () => { after = { uri: permissionsUrl(KB), run: () => { stored = later(); } }; } };
          await sync('nothing');
          expect(sent()[0]!.args[3].role).to.equal('WRITER');
          expect(grants.get('t')).to.equal(level);
        });
    });

    it('a team that a save made an editor while an opening lowered it may edit once the owner opens the project', async () => {
      const seen = project(team('t', 'editor'));
      stored = seen;
      grants = new Map([['t', null]]);
      after = {
        uri: levelUrl,
        run: () => {
          stored = project(team('t', 'viewer'));
          // The save of "Can edit" finds the level still there; the opening's lowering arrives after it.
          after = { uri: levelUrl, run: () => { stored = seen; } };
        },
      };
      await ProjectKnowledgeBaseService.giveTeamsTheirLevel(appConfig, seen);
      expect(grants.get('t')).to.equal('READER');
      await sync('nothing');
      expect(grants.get('t')).to.equal('WRITER');
    });

    for (const gives of ['all', 'nothing'] as const) {
      it(`raises a team it lowered again when a save makes it an editor meanwhile (gives ${gives})`, async () => {
        stored = project(team('t', 'viewer'), team('other', 'editor'));
        grants = new Map([['t', 'WRITER'], ['other', null]]);
        after = { uri: levelUrl, run: () => { stored = project(team('t', 'editor'), team('other', 'editor')); } };
        await sync(gives);
        expect(Object.fromEntries(grants)).to.deep.equal({ t: 'WRITER', other: gives === 'all' ? 'WRITER' : null });
      });
    }

    it('waits as long to lower a team as for any other removal, and not longer than a page may to open one', async () => {
      stored = project(team('t', 'viewer'));
      grants = new Map([['t', 'WRITER']]);
      await sync('members');
      stored = project(team('t', 'editor'));
      grants = new Map([['t', null]]);
      await open();
      expect(exec.getCalls().filter((c) => c.args[0] === levelUrl).map((c) => [c.args[3].role, c.args[4].timeoutMs]))
        .to.deep.equal([['READER', ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS], ['WRITER', 3_000]]);
    });

    describe('when a sync that raised a team cannot finish', () => {
      /** `t` reads the files, a save makes it an editor; after the raise the project says `then` and the list can't be read. */
      const failing = async (then: any[], next?: () => void) => {
        stored = project(team('t', 'editor'));
        grants = new Map([['t', 'READER']]);
        const raised = () => {
          stored = project(...then);
          exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(respond(500));
          if (next) after = { uri: levelUrl, run: next };
        };
        after = { uri: permissionsUrl(KB), run: () => { after = { uri: permissionsUrl(KB), run: raised }; } };
        await expectRejection(sync('members'), ServiceUnavailableError);
        const [lowering] = exec.getCalls().filter((c) => c.args[0] === levelUrl);
        expect(lowering!.args[3]).to.deep.equal({ teamIds: ['t'], role: 'READER' });
        expect(lowering!.args[4].timeoutMs).to.equal(ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS);
        // In the organization of the project, with the service's own right.
        const claims = claimsOf(lowering!.args[2] as Record<string, string>);
        expect([claims['orgId'], claims['scopes']]).to.deep.equal([ORG_ID, ['project-files:level']]);
      };

      it('lowers it again in the project\'s own organization, and gives nothing it has', async () => {
        await failing([team('t', 'viewer')]);
        expect(grants.get('t')).to.equal('READER');
        expect(exec.lastCall.args[0]).to.equal(levelUrl);
      });

      it('raises it once more when a save made it an editor while it was lowered', async () => {
        await failing([team('t', 'viewer')], () => { stored = project(team('t', 'editor')); });
        expect(grants.get('t')).to.equal('WRITER');
      });

      it('leaves it reading when that is taken back too', async () => {
        await failing([team('t', 'viewer')], () => {
          stored = project(team('t', 'editor'));
          after = { uri: permissionsUrl(KB), run: () => { stored = project(team('t', 'viewer')); } };
        });
        expect(grants.get('t')).to.equal('READER');
      });
    });

    it('lowers also when nothing is to be given, and raises no grant without a level then', async () => {
      stored = { ...project(team('views', 'viewer'), team('old-view', 'viewer'), team('old-edit', 'editor')), visibility: 'org' };
      grants = new Map([['views', 'WRITER'], ['old-view', null], ['old-edit', null], [ALL, null]]);
      await sync('nothing');
      expect(Object.fromEntries(grants)).to.deep.equal({
        views: 'READER', 'old-view': 'READER', 'old-edit': null, [ALL]: 'READER',
      });
    });

    it('lowers every team before it raises one', async () => {
      stored = project(team('up', 'editor'), team('down', 'viewer'));
      grants = new Map([['up', 'READER'], ['down', 'WRITER']]);
      await sync('all');
      expect(sent().map((c) => [c.args[3].teamIds[0], c.args[3].role])).to.deep.equal([['down', 'READER'], ['up', 'WRITER']]);
    });

    it('writes nothing for a level that a connector service from before levels does not list', async () => {
      knowsLevels = false;
      stored = project(team('a', 'editor'), team('b', 'viewer'));
      grants = new Map([['a', null], ['b', null]]);
      await sync('all');
      await open();
      expect(sent().filter((c) => c.args[0] !== levelUrl)).to.deep.equal([]);
      expect(Object.fromEntries(grants)).to.deep.equal({ a: null, b: null });
      expect(sent()).to.have.length(1);
      // It is asked again once that service was updated.
      knowsLevels = true;
      await open();
      expect(sent()).to.have.length(2);
      expect(Object.fromEntries(grants)).to.deep.equal({ a: 'WRITER', b: null });
    });

    it('takes a raised level back when the sync cannot finish and the project no longer gives it', async () => {
      stored = project(team('t', 'editor'));
      grants = new Map([['t', 'READER']]);
      after = {
        uri: permissionsUrl(KB),
        run: () => {
          after = {
            uri: permissionsUrl(KB),
            run: () => {
              stored = project(team('t', 'viewer'));
              exec.withArgs(permissionsUrl(KB), HttpMethod.GET).resolves(respond(500));
            },
          };
        },
      };
      await expectRejection(sync('members'), ServiceUnavailableError);
      expect(grants.get('t')).to.equal('READER');
    });

    describe('when the project is opened', () => {
      it('raises only a team that may edit and whose grant names no level, whoever the owner is', async () => {
        // The owner has left: nobody of that id has a grant, and nothing is asked in their name.
        stored = {
          ...project(team('edits', 'editor'), team('views', 'viewer'), team('lowered', 'editor'), team('no-grant', 'editor')),
          visibility: 'org',
          userId: 'gone',
        };
        grants = new Map([['edits', null], ['views', null], ['lowered', 'READER'], ['removed', null], [ALL, null]]);

        await open();

        expect(Object.fromEntries(grants)).to.deep.equal({
          edits: 'WRITER', views: null, lowered: 'READER', removed: null, [ALL]: null,
        });
        const [call] = sent();
        expect(call!.args[3]).to.deep.equal({ teamIds: ['edits', 'lowered', 'no-grant'], role: 'WRITER' });
        // The service's own right for this organization, not the caller's sign-in.
        const token = (call!.args[2] as Record<string, string>)['authorization']!.replace('Bearer ', '');
        const claims = await new AuthTokenService(appConfig.jwtSecret, appConfig.scopedJwtSecret)
          .verifyScopedToken(token, 'project-files:level');
        expect([claims['orgId'], claims['scopes'], claims['userId']]).to.deep.equal([ORG_ID, ['project-files:level'], undefined]);
      });

      it('notes the raise before it is sent, and raises nothing when the note cannot be stored', async () => {
        stored = project(team('t', 'editor'));
        grants = new Map([['t', null]]);
        (getProjectRepository().moveAccessMark as sinon.SinonStub).onFirstCall().rejects(new Error('store down'));
        await open();
        expect(sent()).to.have.length(0);
        after = { uri: levelUrl, run: () => { expect(mark).to.match(/^\d+:/); } };
        await open();
        expect(after).to.equal(undefined);
        expect(grants.get('t')).to.equal('WRITER');
      });

      it('asks once, and again when another team may edit', async () => {
        stored = project(team('a', 'editor'));
        await open();
        await open();
        expect(sent()).to.have.length(1);
        stored = project(team('a', 'editor'), team('b', 'editor'));
        await open();
        expect(sent()).to.have.length(2);
      });

      it('asks nothing without files or without a team that may edit', async () => {
        stored = { ...project(team('a', 'editor')), linkedKnowledgeBaseId: null };
        await open();
        stored = { ...project(team('a', 'viewer')), visibility: 'org' };
        await open();
        expect(exec.called).to.equal(false);
      });

      for (const [what, left] of [['lowered', [team('t', 'viewer')]], ['taken off', []]] as const) {
        it(`does not leave "Can edit" to a team ${what} at the same moment`, async () => {
          const seen = project(team('t', 'editor'));
          stored = seen;
          grants = new Map([['t', null]]);
          // The change is stored while the raise is under way, and its own sync never gets to the files.
          after = { uri: levelUrl, run: () => { stored = project(...left); } };
          await ProjectKnowledgeBaseService.giveTeamsTheirLevel(appConfig, seen);
          expect(grants.get('t')).to.equal('READER');
        });
      }

      it('goes by the project as stored now, not as the page read it', async () => {
        const seen = project(team('t', 'editor'));
        stored = project(team('t', 'viewer'));
        grants = new Map([['t', null]]);
        await ProjectKnowledgeBaseService.giveTeamsTheirLevel(appConfig, seen);
        expect(sent()).to.have.length(0);
      });

      it('never raises what the owner\'s sync has set in between', async () => {
        const seen = project(team('t', 'editor'));
        stored = project(team('t', 'viewer'));
        grants = new Map([['t', null]]);
        await sync('members');
        stored = seen;
        await ProjectKnowledgeBaseService.giveTeamsTheirLevel(appConfig, seen);
        expect(grants.get('t')).to.equal('READER');
      });

      it('does not fail when the connector service does, and tries again at the next opening', async () => {
        stored = project(team('t', 'editor'));
        grants = new Map([['t', null]]);
        exec.withArgs(levelUrl).onFirstCall().rejects(new Error('socket hang up'));
        const warn = sinon.stub(Logger.prototype, 'warn');
        await open();
        expect(grants.get('t')).to.equal(null);
        expect(warn.calledOnce).to.equal(true);
        await open();
        expect(grants.get('t')).to.equal('WRITER');
      });
    });
  });

  describe('revokePrincipalPermission', () => {
    const principalId = new mongoose.Types.ObjectId().toString();

    it('is a no-op when the project has no linked KB', async () => {
      await ProjectKnowledgeBaseService.revokePrincipalPermission(
        appConfig,
        HEADERS,
        makeProject(),
        principalId,
        'user',
      );

      expect(exec.called).to.equal(false);
    });

    it('revokes a user by userIds', async () => {
      exec.resolves(respond(200));

      await ProjectKnowledgeBaseService.revokePrincipalPermission(
        appConfig,
        HEADERS,
        makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
        principalId,
        'user',
      );

      expect(exec.calledOnce).to.equal(true);
      // As the project's own, for the signed-in user.
      expect(claimsOf(exec.firstCall.args[2])).to.deep.include({ orgId: ORG_ID, userId: OWNER_ID, scopes: ['project-files:grant'] });
      expect(exec.firstCall.args).to.deep.equal([
        permissionsUrl('kb-1'),
        HttpMethod.DELETE,
        exec.firstCall.args[2],
        { userIds: [principalId], teamIds: [], byProject: true },
        { timeoutMs: ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS },
      ]);
    });

    it('revokes a team by teamIds', async () => {
      exec.resolves(respond(200));

      await ProjectKnowledgeBaseService.revokePrincipalPermission(
        appConfig,
        HEADERS,
        makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
        principalId,
        'team',
      );

      expect(exec.firstCall.args[3]).to.deep.equal({ userIds: [], teamIds: [principalId], byProject: true });
    });

    it('treats 404 (the principal never held a KB permission) as success', async () => {
      exec.resolves(respond(404));

      await ProjectKnowledgeBaseService.revokePrincipalPermission(
        appConfig,
        HEADERS,
        makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
        principalId,
        'user',
      );
    });

    it('surfaces any other failure so a stale permission edge is never left silently', async () => {
      exec.resolves(respond(500));

      await expectRejection(
        ProjectKnowledgeBaseService.revokePrincipalPermission(
          appConfig,
          HEADERS,
          makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
          principalId,
          'user',
        ),
        BadGatewayError,
      );
    });
  });

  describe('revokeOrgVisibility', () => {
    it('is a no-op when the project has no linked KB', async () => {
      await ProjectKnowledgeBaseService.revokeOrgVisibility(appConfig, HEADERS, makeProject());

      expect(exec.called).to.equal(false);
    });

    it('revokes the synthetic all-org team for the project\'s own org', async () => {
      exec.resolves(respond(200));

      await ProjectKnowledgeBaseService.revokeOrgVisibility(
        appConfig,
        HEADERS,
        makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
      );

      expect(exec.calledOnce).to.equal(true);
      // As the project's own, for the signed-in user.
      expect(claimsOf(exec.firstCall.args[2])).to.deep.include({ orgId: ORG_ID, userId: OWNER_ID, scopes: ['project-files:grant'] });
      expect(exec.firstCall.args).to.deep.equal([
        permissionsUrl('kb-1'),
        HttpMethod.DELETE,
        exec.firstCall.args[2],
        { userIds: [], teamIds: [`all_${ORG_ID}`], byProject: true },
        { timeoutMs: ProjectKnowledgeBaseService.REVOKE_TIMEOUT_MS },
      ]);
    });

    it('treats 404 (the edge was never granted) as success', async () => {
      exec.resolves(respond(404));

      await ProjectKnowledgeBaseService.revokeOrgVisibility(
        appConfig,
        HEADERS,
        makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
      );
    });

    it('surfaces any other failure', async () => {
      exec.resolves(respond(403, { detail: 'Not a KB owner' }));

      await expectRejection(
        ProjectKnowledgeBaseService.revokeOrgVisibility(
          appConfig,
          HEADERS,
          makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
        ),
        ForbiddenError,
      );
    });
  });

  describe('deleteLinkedKb', () => {
    it('is a no-op when the project has no linked KB', async () => {
      await ProjectKnowledgeBaseService.deleteLinkedKb(appConfig, HEADERS, makeProject());

      expect(exec.called).to.equal(false);
    });

    it('deletes the linked KB with no request body', async () => {
      exec.resolves(respond(200));

      await ProjectKnowledgeBaseService.deleteLinkedKb(
        appConfig,
        HEADERS,
        makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
      );

      expect(exec.calledOnce).to.equal(true);
      expect(exec.firstCall.args).to.deep.equal([`${KB_URL}/kb-1`, HttpMethod.DELETE, HEADERS]);
    });

    it('treats 404 (already deleted) as success so a retried delete never fails here', async () => {
      exec.resolves(respond(404));

      await ProjectKnowledgeBaseService.deleteLinkedKb(
        appConfig,
        HEADERS,
        makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
      );
    });

    it('surfaces any other failure', async () => {
      exec.resolves(respond(500));

      await expectRejection(
        ProjectKnowledgeBaseService.deleteLinkedKb(
          appConfig,
          HEADERS,
          makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
        ),
        BadGatewayError,
      );
    });

    it('propagates a transport error unchanged', async () => {
      const transportError = new Error('socket hang up');
      exec.rejects(transportError);

      const caught = await expectRejection(
        ProjectKnowledgeBaseService.deleteLinkedKb(
          appConfig,
          HEADERS,
          makeProject({ linkedKnowledgeBaseId: 'kb-1' }),
        ),
        Error,
      );

      expect(caught).to.equal(transportError);
    });
  });
});
