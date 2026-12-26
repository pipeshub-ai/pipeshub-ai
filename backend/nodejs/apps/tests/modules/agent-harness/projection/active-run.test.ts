import 'reflect-metadata';
import express from 'express';
import { AddressInfo } from 'node:net';
import { Server } from 'node:http';
import { expect } from 'chai';
import { SessionRunService } from '../../../../src/modules/agent-harness/application/session-run-service';
import { ExecutionService } from '../../../../src/modules/agent-harness/application/execution-service';
import { ChatSessionRepository } from '../../../../src/modules/agent-harness/ports/chat-session-repository';
import { activeRunIdMiddleware, setAsideWaitingRun } from '../../../../src/modules/agent-harness/transport/active-run';
import {
  setSharedRunWatch,
  SharedRunWatch,
  SharedRunWatchPolicy,
} from '../../../../src/modules/agent-harness/transport/shared-run-watch';

/** L-21: `conversation.activeRunId` on the conversation GET of a durable session only. */
describe('agent-harness: activeRunId on the conversation GET (L-21)', () => {
  let server: Server;
  let base: string;
  let lookups = 0;
  let enabled = true;
  let turnedOff = false;
  let stored: Record<string, unknown> = {};
  const durable = new Set(['ses-durable', 'ses-idle', 'ses-others', 'ses-waiting']);
  // A build may have set its rule for watching another person's run at startup; each case starts from none.
  let built: SharedRunWatchPolicy | undefined;
  beforeEach(() => {
    built = setSharedRunWatch(undefined);
  });
  afterEach(() => setSharedRunWatch(built));

  before(async () => {
    const sessions = {
      findStreamAccess: (scope: { sessionId: string }) => {
        lookups += 1;
        return Promise.resolve(durable.has(scope.sessionId) ? { audience: 'owner' } : null);
      },
    } as unknown as ChatSessionRepository;
    const executions = {
      getActive: (_org: string, sessionId: string) =>
        Promise.resolve(
          sessionId === 'ses-durable'
            ? { runId: 'run-active', orgId: 'org-1', sessionId, actorId: 'user-1' }
            : sessionId === 'ses-others'
              ? { runId: 'run-theirs', orgId: 'org-1', sessionId, actorId: 'user-2' }
              : sessionId === 'ses-waiting'
                ? { runId: 'run-waiting', orgId: 'org-1', sessionId, actorId: 'user-1', status: 'waiting_approval' }
                : null,
        ),
    } as unknown as ExecutionService;
    const app = express();
    app.use((req, _res, next) => {
      (req as unknown as { user: unknown }).user = { orgId: 'org-1', userId: 'user-1' };
      next();
    });
    app.get(
      '/conversations/:conversationId',
      activeRunIdMiddleware(new SessionRunService(executions, sessions), 'chat', () => enabled, undefined, () => Promise.resolve(turnedOff)),
      (req, res) => {
        res.status(200).json({ conversation: { _id: req.params['conversationId'], messages: [], ...stored }, meta: {} });
      },
    );
    server = await new Promise<Server>((resolve) => {
      const listening = app.listen(0, () => resolve(listening));
    });
    base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
  });

  after(() => new Promise<void>((resolve) => server.close(() => resolve())));

  const conversation = async (id: string): Promise<Record<string, unknown>> =>
    ((await (await fetch(`${base}/conversations/${id}`)).json()) as { conversation: Record<string, unknown> }).conversation;

  it('a durable session with a run in progress names it', async () => {
    expect((await conversation('ses-durable'))['activeRunId']).to.equal('run-active');
  });

  it('a durable session with nothing running says null', async () => {
    const body = await conversation('ses-idle');
    expect(body).to.have.property('activeRunId', null);
  });

  it('a legacy session keeps its response exactly as it was', async () => {
    expect(await conversation('ses-legacy')).to.deep.equal({ _id: 'ses-legacy', messages: [] });
  });

  it('with the harness off nothing is looked up or added', async () => {
    enabled = false;
    lookups = 0;
    try {
      expect(await conversation('ses-durable')).to.deep.equal({ _id: 'ses-durable', messages: [] });
      expect(lookups).to.equal(0);
    } finally {
      enabled = true;
    }
  });

  it('with the harness turned off for the org a run that waits on a person reads as stopped; one that works does not', async () => {
    stored = { status: 'Inprogress', messages: [{ runId: 'run-waiting' }] };
    expect(await conversation('ses-waiting')).to.include({ activeRunId: 'run-waiting', status: 'Inprogress' });
    turnedOff = true;
    try {
      expect(await conversation('ses-waiting')).to.include({ activeRunId: null, status: 'Stopped' });
      expect(await conversation('ses-durable')).to.include({ activeRunId: 'run-active', status: 'Inprogress' });
      // A later message is being answered now, or was: the conversation says so.
      stored = { status: 'Inprogress', messages: [{ runId: 'run-waiting' }, {}] };
      expect(await conversation('ses-waiting')).to.include({ activeRunId: null, status: 'Inprogress' });
      stored = { status: 'Complete' };
      expect(await conversation('ses-waiting')).to.include({ activeRunId: null, status: 'Complete' });
    } finally {
      turnedOff = false;
      stored = {};
    }
  });

  it("another person's run is named to a viewer the build lets watch it, and to anyone without a rule", async () => {
    expect((await conversation('ses-others'))['activeRunId']).to.equal('run-theirs');
    const asked: SharedRunWatch[] = [];
    setSharedRunWatch((watch) => {
      asked.push(watch);
      return Promise.resolve(true);
    });
    expect((await conversation('ses-others'))['activeRunId']).to.equal('run-theirs');
    expect(asked).to.deep.equal([
      { orgId: 'org-1', sessionId: 'ses-others', runId: 'run-theirs', viewerId: 'user-1', actorId: 'user-2' },
    ]);
  });

  it("another person's run the build keeps from the viewer is no run to them: their page follows no stream it can't open", async () => {
    setSharedRunWatch(() => Promise.resolve(false));
    expect(await conversation('ses-others')).to.have.property('activeRunId', null);
  });

  it("a rule that fails names no run", async () => {
    setSharedRunWatch(() => Promise.reject(new Error('rule down')));
    expect(await conversation('ses-others')).to.have.property('activeRunId', null);
  });

  it("the viewer's own run is named whatever the rule says", async () => {
    setSharedRunWatch(() => Promise.resolve(false));
    expect((await conversation('ses-durable'))['activeRunId']).to.equal('run-active');
  });
});

