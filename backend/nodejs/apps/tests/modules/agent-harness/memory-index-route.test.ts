/**
 * MEM-V2 V1.3: the memory projector's reads of its authority over HTTP, with the real internal router and the real
 * worker-credential guard; the authority is a stub. What the authority itself gives is memory-index-authority.test.ts.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import { AddressInfo } from 'node:net';
import { Server } from 'node:http';
import { Container } from 'inversify';
import { InMemoryExecutionStore } from '../../../src/modules/agent-harness/adapters/in-memory-execution-store';
import { InMemoryPayloadStore } from '../../../src/modules/agent-harness/adapters/in-memory-journal-store';
import { InMemoryConfigDocumentStore } from '../../../src/modules/agent-harness/adapters/in-memory-config-document-store';
import {
  AGENT_HARNESS_AUTHORITY,
  AGENT_HARNESS_EXECUTION_SERVICE,
  createHarnessAuthority,
} from '../../../src/modules/agent-harness/composition';
import { AGENT_HARNESS_MEMORY_PARTS } from '../../../src/modules/agent-harness/binders/tokens';
import type { MemoryIndexAuthority } from '../../../src/modules/agent-harness/application/memory-index/memory-index-authority';
import {
  AGENT_HARNESS_INTERNAL_PREFIX,
  createAgentHarnessInternalRouter,
} from '../../../src/modules/agent-harness/transport/internal-routes';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { contractClock, createContractHarness } from './support/execution-store-contract';

const ORG = '0000000000000000000000a1';
const KEY = 'a'.repeat(64);

describe('MEM-V2 V1.3 the memory index authority routes', function () {
  this.timeout(20_000);
  let server: Server;
  let base: string;
  let credential: string;
  let calls: unknown[][];
  let down: boolean;

  beforeEach(async () => {
    const clock = contractClock();
    const store = new InMemoryExecutionStore(clock);
    const h = createContractHarness(
      {
        executionStore: store,
        journal: store.journal,
        payloads: new InMemoryPayloadStore(),
        admissionStore: store,
        dispatches: async () => [],
        deletePayload: async () => undefined,
      },
      clock,
    );
    const stores = {
      workerCredential: new InMemoryConfigDocumentStore<never>(),
      attemptSigningKeys: new InMemoryConfigDocumentStore<never>(),
      attemptPublicKeys: new InMemoryConfigDocumentStore<never>(),
    };
    const authority = createHarnessAuthority(stores as never, h.service, { now: () => Date.UTC(2026, 11, 23) });
    await authority.provision(null);
    credential = ((await stores.workerCredential.read()).value as unknown as { current: string }).current;
    calls = [];
    down = false;
    const answer = <T>(name: string, value: T) =>
      (...args: unknown[]): Promise<T> => {
        calls.push([name, ...args]);
        return down ? Promise.reject(new Error('mongodb://user:secret@host refused')) : Promise.resolve(value);
      };
    const index = {
      orgs: answer('orgs', [ORG]),
      deletedOrgs: answer('deletedOrgs', [ORG]),
      partitions: answer('partitions', ['person:u1']),
      existing: answer('existing', ['person:u1']),
      read: answer('read', [{ itemId: KEY, version: 'v', text: 'I moved to Pune', speaker: 'user', saidAt: 1_766_400_000_000, origins: [] }]),
      changes: answer('changes', { seq: 4, contentKeys: [KEY] }),
      list: answer('list', { seq: 4, versions: { [KEY]: 'v' }, nextCursor: null }),
    } as unknown as MemoryIndexAuthority;
    const container = new Container();
    container.bind(AGENT_HARNESS_EXECUTION_SERVICE).toConstantValue(h.service);
    container.bind(AGENT_HARNESS_AUTHORITY).toConstantValue(authority);
    container.bind(AGENT_HARNESS_MEMORY_PARTS).toConstantValue({ index });
    const app = express();
    app.use(express.json());
    app.use(AGENT_HARNESS_INTERNAL_PREFIX, createAgentHarnessInternalRouter(container));
    app.use(ErrorMiddleware.handleError());
    server = await new Promise<Server>((resolve) => {
      const listening = app.listen(0, () => resolve(listening));
    });
    base = `http://127.0.0.1:${String((server.address() as AddressInfo).port)}${AGENT_HARNESS_INTERNAL_PREFIX}/memory-index`;
  });

  afterEach(async () => {
    await new Promise((resolve) => server.close(resolve));
  });

  const call = async (path: string, body?: unknown, bearer: string | null = credential) => {
    const response = await fetch(`${base}${path}`, {
      method: body === undefined ? 'GET' : 'POST',
      headers: {
        ...(bearer === null ? {} : { authorization: `Bearer ${bearer}` }),
        ...(body === undefined ? {} : { 'content-type': 'application/json' }),
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    const text = await response.text();
    return { status: response.status, text, body: text === '' ? null : (JSON.parse(text) as Record<string, unknown>) };
  };

  it('answers every read to the worker credential only', async () => {
    for (const [path, body] of [
      ['/orgs', undefined],
      ['/deleted-orgs', undefined],
      [`/orgs/${ORG}/partitions`, undefined],
      [`/orgs/${ORG}/owners`, { partitionKeys: ['person:u1'] }],
      [`/orgs/${ORG}/items`, { partitionKey: 'person:u1', itemIds: [KEY] }],
      [`/orgs/${ORG}/changes?partitionKey=person:u1&after=0`, undefined],
      [`/orgs/${ORG}/listing?partitionKey=person:u1`, undefined],
    ] as const) {
      expect((await call(path, body, null)).status, path).to.equal(401);
      expect((await call(path, body, 'not-the-credential')).status, path).to.equal(401);
      expect((await call(path, body)).status, path).to.equal(200);
    }
  });

  it('gives the items, the feed and the listing as the authority answers them', async () => {
    expect((await call(`/orgs/${ORG}/items`, { partitionKey: 'person:u1', itemIds: [KEY] })).body).to.deep.equal({
      items: [{ itemId: KEY, version: 'v', text: 'I moved to Pune', speaker: 'user', saidAt: 1_766_400_000_000, origins: [] }],
    });
    expect((await call(`/orgs/${ORG}/changes?partitionKey=person:u1&after=2`)).body).to.deep.equal({ feed: { seq: 4, itemIds: [KEY] } });
    expect(calls.at(-1)).to.deep.equal(['changes', ORG, 'person:u1', 2]);
    expect((await call('/deleted-orgs')).body).to.deep.equal({ orgIds: [ORG] });
    expect((await call(`/orgs/${ORG}/listing?partitionKey=person:u1&limit=10`)).body).to.deep.equal({
      seq: 4,
      versions: { [KEY]: 'v' },
      nextCursor: null,
    });
    expect(calls.at(-1)).to.deep.equal(['list', ORG, 'person:u1', null, 10]);
  });

  it('refuses a malformed partition, content key or org with a 400 and asks the authority nothing', async () => {
    calls = [];
    expect((await call(`/orgs/${ORG}/items`, { partitionKey: 'agent:x', itemIds: [KEY] })).status).to.equal(400);
    expect((await call(`/orgs/${ORG}/items`, { partitionKey: 'person:u1', itemIds: ['../x'] })).status).to.equal(400);
    expect((await call(`/orgs/${ORG}/changes?partitionKey=person:u1&after=-1`)).status).to.equal(400);
    expect(calls).to.deep.equal([]);
  });

  it('an authority that cannot be read is a 503, never an empty answer, and says nothing of the cause', async () => {
    down = true;
    const reply = await call(`/orgs/${ORG}/items`, { partitionKey: 'person:u1', itemIds: [KEY] });
    expect(reply.status).to.equal(503);
    expect(reply.text).to.not.contain('secret');
    expect((await call(`/orgs/${ORG}/changes?partitionKey=person:u1&after=0`)).status).to.equal(503);
    expect((await call('/deleted-orgs')).status).to.equal(503);
  });
});
