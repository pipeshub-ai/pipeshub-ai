/**
 * An agent the caller cannot use is answered as missing (404), as a run they cannot see is, so the answer does not
 * say whether it exists; and the org's harness switch that cannot be read is a 503, never "not turned on" (404).
 */
import { expect } from 'chai';
import express from 'express';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import jwt from 'jsonwebtoken';
import sinon from 'sinon';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import {
  ForbiddenError,
  NotFoundError,
} from '../../../src/libs/errors/http.errors';
import {
  isKnownRefusal,
  refusal,
} from '../../../src/modules/agent-harness/application/admission/refusals';
import {
  orgHarnessLabsFlag,
  orgHarnessOn,
  recordOrgHarnessReader,
} from '../../../src/modules/agent-harness/config';
import {
  AgentNotVisibleError,
  HarnessForbiddenError,
} from '../../../src/modules/agent-harness/domain/errors';
import { transportError } from '../../../src/modules/agent-harness/transport/errors';
import {
  AGENT_HARNESS_API_PREFIX,
  AGENT_HARNESS_NOT_ON_FOR_ORG,
  AGENT_HARNESS_SWITCH_UNREADABLE,
  harnessNamespaceWhileOff,
  whenHarnessSwitchedOn,
} from '../../../src/modules/agent-harness/transport/harness-switch';

const ORG = 'org-not-visible';

describe('an agent the caller cannot use is answered as missing (404)', () => {
  it('reaches the client as 404 "Agent not found"', () => {
    const answered = transportError(new AgentNotVisibleError());
    expect(answered).to.be.instanceOf(NotFoundError);
    expect((answered as NotFoundError).message).to.equal('Agent not found');
  });

  it('guard: any other forbidden refusal stays 403', () => {
    expect(transportError(new HarnessForbiddenError())).to.be.instanceOf(
      ForbiddenError,
    );
  });

  it('is still a known refusal to admission, logged as forbidden, not an outage', () => {
    expect(isKnownRefusal(new AgentNotVisibleError())).to.equal(true);
    expect(refusal(new AgentNotVisibleError(), 'unavailable').reason).to.equal(
      'forbidden',
    );
  });
});

describe('the harness namespace when the org switch cannot be read', () => {
  const env = { AGENT_HARNESS_WORKER_ENABLED: 'true' };
  const bearer = `Bearer ${jwt.sign({ orgId: ORG }, 'test-secret')}`;

  const call = async (
    path = `${AGENT_HARNESS_API_PREFIX}/runs`,
  ): Promise<{
    status: number;
    body: any;
    retryAfter: string | null;
  }> => {
    const app = express();
    app.use(AGENT_HARNESS_API_PREFIX, harnessNamespaceWhileOff(env));
    app.get(`${AGENT_HARNESS_API_PREFIX}/runs`, (_req, res) => {
      res.json({ served: true });
    });
    const harness = express.Router();
    harness.get('/runs', (_req, res) => {
      res.json({ harness: true });
    });
    app.use('/api/v1/conversations', whenHarnessSwitchedOn(harness, env));
    app.get('/api/v1/conversations/:id', (req, res) => {
      res.json({ classic: req.params.id });
    });
    app.use(ErrorMiddleware.handleError());
    // eslint-disable-next-line @typescript-eslint/no-misused-promises -- Express apps are request listeners
    const server = http.createServer(app);
    await new Promise<void>((resolve) =>
      server.listen(0, '127.0.0.1', resolve),
    );
    try {
      const { port } = server.address() as AddressInfo;
      const res = await fetch(
        `http://127.0.0.1:${port}${path}`,
        { headers: { authorization: bearer } },
      );
      return {
        status: res.status,
        body: await res.json(),
        retryAfter: res.headers.get('retry-after'),
      };
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  };

  beforeEach(() => {
    sinon
      .stub(ErrorMiddleware as unknown as { logger: unknown }, 'logger')
      .value({
        error: sinon.stub(),
        warn: sinon.stub(),
        info: sinon.stub(),
        debug: sinon.stub(),
      });
  });
  afterEach(() => sinon.restore());

  it('a failing settings read answers 503 with Retry-After, not "not turned on"', async () => {
    recordOrgHarnessReader(() => Promise.reject(new Error('settings store down')));
    const res = await call();
    expect(res.status).to.equal(503);
    expect(res.retryAfter).to.equal('5');
    expect(res.body.error.message).to.equal(AGENT_HARNESS_SWITCH_UNREADABLE);
  });

  it('the 503 keeps the failed read as its cause, so the log line says why', async () => {
    const failure = new Error('settings store down');
    recordOrgHarnessReader(() => Promise.reject(failure));
    const passed = await new Promise<unknown>((resolve) => {
      void harnessNamespaceWhileOff(env)(
        { headers: { authorization: bearer } } as express.Request,
        {} as express.Response,
        resolve,
      );
    });
    expect(passed).to.have.property('cause', failure);
  });

  it('guard (ADR-OPS-08): during the same failed read, routing falls back to the classic routes', async () => {
    recordOrgHarnessReader(() => Promise.reject(new Error('settings store down')));
    const res = await call('/api/v1/conversations/runs');
    expect(res.status).to.equal(200);
    expect(res.body).to.deep.equal({ classic: 'runs' });
  });

  it('guard: an org with the harness off still gets 404 that says why', async () => {
    recordOrgHarnessReader(() => Promise.resolve(false));
    const res = await call();
    expect(res.status).to.equal(404);
    expect(res.body.error.message).to.equal(AGENT_HARNESS_NOT_ON_FOR_ORG);
  });

  it('guard: before a reader is recorded the org reads as off (404)', async () => {
    recordOrgHarnessReader(null);
    expect((await call()).status).to.equal(404);
  });

  it('guard: an org with the harness on reaches the route', async () => {
    recordOrgHarnessReader(() => Promise.resolve(true));
    const res = await call();
    expect(res.status).to.equal(200);
    expect(res.body).to.deep.equal({ served: true });
  });

  it('the Labs flag rejects on a failed read (unknown), while routing still reads it as off (ADR-OPS-08)', async () => {
    recordOrgHarnessReader(() => Promise.reject(new Error('settings store down')));
    let rejected = false;
    await orgHarnessLabsFlag(ORG).catch(() => {
      rejected = true;
    });
    expect(rejected).to.equal(true);
    expect(await orgHarnessOn(ORG, env)).to.equal(false);
    recordOrgHarnessReader(null);
    expect(await orgHarnessLabsFlag(ORG)).to.equal(null);
  });
});
