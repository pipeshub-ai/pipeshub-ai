/**
 * A turn a guard in front of the harness kept on today's loop, or whose earlier turns it pinned, is served only by its
 * chat route, which carries both. The session routes (a new conversation's first run, a run on an existing one) refuse
 * such a turn with a conflict before anything is admitted; a turn no guard marked is admitted as before.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { AgentHarnessSessionController } from '../../../src/modules/agent-harness/transport/session-controller';
import { keepTurnOnClassicLoop } from '../../../src/modules/agent-harness/transport/classic-turn-mark';
import { pinTurnHistory } from '../../../src/modules/agent-harness/transport/pinned-history';
import { ConflictError, HttpError } from '../../../src/libs/errors/http.errors';

const response = () => {
  const res = { status: sinon.stub(), json: sinon.stub() };
  res.status.returns(res);
  return res;
};

const RUN = {
  runId: 'run-1',
  sessionId: 'session-1',
  profile: 'dispatched',
  status: 'queued',
  outcome: null,
  revision: 0,
  absoluteDeadlineAt: 100,
  createdAt: 1,
  updatedAt: 1,
  harnessMajor: 2,
};

const request = () => ({
  user: { orgId: 'org-1', userId: 'user-1' },
  params: { sessionId: 'session-1' },
  headers: {},
  body: {
    idempotencyKey: 'submit-1',
    deadlineMs: 60_000,
    query: 'hello',
    recordIds: [],
    filters: {},
    attachments: [],
    chatMode: 'auto',
  },
});

const marks: Record<string, (req: never) => void> = {
  "kept on today's loop": (req) => keepTurnOnClassicLoop(req),
  'with its earlier turns pinned': (req) => pinTurnHistory(req, async () => ({ previousConversations: [] })),
};

describe('the session routes, for a turn only its chat route serves', () => {
  const rig = () => {
    const admissions = {
      submit: sinon.stub().resolves({ route: 'durable', admission: { run: RUN, created: true } }),
    };
    const controller = new AgentHarnessSessionController({} as never, admissions as never, 'chat');
    return { admissions, controller };
  };

  for (const route of ['createSessionRun', 'submitSessionRun'] as const) {
    for (const [why, mark] of Object.entries(marks)) {
      it(`${route}: a turn ${why} is refused with a conflict, before admission`, async () => {
        const { admissions, controller } = rig();
        const req = request();
        mark(req as never);
        const res = response();
        const next = sinon.stub();
        await controller[route](req as never, res as never, next);
        expect(admissions.submit.called, 'nothing is admitted').to.equal(false);
        expect(res.status.called).to.equal(false);
        const error = next.firstCall.args[0] as HttpError;
        expect(error).to.be.instanceOf(ConflictError);
        expect(error.statusCode).to.equal(409);
      });
    }

    it(`${route}: a turn no guard marked is admitted as before`, async () => {
      const { admissions, controller } = rig();
      const res = response();
      const next = sinon.stub();
      await controller[route](request() as never, res as never, next);
      expect(next.called).to.equal(false);
      expect(admissions.submit.calledOnce).to.equal(true);
      expect(admissions.submit.firstCall.args[0]).to.deep.include({ orgId: 'org-1', actorId: 'user-1' });
      expect(admissions.submit.firstCall.args[0]).to.not.have.any.keys('pinnedHistory', 'turnRows');
      expect(res.status.calledWith(202)).to.equal(true);
    });
  }

  it('a mark on one request is never read off another', async () => {
    const { admissions, controller } = rig();
    const marked = request();
    keepTurnOnClassicLoop(marked as never);
    const next = sinon.stub();
    await controller.submitSessionRun({ ...marked } as never, response() as never, next);
    expect(next.called).to.equal(false);
    expect(admissions.submit.calledOnce).to.equal(true);
  });
});
