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
import { InMemoryJournalTail } from '../../../src/modules/agent-harness/adapters/in-memory-journal-tail';
import { InMemoryPayloadStore } from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import { JournalService } from '../../../src/modules/agent-harness/application/journal-service';
import { RunJournalReader } from '../../../src/modules/agent-harness/application/run-journal-reader';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { Audience } from '../../../src/modules/agent-harness/projection/frames';
import { FrameSink, RunStreamService } from '../../../src/modules/agent-harness/projection/stream-service';
import { parseSse } from '../../contracts/support/durable';
import { testCipher } from './support/data-protection';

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

    it('decides nothing from a service-account claim on the token: the stored record does', async () => {
      const claims = { orgId: ORG, userId: USER, isServiceAccount: true };
      const lookup = storedRole('member');
      expect(await mayReceiveMeasurementFrames(claims)).to.equal(false);
      expect(lookup.called).to.equal(true);
      sinon.restore();
      storedRole('member', 'service');
      expect(await mayReceiveMeasurementFrames(claims)).to.equal(true);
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

  describe("reading a run's stream", () => {
    // The frames were journaled when an admin's run was admitted; each reader is checked when the stream is read.
    const RUN = 'run-measured';
    const CHILD = 'run-measured-child';
    const event = (seq: number, type: string, data: Record<string, unknown>, writer = 'node', runId = RUN): JournalEvent =>
      ({
        orgId: ORG, sessionId: 'ses-1', streamId: 'ses-1', seq, runId, type, schemaVersion: 1,
        critical: writer === 'node', ts: '2026-12-18T09:00:00.000Z', writer, visibility: 'owner', data,
      }) as JournalEvent;
    const usage = { schemaVersion: 1, llmCalls: 1, inputTokens: 10, outputTokens: 2, calls: [[10, 2, 0]], turns: 0, completionGateNudges: 0 };

    const measured = async (
      audience: Audience,
      viewerId: string,
      telemetryOf: string = RUN,
    ): Promise<unknown[]> => {
      const visible = [
        event(1, 'run.admitted', { runKind: 'interactive', principalRef: 'p_user' }),
        event(2, 'run.claimed', { attempt: 1, fence: 1, leaseMs: 60000 }),
        event(3, 'x.pipeshub.telemetry.recorded', { name: 'run_usage', value: usage }, 'worker', telemetryOf),
        event(4, 'run.failed', { errorType: 'engine_tools_unreachable' }),
      ];
      const journal = {
        readRun: (_org: string, runId: string, after: number, limit: number) =>
          Promise.resolve(visible.filter((e) => e.runId === runId && e.seq > after).slice(0, limit)),
      };
      const journals = new JournalService(new InMemoryPayloadStore(), testCipher());
      const service = new RunStreamService({
        journal,
        journals,
        runJournal: new RunJournalReader({ journal, journals }),
        tail: new InMemoryJournalTail(),
        conversations: { finishedConversation: () => Promise.resolve({ _id: 'ses-1', messages: [] }) },
        liveBus: null,
      });
      const run = {
        runId: RUN, orgId: ORG, sessionId: 'ses-1', actorId: USER, input: { query: 'q' },
        createdAt: 1_000, updatedAt: 2_000,
      } as unknown as HarnessRun;
      let body = '';
      const sink: FrameSink = {
        write: (chunk: string) => {
          body += chunk;
          return true;
        },
        end: () => undefined,
        onDrain: () => undefined,
        pending: 0,
      };
      await service.open({ run, audience, viewerId }, sink).done;
      return parseSse(body)
        .map((f) => f.frame)
        .filter((f) => f.type === 'CUSTOM' && f['name'] === 'run_usage');
    };

    it("the admin who admitted the run, still an admin, reads them", async () => {
      storedRole('admin');
      expect(await measured('owner', USER)).to.have.length(1);
    });

    it('a reader who is no longer an admin does not, though the run was admitted with them', async () => {
      storedRole('member');
      expect(await measured('owner', USER)).to.deep.equal([]);
    });

    it("a member reading an admin's run in a shared conversation does not", async () => {
      storedRole('member');
      expect(await measured('shared', new Types.ObjectId().toString())).to.deep.equal([]);
    });

    it("sends none before the reader is decided: a child run's frames in the read decide nothing and show nothing", async () => {
      const lookup = storedRole('admin');
      expect(await measured('owner', USER, CHILD)).to.deep.equal([]);
      expect(lookup.called, 'no frame of this run, so no question asked').to.equal(false);
    });

    it('a reader whose record cannot be read does not, and the stream still ends', async () => {
      sinon.stub(getUserRepository(), 'getRoleSnapshot').rejects(new Error('store down'));
      expect(await measured('owner', USER)).to.deep.equal([]);
    });
  });

  it('the stub stands for the real lookup (ids are valid object ids)', () => {
    expect(Types.ObjectId.isValid(USER) && Types.ObjectId.isValid(ORG)).to.equal(true);
  });
});