describe('agent-harness: a turn after the harness was turned off with a card open', () => {
  const scope = { orgId: 'org-1', actorId: 'user-1', sessionId: 'ses-1' };
  const setAside = async (over: {
    off?: boolean;
    runStatus?: string;
    status?: string;
    lastActivityAt?: number;
  }): Promise<unknown[]> => {
    const written: unknown[] = [];
    await setAsideWaitingRun(
      {
        activeRun: () =>
          Promise.resolve({ runId: 'run-1', status: over.runStatus ?? 'waiting_approval', updatedAt: 1_000 }),
      } as never,
      () =>
        ({
          findById: () =>
            Promise.resolve({ status: over.status ?? 'Inprogress', lastActivityAt: over.lastActivityAt ?? 500 }),
          recordRunState: (...args: unknown[]) => {
            written.push(args);
            return Promise.resolve(null);
          },
        }) as never,
      () => Promise.resolve(over.off ?? true),
    )(scope);
    return written;
  };

  it('stops the conversation the waiting run holds, so the turn is taken', async () => {
    expect(await setAside({})).to.deep.equal([['ses-1', { status: 'Stopped' }]]);
  });

  it('leaves it with the harness on, while the run works, and while a later turn is answered', async () => {
    expect(await setAside({ off: false })).to.deep.equal([]);
    expect(await setAside({ runStatus: 'running' })).to.deep.equal([]);
    expect(await setAside({ status: 'Complete' })).to.deep.equal([]);
    expect(await setAside({ lastActivityAt: 2_000 })).to.deep.equal([]);
  });
});
