import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import { getUserRepository } from '../../../src/libs/repositories/user';
import {
  MEASUREMENT_ROLE_TIMEOUT_MS,
  mayReceiveMeasurementFrames,
} from '../../../src/modules/user_management/services/user-admin.service';
import { ChatTurnHarness, ORG, USER, startChatTurnHarness } from './support/chat-turn-harness';

// `includeRetrievalContext` turns on a run's measurement frames, which carry per-call cache reads and writes: they
// tell when the same prompt was sent before. Only an org admin (the stored role) or a service account (evaluation
// clients run as one) gets them; a member's flag is dropped on the way into the run.

const storedRole = (
  role: 'admin' | 'member' | null,
  kind: 'person' | 'service' = 'person',
): sinon.SinonStub =>
  sinon
    .stub(getUserRepository(), 'getRoleSnapshot')
    .resolves(role === null ? null : ({ role, kind } as never));

describe('measurement frames: admins and service accounts only', () => {
  afterEach(() => sinon.restore());

  describe('mayReceiveMeasurementFrames', () => {
    it('refuses a member and anyone whose record cannot be found', async () => {
      storedRole('member');
      expect(await mayReceiveMeasurementFrames({ orgId: ORG, userId: USER })).to.equal(false);
      sinon.restore();
      storedRole(null);
      expect(await mayReceiveMeasurementFrames({ orgId: ORG, userId: USER })).to.equal(false);
      expect(await mayReceiveMeasurementFrames(undefined)).to.equal(false);
      expect(await mayReceiveMeasurementFrames({ orgId: ORG })).to.equal(false);
    });

    it("takes an admin's stored role, never a claim on the token", async () => {
      storedRole('admin');
      expect(await mayReceiveMeasurementFrames({ orgId: ORG, userId: USER })).to.equal(true);
      sinon.restore();
      storedRole('member');
      const claimsAdmin = { orgId: ORG, userId: USER, role: 'admin' };
      expect(await mayReceiveMeasurementFrames(claimsAdmin)).to.equal(false);
    });

    it('takes a service account behind an OAuth client-credentials token from its stored record', async () => {
      // Such a token names the account as the user (principalKind app) and carries no isServiceAccount claim.
      storedRole('member', 'service');
      const app = { orgId: ORG, userId: USER, principalKind: 'app', isOAuth: true };
      expect(await mayReceiveMeasurementFrames(app)).to.equal(true);
    });

    it('reads ids given as ObjectIds, as some request paths carry them', async () => {
      storedRole('admin');
      const user = { orgId: new Types.ObjectId(ORG), userId: new Types.ObjectId(USER) };
      expect(await mayReceiveMeasurementFrames(user)).to.equal(true);
    });

    it('drops the frames when the record cannot be read, without failing', async () => {
      sinon.stub(getUserRepository(), 'getRoleSnapshot').rejects(new Error('store down'));
      expect(await mayReceiveMeasurementFrames({ orgId: ORG, userId: USER })).to.equal(false);
    });

    it(`waits at most ${MEASUREMENT_ROLE_TIMEOUT_MS} ms for the record, then drops the frames`, async () => {
      expect(MEASUREMENT_ROLE_TIMEOUT_MS).to.be.at.most(300);
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      sinon.stub(getUserRepository(), 'getRoleSnapshot').returns(new Promise(() => undefined) as never);
      const answer = mayReceiveMeasurementFrames({ orgId: ORG, userId: USER });
      await clock.tickAsync(MEASUREMENT_ROLE_TIMEOUT_MS);
      expect(await answer).to.equal(false);
    });

    it("takes a service account's verified claim", async () => {
      const lookup = storedRole('member');
      expect(await mayReceiveMeasurementFrames({ orgId: ORG, userId: USER, isServiceAccount: true })).to.equal(true);
      expect(lookup.called).to.equal(false);
      expect(await mayReceiveMeasurementFrames({ orgId: ORG, userId: USER, isServiceAccount: 'true' })).to.equal(false);
    });
  });

  describe('the harness chat turn', () => {
    let http: ChatTurnHarness | undefined;
    afterEach(async () => {
      await http?.close();
      http = undefined;
    });

    const admittedFlag = async (identity: string): Promise<unknown> => {
      http = await startChatTurnHarness({ publicSurface: 'web' });
      const reply = await http.post('/conversations/stream', identity, {
        query: 'q',
        chatMode: 'internal_search',
        includeRetrievalContext: true,
      });
      await reply.text();
      expect(http.submit.calledOnce, 'the turn is admitted').to.equal(true);
      const request = http.submit.firstCall.args[0] as { input: { includeRetrievalContext?: boolean } };
      const flag = request.input.includeRetrievalContext;
      await http.close();
      http = undefined;
      return flag;
    };

    it("drops a member's flag", async () => {
      storedRole('member');
      expect(await admittedFlag('session')).to.equal(undefined);
    });

    it("keeps an admin's flag", async () => {
      storedRole('admin');
      expect(await admittedFlag('session')).to.equal(true);
    });

    it('a role that cannot be read admits the turn without the flag (the frames are extra)', async () => {
      sinon.stub(getUserRepository(), 'getRoleSnapshot').rejects(new Error('store down'));
      expect(await admittedFlag('session')).to.equal(undefined);
    });
  });

  it('the stub stands for the real lookup (ids are valid object ids)', () => {
    expect(Types.ObjectId.isValid(USER) && Types.ObjectId.isValid(ORG)).to.equal(true);
  });
});
