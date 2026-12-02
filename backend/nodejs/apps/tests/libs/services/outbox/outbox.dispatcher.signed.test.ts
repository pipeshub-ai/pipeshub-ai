import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { OutboxDispatcher } from '../../../../src/libs/services/outbox/outbox.dispatcher';
import {
  setOutboxRepository,
  type OutboxEventRow,
  type OutboxRepository,
} from '../../../../src/libs/repositories/outbox';
import {
  configureEnvelope,
  deriveKey,
  runWithEnvelope,
  signMessage,
} from '../../../../src/libs/context/envelope';
import { forOrg, getCurrentOrgId } from '../../../../src/libs/context/orgContext';

// With ENVELOPE_SIGN on, a consumer that enforces the envelope drops anything unsigned. Events written to the outbox
// (an organization created, a user added) are relayed later, by the dispatcher, with no request around them: each must
// still go out signed, under the organization the event itself names, and under no other.
describe('libs/services/outbox: events relayed with signing on', () => {
  const ORG_A = '6b0900000000000000000a01';
  const ORG_B = '6b0900000000000000000b02';
  let saved: Record<string, string | undefined>;
  let wire: Array<{ topic: string; value: unknown; boundOrg: string | undefined }>;
  let published: string[];
  let failed: string[];

  const logger = { info: sinon.stub(), debug: sinon.stub(), warn: sinon.stub(), error: sinon.stub() };

  /** The broker as Redis Streams uses it: an object value is signed in the org bound at publish, text goes as is. */
  const producer = {
    isConnected: () => true,
    connect: async () => {},
    publish: async (topic: string, m: { value: unknown }) => {
      const value =
        m.value !== null && typeof m.value === 'object'
          ? JSON.parse(JSON.stringify(signMessage(topic, { ...(m.value as Record<string, unknown>) })))
          : m.value;
      wire.push({ topic, value, boundOrg: getCurrentOrgId() });
    },
  };

  const outbox = (rows: Array<Record<string, unknown>>): OutboxRepository => {
    const queue = [...rows];
    return {
      claimNext: async () => (queue.shift() as OutboxEventRow | undefined) ?? null,
      markPublished: async (id: string) => {
        published.push(id);
      },
      markFailed: async (id: string) => {
        failed.push(id);
      },
    } as unknown as OutboxRepository;
  };

  const event = (eventType: string, payload: unknown, extra: Record<string, unknown> = {}) => ({
    _id: new mongoose.Types.ObjectId().toHexString(),
    topic: 'entity-events',
    key: eventType,
    orderingKey: 'org:x',
    value: JSON.stringify({ eventType, timestamp: 1, payload }),
    headers: { eventType },
    attempts: 0,
    status: 'publishing',
    ...extra,
  });

  const drain = async (rows: Array<Record<string, unknown>>) => {
    setOutboxRepository(outbox(rows));
    return new OutboxDispatcher(producer as never, logger as never, 3_600_000).drain();
  };

  /** What an enforcing consumer makes of a message: the org it is bound to while handling it, or a refusal. */
  const consume = async (value: unknown): Promise<{ org?: string; payload?: Record<string, unknown>; refused?: string }> => {
    try {
      let seen: { org?: string; payload?: Record<string, unknown> } = {};
      await runWithEnvelope('entity-events', value, async (v) => {
        seen = { org: getCurrentOrgId(), payload: (v as { payload?: Record<string, unknown> }).payload };
      });
      return seen;
    } catch (error) {
      return { refused: (error as Error).message };
    }
  };

  beforeEach(() => {
    saved = { sign: process.env.ENVELOPE_SIGN, mode: process.env.ORG_CONTEXT_MODE };
    process.env.ENVELOPE_SIGN = 'true';
    process.env.ORG_CONTEXT_MODE = 'enforce';
    const key = deriveKey('outbox-signed-test');
    configureEnvelope(async () => [key], null, key);
    wire = [];
    published = [];
    failed = [];
  });

  afterEach(() => {
    configureEnvelope(null);
    setOutboxRepository();
    sinon.restore();
    if (saved.sign === undefined) delete process.env.ENVELOPE_SIGN;
    else process.env.ENVELOPE_SIGN = saved.sign;
    if (saved.mode === undefined) delete process.env.ORG_CONTEXT_MODE;
    else process.env.ORG_CONTEXT_MODE = saved.mode;
  });

  it('an organization created goes out signed under that organization, and an enforcing consumer takes it', async () => {
    const row = event('orgCreated', { orgId: ORG_A, registeredName: 'Acme' });
    expect(await drain([row])).to.equal(1);

    expect(wire).to.have.length(1);
    expect(wire[0]!.boundOrg).to.equal(ORG_A);
    expect((wire[0]!.value as { ctx?: { orgId?: string } }).ctx?.orgId).to.equal(ORG_A);
    const got = await consume(wire[0]!.value);
    expect(got.refused, got.refused).to.equal(undefined);
    expect(got.org).to.equal(ORG_A);
    expect(got.payload).to.include({ orgId: ORG_A, registeredName: 'Acme' });
    expect(published).to.deep.equal([row._id]);
  });

  it('a user added goes out signed under its own organization', async () => {
    await drain([event('userAdded', { orgId: ORG_B, userId: '6b0900000000000000000c03', email: 'new@b.example' })]);

    const got = await consume(wire[0]!.value);
    expect(got.org).to.equal(ORG_B);
    expect(got.payload).to.include({ orgId: ORG_B, email: 'new@b.example' });
  });

  it('each event of one pass is signed under its own organization, with nothing carried from one to the next', async () => {
    await drain([
      event('userAdded', { orgId: ORG_A, email: 'a@a.example' }),
      event('userAdded', { orgId: ORG_B, email: 'b@b.example' }),
      event('userAdded', { orgId: ORG_A, email: 'a2@a.example' }),
    ]);

    expect(wire.map((w) => w.boundOrg)).to.deep.equal([ORG_A, ORG_B, ORG_A]);
    const orgs = await Promise.all(wire.map(async (w) => (await consume(w.value)).org));
    expect(orgs).to.deep.equal([ORG_A, ORG_B, ORG_A]);
  });

  it('a pass started inside another organization still signs each event under its own, and never under the caller', async () => {
    await forOrg(ORG_B, 'test', () => drain([event('orgCreated', { orgId: ORG_A })]));

    expect(wire[0]!.boundOrg).to.equal(ORG_A);
    expect((await consume(wire[0]!.value)).org).to.equal(ORG_A);
    expect(failed).to.deep.equal([]);
  });

  it('carries the outbox row id as the event id, so a row published twice is recognised', async () => {
    const row = event('orgCreated', { orgId: ORG_A });
    await drain([row]);

    expect((wire[0]!.value as { ctx?: { eventId?: string } }).ctx?.eventId).to.equal(row._id);
  });

  it('a signed event changed on the way (another org, another payload) is refused by the consumer', async () => {
    await drain([event('userAdded', { orgId: ORG_A, email: 'a@a.example' })]);
    const signed = wire[0]!.value as Record<string, unknown>;

    const relabelled = await consume({ ...signed, payload: JSON.stringify({ orgId: ORG_B, email: 'a@a.example' }) });
    expect(relabelled.refused, 'a payload naming another org').to.be.a('string');
    expect(relabelled.org).to.equal(undefined);
  });

  const unbound: Array<[string, unknown]> = [
    ['no payload', undefined],
    ['a payload with no orgId', { userId: 'u1' }],
    ['an orgId that is not an id', { orgId: 'not-an-org' }],
    ['an orgId that is not text', { orgId: { $ne: null } }],
    ['an orgId only nested deeper', { user: { orgId: ORG_A } }],
    ['a payload that is a list', [ORG_A]],
  ];
  for (const [label, payload] of unbound) {
    it(`an event with ${label} is sent as stored, bound to no organization`, async () => {
      const row = event('userAdded', payload);
      await drain([row]);

      expect(wire[0]!.value).to.equal(row.value);
      expect(wire[0]!.boundOrg).to.equal(undefined);
      expect(published).to.deep.equal([row._id]);
    });
  }

  it('a value that is not JSON is sent as stored', async () => {
    const row = event('userAdded', { orgId: ORG_A }, { value: 'not json' });
    await drain([row]);
    expect(wire[0]!.value).to.equal('not json');
  });

  it('with signing off, every event goes out exactly as stored, as before', async () => {
    process.env.ENVELOPE_SIGN = 'false';
    const rows = [event('orgCreated', { orgId: ORG_A }), event('userAdded', { orgId: ORG_B, email: 'b@b.example' })];
    await drain(rows);

    expect(wire.map((w) => w.value)).to.deep.equal(rows.map((r) => r.value));
    expect(wire.map((w) => w.boundOrg)).to.deep.equal([undefined, undefined]);
  });
});
