/**
 * Watching another person's run live: a build may say who other than the run's actor is told a run as it goes
 * (`setSharedRunWatch`). Without a rule every participant the session shows the run to may watch it, as before; a rule
 * that fails says no, and the run then reads to that viewer as one that does not exist. The run's owner is never
 * asked about.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  maySharedWatch,
  setSharedRunWatch,
  SharedRunWatch,
  SharedRunWatchPolicy,
} from '../../../src/modules/agent-harness/transport/shared-run-watch';
import { RunStreamController } from '../../../src/modules/agent-harness/transport/stream-controller';
import { NotFoundError } from '../../../src/libs/errors/http.errors';

const WATCH: SharedRunWatch = { orgId: 'org-1', sessionId: 'ses-1', runId: 'run-1', viewerId: 'user-2', actorId: 'user-1' };

describe('the rule for watching another person\'s run live (maySharedWatch)', () => {
  // A build may have set its rule at startup, as some test setups do; each case starts from none and gives it back.
  let built: SharedRunWatchPolicy | undefined;
  beforeEach(() => {
    built = setSharedRunWatch(undefined);
  });
  afterEach(() => setSharedRunWatch(built));

  it('without a rule, anyone the session shows the run to may watch it', async () => {
    expect(await maySharedWatch(WATCH)).to.equal(true);
  });

  it('a rule\'s answer is the answer, asked with who watches whose run', async () => {
    const policy = sinon.stub<Parameters<SharedRunWatchPolicy>, ReturnType<SharedRunWatchPolicy>>();
    policy.resolves(false);
    setSharedRunWatch(policy);
    expect(await maySharedWatch(WATCH)).to.equal(false);
    expect(policy.calledOnceWithExactly(WATCH)).to.equal(true);
    policy.resolves(true);
    expect(await maySharedWatch(WATCH)).to.equal(true);
  });

  it('a rule that throws or rejects says no', async () => {
    setSharedRunWatch(() => {
      throw new Error('the rule failed');
    });
    expect(await maySharedWatch(WATCH)).to.equal(false);
    setSharedRunWatch(() => Promise.reject(new Error('the rule timed out')));
    expect(await maySharedWatch(WATCH)).to.equal(false);
  });

  it('setSharedRunWatch(undefined) clears the rule', async () => {
    setSharedRunWatch(async () => false);
    setSharedRunWatch(undefined);
    expect(await maySharedWatch(WATCH)).to.equal(true);
  });
});

describe('the run stream, for a viewer who is not the run\'s owner', () => {
  let built: SharedRunWatchPolicy | undefined;
  beforeEach(() => {
    built = setSharedRunWatch(undefined);
  });
  afterEach(() => {
    setSharedRunWatch(built);
    sinon.restore();
  });

  const run = { runId: 'run-1', orgId: 'org-1', sessionId: 'ses-1', actorId: 'user-1', harnessMajor: 2 };

  const rig = (audience: 'owner' | 'shared', viewer: string) => {
    const runs = { streamAccess: sinon.stub().resolves({ run, access: { audience, title: 'A chat' } }) };
    const handle = { done: Promise.resolve(), close: sinon.stub() };
    const streams = { open: sinon.stub().returns(handle) };
    const controller = new RunStreamController(runs as never, streams as never, 'chat');
    const req = {
      user: { orgId: 'org-1', userId: viewer },
      params: { sessionId: 'ses-1', runId: 'run-1' },
      query: {},
      headers: {},
      header: () => undefined,
    };
    const res = {
      writeHead: sinon.stub(),
      write: sinon.stub().returns(true),
      end: sinon.stub(),
      on: sinon.stub(),
      writableEnded: false,
      writableLength: 0,
    };
    const next = sinon.stub();
    const stream = () => controller.stream(req as never, res as never, next);
    return { stream, streams, res, next };
  };

  it('a rule that says no: the run is not found, and nothing is streamed', async () => {
    const policy = sinon.stub().resolves(false);
    setSharedRunWatch(policy);
    const { stream, streams, res, next } = rig('shared', 'user-2');
    await stream();
    expect(next.calledOnce).to.equal(true);
    const error = next.firstCall.args[0] as NotFoundError;
    expect(error).to.be.instanceOf(NotFoundError);
    expect(error.message).to.equal('Agent run not found');
    expect(streams.open.called).to.equal(false);
    expect(res.writeHead.called).to.equal(false);
    expect(policy.calledOnceWithExactly(WATCH)).to.equal(true);
  });

  it('a rule that fails: the run is not found', async () => {
    setSharedRunWatch(() => Promise.reject(new Error('the rule timed out')));
    const { stream, streams, next } = rig('shared', 'user-2');
    await stream();
    expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
    expect(streams.open.called).to.equal(false);
  });

  it('a rule that says yes, or no rule: the run streams as before, to the shared audience', async () => {
    for (const policy of [async () => true, undefined]) {
      setSharedRunWatch(policy);
      const { stream, streams, res, next } = rig('shared', 'user-2');
      await stream();
      expect(next.called).to.equal(false);
      expect(res.writeHead.calledOnce).to.equal(true);
      expect(streams.open.calledOnce).to.equal(true);
      expect(streams.open.firstCall.args[0]).to.include({ run, audience: 'shared', viewerId: 'user-2', title: 'A chat' });
    }
  });

  it('a viewer who left while the rule was asked: nothing is opened or written', async () => {
    let rig_: ReturnType<typeof rig> | undefined;
    setSharedRunWatch(async () => {
      // The viewer disconnects while the rule is being asked.
      (rig_!.res as unknown as { destroyed: boolean }).destroyed = true;
      return true;
    });
    rig_ = rig('shared', 'user-2');
    await rig_.stream();
    expect(rig_.streams.open.called).to.equal(false);
    expect(rig_.res.writeHead.called).to.equal(false);
    expect(rig_.next.called).to.equal(false);
  });

  it('the run\'s owner is never asked about', async () => {
    const policy = sinon.stub().resolves(false);
    setSharedRunWatch(policy);
    const { stream, streams, next } = rig('owner', 'user-1');
    await stream();
    expect(policy.called).to.equal(false);
    expect(next.called).to.equal(false);
    expect(streams.open.calledOnce).to.equal(true);
    expect(streams.open.firstCall.args[0]).to.include({ audience: 'owner', viewerId: 'user-1' });
  });
});
