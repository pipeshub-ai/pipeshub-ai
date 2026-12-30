/**
 * P7.3 worker memory routes: how a refusal reaches the worker. A malformed
 * request is a 400 that names nothing of the body, an authority refusal is
 * logged and answered as such, and a memory refusal keeps its code.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { AgentHarnessMemoryController } from '../../../src/modules/agent-harness/transport/memory-controller';
import {
  HarnessMemoryRefusedError,
  HarnessUnauthorizedError,
} from '../../../src/modules/agent-harness/domain/errors';
import { BaseError } from '../../../src/libs/errors/base.error';

const claims = { orgId: 'org-1', runId: 'run-1', attemptId: 'a-1', fence: 1 };

const request = (body: Record<string, unknown>) =>
  ({
    params: { runId: 'run-1' },
    query: {},
    body,
    method: 'POST',
    baseUrl: '/internal',
    path: '/runs/run-1/memories',
    harnessAttempt: claims,
  }) as never;

const validBody = {
  attemptId: 'a-1',
  fence: 1,
  content: 'Prefers metric units',
  kind: 'preference',
  scope: 'user',
};

const world = () => {
  const logger = {
    warn: sinon.spy(),
    info: sinon.spy(),
    error: sinon.spy(),
    debug: sinon.spy(),
  };
  const memories = {
    propose: sinon.stub(),
    recallForRun: sinon.stub(),
    proposedInTurn: sinon.stub().resolves([]),
    searchForRun: sinon.stub().resolves([]),
    forgettableForRun: sinon.stub(),
    forgetForRun: sinon.stub(),
  };
  const authority = { authorizeAttempt: sinon.stub().resolves() };
  const controller = new AgentHarnessMemoryController(
    memories as never,
    authority as never,
    logger as never,
  );
  const res = { status: sinon.stub(), json: sinon.spy() };
  res.status.returns(res);
  return { controller, memories, authority, logger, res };
};

const refusalOf = async (
  w: ReturnType<typeof world>,
  body: Record<string, unknown>,
): Promise<BaseError> => {
  const next = sinon.spy();
  await w.controller.propose(request(body), w.res as never, next);
  expect(next.calledOnce).to.equal(true);
  expect(w.res.json.called).to.equal(false);
  return next.firstCall.args[0] as BaseError;
};

describe('agent harness memory controller refusals (P7.3)', () => {
  it('answers a malformed proposal 400 without echoing it, and logs why for the run', async () => {
    const w = world();
    const error = await refusalOf(w, { ...validBody, content: '', extra: 'x' });
    expect(error.statusCode).to.equal(400);
    expect(error.message).to.equal('Invalid memory request');
    expect(w.memories.propose.called).to.equal(false);
    expect(w.logger.warn.firstCall.args[0]).to.equal('memory.refused');
    expect(w.logger.warn.firstCall.args[1]).to.deep.include({
      orgId: 'org-1',
      runId: 'run-1',
      reason: 'invalid_request',
    });
  });

  it('logs an authority refusal and answers it unauthorized, before any memory is written', async () => {
    const w = world();
    w.authority.authorizeAttempt.rejects(new HarnessUnauthorizedError('superseded'));
    const error = await refusalOf(w, validBody);
    expect(error.statusCode).to.equal(401);
    expect(w.memories.propose.called).to.equal(false);
    expect(w.logger.warn.firstCall.args[0]).to.equal('authority.refused');
  });

  it("keeps a memory refusal's code and status", async () => {
    const w = world();
    w.memories.propose.rejects(
      new HarnessMemoryRefusedError('MEMORY_WRITE_NOT_GRANTED', 'not granted'),
    );
    const error = await refusalOf(w, validBody);
    expect(error.statusCode).to.equal(403);
    expect(error.code).to.equal('HTTP_AGENT_HARNESS_MEMORY_WRITE_NOT_GRANTED');
  });

  it('answers a proposal the service accepted with 200', async () => {
    const w = world();
    w.memories.propose.resolves({ memoryId: 'm-1', status: 'proposed' });
    const next = sinon.spy();
    await w.controller.propose(request(validBody), w.res as never, next);
    expect(next.called).to.equal(false);
    expect(w.res.status.firstCall.args[0]).to.equal(200);
    expect(w.res.json.firstCall.args[0]).to.deep.equal({ memoryId: 'm-1', status: 'proposed' });
    expect(w.memories.propose.firstCall.args).to.deep.equal([
      'org-1',
      'run-1',
      { content: 'Prefers metric units', kind: 'preference', scope: 'user' },
    ]);
  });

  it("memory v2 F: the after-turn pass's read asks for what the person has, fenced like any other", async () => {
    const w = world();
    w.memories.recallForRun.resolves([]);
    const read = (query: Record<string, unknown>) =>
      w.controller.recall(
        { ...(request({}) as object), method: 'GET', query } as never,
        w.res as never,
        sinon.spy(),
      );
    await read({ attemptId: 'a-1', fence: '1' });
    await read({ attemptId: 'a-1', fence: '1', known: 'true' });
    expect(w.memories.recallForRun.args).to.deep.equal([
      ['org-1', 'run-1', { known: false }],
      ['org-1', 'run-1', { known: true }],
    ]);
    expect(w.authority.authorizeAttempt.lastCall.args[1]).to.not.have.property(
      'known',
    );
  });

  describe('ADR-MEM-04: forget_memory', () => {
    const DIGEST = `sha256:${'a'.repeat(64)}`;
    const forgetRequest = (body: Record<string, unknown>) =>
      ({
        params: { runId: 'run-1', memoryId: 'm-1' },
        query: {},
        body,
        method: 'POST',
        baseUrl: '/internal',
        path: '/runs/run-1/memories/m-1/forget',
        harnessAttempt: claims,
      }) as never;

    it("hands the service the approved call's interaction and digest, the attempt checked first", async () => {
      const w = world();
      w.memories.forgetForRun.resolves({ forgotten: true });
      const next = sinon.spy();
      await w.controller.forget(
        forgetRequest({ attemptId: 'a-1', fence: 1, interactionId: 'ix-1', callArgsDigest: DIGEST }),
        w.res as never,
        next,
      );
      expect(next.called).to.equal(false);
      expect(w.authority.authorizeAttempt.firstCall.args[1]).to.deep.equal({ attemptId: 'a-1', fence: 1 });
      expect(w.memories.forgetForRun.firstCall.args).to.deep.equal([
        'org-1',
        'run-1',
        'm-1',
        { interactionId: 'ix-1', callArgsDigest: DIGEST },
      ]);
      expect(w.res.json.firstCall.args[0]).to.deep.equal({ forgotten: true });
    });

    it('refuses a forget without an approved call, or with a digest that is not one, before the service', async () => {
      for (const body of [
        { attemptId: 'a-1', fence: 1 },
        { attemptId: 'a-1', fence: 1, interactionId: 'ix-1', callArgsDigest: 'not-a-digest' },
        // The worker's digests are `sha256:` + hex (harness_core args_digest); a bare hex digest is not one.
        { attemptId: 'a-1', fence: 1, interactionId: 'ix-1', callArgsDigest: 'a'.repeat(64) },
      ]) {
        const w = world();
        const next = sinon.spy();
        await w.controller.forget(forgetRequest(body), w.res as never, next);
        expect((next.firstCall.args[0] as BaseError).statusCode).to.equal(400);
        expect(w.memories.forgetForRun.called).to.equal(false);
      }
    });

    it("keeps the service's refusal: not approved is 403", async () => {
      const w = world();
      w.memories.forgetForRun.rejects(new HarnessMemoryRefusedError('MEMORY_FORGET_NOT_APPROVED', 'no'));
      const next = sinon.spy();
      await w.controller.forget(
        forgetRequest({ attemptId: 'a-1', fence: 1, interactionId: 'ix-1', callArgsDigest: DIGEST }),
        w.res as never,
        next,
      );
      const error = next.firstCall.args[0] as BaseError;
      expect(error.statusCode).to.equal(403);
      expect(error.code).to.equal('HTTP_AGENT_HARNESS_MEMORY_FORGET_NOT_APPROVED');
    });

    it('asks whether a memory is forgettable with the attempt only', async () => {
      const w = world();
      w.memories.forgettableForRun.resolves({ memoryId: 'm-1', scope: 'user' });
      const next = sinon.spy();
      await w.controller.forgettable(
        { ...(forgetRequest({}) as object), method: 'GET', query: { attemptId: 'a-1', fence: '1' } } as never,
        w.res as never,
        next,
      );
      expect(next.called).to.equal(false);
      expect(w.memories.forgettableForRun.firstCall.args).to.deep.equal(['org-1', 'run-1', 'm-1']);
      expect(w.res.json.firstCall.args[0]).to.deep.equal({ memoryId: 'm-1', scope: 'user' });
    });
  });

  describe('ADR-MEM-03 D3: a run looks a memory up', () => {
    const searching = (query: Record<string, unknown>) =>
      ({
        params: { runId: 'run-1' },
        query,
        body: {},
        method: 'GET',
        baseUrl: '/internal',
        path: '/runs/run-1/memories/search',
        harnessAttempt: claims,
      }) as never;

    it('searches the attempt\'s run with the words given, fenced like every worker call', async () => {
      const w = world();
      w.memories.searchForRun.resolves([{ memoryId: 'm-1', scope: 'user', kind: 'fact', content: 'Is CTO.', label: { complete: true, sources: [] } }]);
      const next = sinon.spy();
      await w.controller.search(searching({ attemptId: 'a-1', fence: '1', q: '  CTO role ' }), w.res as never, next);
      expect(next.called).to.equal(false);
      expect(w.authority.authorizeAttempt.firstCall.args[1]).to.deep.equal({ attemptId: 'a-1', fence: 1 });
      expect(w.memories.searchForRun.firstCall.args).to.deep.equal(['org-1', 'run-1', 'CTO role']);
      expect(w.res.json.firstCall.args[0]).to.have.nested.property('memories[0].memoryId', 'm-1');
    });

    it('refuses no words, too many, or an unfenced call, before anything is read', async () => {
      for (const query of [
        { attemptId: 'a-1', fence: '1', q: '   ' },
        { attemptId: 'a-1', fence: '1', q: 'x'.repeat(501) },
        { attemptId: 'a-1', q: 'CTO' },
        { attemptId: 'a-1', fence: '1', q: 'CTO', extra: 'no' },
      ]) {
        const w = world();
        const next = sinon.spy();
        await w.controller.search(searching(query), w.res as never, next);
        expect((next.firstCall.args[0] as BaseError).statusCode, JSON.stringify(query)).to.equal(400);
        expect(w.memories.searchForRun.called).to.equal(false);
      }
    });
  });
});

describe('agent harness memory packet route (memory v2 B1)', () => {
  const packetRequest = (body: Record<string, unknown>) =>
    ({
      params: { runId: 'run-1' },
      query: {},
      body,
      method: 'POST',
      baseUrl: '/internal',
      path: '/runs/run-1/memories/packet',
      harnessAttempt: claims,
    }) as never;
  const controllerWith = (packets: unknown) => {
    const authority = { authorizeAttempt: sinon.stub().resolves() };
    const controller = new AgentHarnessMemoryController(
      {} as never,
      authority as never,
      { warn: sinon.spy(), info: sinon.spy(), error: sinon.spy(), debug: sinon.spy() } as never,
      packets as never,
    );
    const res = { status: sinon.stub(), json: sinon.spy() };
    res.status.returns(res);
    return { controller, authority, res };
  };

  it("serves the token's own run and org, never one the body names", async () => {
    const serve = sinon.stub().resolves({ outcome: 'checked', seq: 3, parts: [] });
    const { controller, authority, res } = controllerWith({ serve });
    const next = sinon.spy();
    await controller.packet(packetRequest({ attemptId: 'a-1', fence: 1, contentKeys: ['k1'] }), res as never, next);
    expect(next.called).to.equal(false);
    expect(authority.authorizeAttempt.firstCall.args[1]).to.deep.equal({ attemptId: 'a-1', fence: 1 });
    expect(serve.firstCall.args).to.deep.equal(['org-1', 'run-1', ['k1'], 'push']);
    expect(res.json.firstCall.args[0]).to.deep.equal({ outcome: 'checked', seq: 3, parts: [] });
  });

  it('names who asks (memory v2 B2): the recall tool says so, a body without it is the pre-run packet', async () => {
    const serve = sinon.stub().resolves({ outcome: 'checked', seq: 3, parts: [] });
    const { controller, res } = controllerWith({ serve });
    const next = sinon.spy();
    await controller.packet(packetRequest({ attemptId: 'a-1', fence: 1, contentKeys: ['k1'], via: 'tool' }), res as never, next);
    expect(next.called).to.equal(false);
    expect(serve.firstCall.args).to.deep.equal(['org-1', 'run-1', ['k1'], 'tool']);
  });

  it('a Node that does not serve the packet answers unavailable; too many keys or another field is a 400', async () => {
    const unbound = controllerWith(null);
    const next = sinon.spy();
    await unbound.controller.packet(packetRequest({ attemptId: 'a-1', fence: 1, contentKeys: [] }), unbound.res as never, next);
    expect((next.firstCall.args[0] as BaseError).statusCode).to.equal(503);
    const bound = controllerWith({ serve: sinon.stub() });
    for (const body of [
      { attemptId: 'a-1', fence: 1, contentKeys: Array.from({ length: 51 }, (_, n) => `k${n}`) },
      { attemptId: 'a-1', fence: 1, contentKeys: [], orgId: 'org-2' },
      { attemptId: 'a-1', fence: 1, contentKeys: [], via: 'loop' },
    ]) {
      const refused = sinon.spy();
      await bound.controller.packet(packetRequest(body), bound.res as never, refused);
      expect((refused.firstCall.args[0] as BaseError).statusCode).to.equal(400);
    }
  });
});

