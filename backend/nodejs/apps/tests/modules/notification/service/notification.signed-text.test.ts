import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { NotificationConsumer } from '../../../../src/modules/notification/service/notification.consumer';
import { NotificationProducer, EventType } from '../../../../src/modules/notification/service/notification.producer';
import { NotificationService } from '../../../../src/modules/notification/service/notification.service';
import { setNotificationRepository } from '../../../../src/libs/repositories/notification';
import { setOutboxRepository } from '../../../../src/libs/repositories/outbox';
import { forOrg, getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import {
  EnvelopeRejected,
  configureEnvelope,
  configureInbox,
  deriveKey,
  envelopeStripped,
  runWithEnvelope,
  signMessage,
} from '../../../../src/libs/context/envelope';
import { MemInbox } from '../../../helpers/memory-inbox';
import { runPartition } from '../../../helpers/kafka-partition';
import { createNotificationMessageConsumer } from '../../../../src/libs/services/message-broker.factory';
import * as RecipientResolver from '../../../../src/modules/notification/utils/notification-recipient.resolver';

// A notification can reach the consumer as JSON text: the outbox re-sends one that way, and any writer to the broker
// can send one. The broker's envelope check opens only an object and lets text through, so the consumer opens text the
// same way: with signing enforced, text is held to exactly the rules an object is, and the consumer's own re-send is
// signed, so it is still delivered.
describe('notification/service/notification.signed-text', () => {
  const id = () => new mongoose.Types.ObjectId().toString();
  const orgA = id();
  const orgB = id();
  const userA = id();
  const userB = id();
  const GROUP = 'notification-consumer-group';
  let savedEnv: { sign: string | undefined; mode: string | undefined; broker: string | undefined };
  let broker: any;
  let logger: any;
  let stored: Array<{ org: string | undefined; doc: Record<string, unknown> }>;
  let outbox: Array<{ org: string | undefined; row: { value: string } & Record<string, unknown> }>;
  let insertNew: sinon.SinonStub;

  // The broker serialises a published value as Redis Streams does: an object is signed in the publisher's org context.
  const wire: Array<Record<string, unknown>> = [];
  const pubBroker = {
    isConnected: () => true,
    connect: async () => {},
    publish: async (topic: string, m: { value: Record<string, unknown> }) => {
      wire.push(JSON.parse(JSON.stringify(signMessage(topic, { ...m.value }))));
    },
  };

  /** One delivery, as the broker makes it: its envelope check opens an object, and hands text over as it is. */
  const deliver = async (value: unknown) => {
    const wrapped = broker.consume.firstCall.args[0];
    await runWithEnvelope('notification', value, (v) => wrapped({ key: 'k1', value: v }), GROUP);
  };
  /** Why the envelope check refused a delivery, or undefined when it was not refused. */
  const refusal = (value: unknown): Promise<string | undefined> =>
    deliver(value).then(
      () => undefined,
      (e: unknown) => {
        if (e instanceof EnvelopeRejected) return e.reason;
        throw e;
      },
    );
  const stripped = () => envelopeStripped.get('notification') ?? 0;

  const store = async (docs: Array<Record<string, unknown>>) => {
    for (const doc of docs) stored.push({ org: getCurrentOrgId(), doc: { ...doc, assignedTo: String(doc.assignedTo) } });
    return { inserted: docs.map((d, i) => ({ ...d, _id: `n${stored.length}-${i}` })), duplicates: 0, refused: [] };
  };

  beforeEach(async () => {
    savedEnv = {
      sign: process.env.ENVELOPE_SIGN,
      mode: process.env.ORG_CONTEXT_MODE,
      broker: process.env.MESSAGE_BROKER,
    };
    process.env.ENVELOPE_SIGN = 'true';
    process.env.ORG_CONTEXT_MODE = 'enforce';
    const key = deriveKey('notification-signed-text-test');
    configureEnvelope(async () => [key], null, key);
    wire.length = 0;
    stored = [];
    outbox = [];
    logger = { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub(), debug: sinon.stub() };
    broker = {
      connect: sinon.stub().resolves(),
      disconnect: sinon.stub().resolves(),
      isConnected: sinon.stub().returns(true),
      subscribe: sinon.stub().resolves(),
      consume: sinon.stub().resolves(),
    };
    sinon.stub(RecipientResolver, 'resolveNotificationRecipientUserIds').callsFake(async (_org: unknown, ids: unknown) =>
      (Array.isArray(ids) ? ids : []).map(String),
    );
    insertNew = sinon.stub().callsFake(store);
    setNotificationRepository({ insertNew, invalidPaths: () => [] } as never);
    setOutboxRepository({
      append: async (row: { value: string } & Record<string, unknown>) => {
        outbox.push({ org: getCurrentOrgId(), row });
      },
    } as never);
    const service = { sendToUser: sinon.stub() } as unknown as NotificationService;
    await new NotificationConsumer(broker, logger, service).consume(sinon.stub().resolves());
  });

  afterEach(() => {
    configureEnvelope(null);
    configureInbox(null);
    setNotificationRepository();
    setOutboxRepository();
    sinon.restore();
    for (const [name, value] of [
      ['ENVELOPE_SIGN', savedEnv.sign],
      ['ORG_CONTEXT_MODE', savedEnv.mode],
      ['MESSAGE_BROKER', savedEnv.broker],
    ] as const) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });

  const notification = (org: string, user: string, title = 'Sync failed') => ({
    orgId: org,
    type: 'CONNECTOR_SYNC_ERROR',
    title,
    message: 'The connector stopped',
    recipientUserIds: [user],
    payload: { connectorId: 'c1' },
  });

  const publish = (org: string, doc: Record<string, unknown>) =>
    forOrg(org, 'test', () =>
      new NotificationProducer(pubBroker as never, logger).publishEvent({
        eventType: EventType.NewNotificationEvent,
        timestamp: Date.now(),
        payload: doc,
      }),
    );

  // How Mongoose hands over a write that failed as a whole (an election): retried, then re-queued.
  const notPrimary = () =>
    new mongoose.mongo.MongoServerError({ message: 'not primary', code: 10107, codeName: 'NotWritablePrimary' });

  /** Publishes *doc* signed in *org*, has its delivery fail past the retry window, and returns the outbox row. */
  const resendOf = async (org: string, doc: Record<string, unknown>) => {
    await publish(org, doc);
    insertNew.rejects(notPrimary());
    const clock = sinon.useFakeTimers({ now: Date.now() });
    try {
      const done = deliver(wire[0]!);
      await clock.tickAsync(30_000);
      await done;
    } finally {
      clock.restore();
    }
    insertNew.callsFake(store);
    expect(outbox).to.have.length(1);
    return outbox[0]!;
  };

  describe('an unsigned notification sent as text', () => {
    it('is refused with signing enforced, and counted, as the same message sent as an object', async () => {
      const before = stripped();

      expect(await refusal(JSON.stringify(notification(orgA, userA)))).to.equal('ctx_stripped');
      expect(stripped()).to.equal(before + 1);
      expect(await refusal(notification(orgA, userA))).to.equal('ctx_stripped');
      expect(stripped()).to.equal(before + 2);

      expect(stored).to.have.length(0);
      expect(insertNew.called).to.equal(false);
    });

    it('is read in shadow mode, and counted, as the same message sent as an object', async () => {
      process.env.ORG_CONTEXT_MODE = 'shadow';
      const before = stripped();

      await deliver(notification(orgA, userA));
      await deliver(JSON.stringify(notification(orgA, userA)));

      expect(stripped()).to.equal(before + 2);
      expect(stored).to.have.length(2);
      expect(stored[1]).to.deep.equal(stored[0]);
      expect(stored[1]!.org).to.equal(orgA);
      expect(stored[1]!.doc).to.include({ orgId: orgA, title: 'Sync failed', assignedTo: userA });
    });
  });

  describe('a signed notification sent as text', () => {
    it('is delivered, as signed, in its signed org', async () => {
      await publish(orgA, notification(orgA, userA));

      expect(await refusal(JSON.stringify(wire[0]!))).to.equal(undefined);

      expect(stored).to.have.length(1);
      expect(stored[0]!.org).to.equal(orgA);
      expect(stored[0]!.doc).to.include({ orgId: orgA, title: 'Sync failed', assignedTo: userA });
      expect(stored[0]!.doc.payload).to.deep.equal({ connectorId: 'c1' });
    });

    it('is read only from what its signature covers: fields added beside it reach no other org, user or text', async () => {
      await publish(orgA, notification(orgA, userA));

      await deliver(JSON.stringify({ ...wire[0]!, orgId: orgB, title: 'Forged', recipientUserIds: [userB] }));

      expect(stored).to.have.length(1);
      expect(stored[0]!.org).to.equal(orgA);
      expect(stored[0]!.doc).to.include({ orgId: orgA, title: 'Sync failed', assignedTo: userA });
    });

    it('is refused when its signed part was changed, in shadow mode too', async () => {
      await publish(orgA, notification(orgA, userA));
      const tampered = JSON.stringify({ ...wire[0]!, payload: String(wire[0]!.payload).replace('Sync failed', 'Forged') });

      expect(await refusal(tampered)).to.equal('bad_signature');
      process.env.ORG_CONTEXT_MODE = 'shadow';
      expect(await refusal(tampered)).to.equal('bad_signature');

      expect(stored).to.have.length(0);
    });

    it('is held to the inbox as the object is: replayed as text after its delivery, it is not stored again', async () => {
      const inbox = new MemInbox();
      configureInbox(inbox);
      await publish(orgA, notification(orgA, userA));

      await deliver(wire[0]!);
      inbox.calls.length = 0;
      await deliver(JSON.stringify(wire[0]!));

      // the inbox knew its event id: the replay stopped there, before anything was read or written
      expect(inbox.calls).to.deep.equal(['seen']);
      expect(stored).to.have.length(1);
    });
  });

  describe("the consumer's re-send of an event whose delivery kept failing", () => {
    it('is signed in the event org, as a new message, and delivered with signing enforced', async () => {
      const { org, row } = await resendOf(orgA, notification(orgA, userA));

      expect(org, 'appended in the event org').to.equal(orgA);
      const sent = JSON.parse(row.value);
      // the producer's signed shape: nothing a consumer reads is left outside the signature
      expect(sent).to.have.keys('ctx', 'payload');
      expect(sent.ctx.orgId).to.equal(orgA);
      expect(sent.ctx.eventId, 'its own event id').to.be.a('string').and.not.equal((wire[0]!.ctx as { eventId: string }).eventId);
      expect(JSON.parse(sent.payload).notification).to.include({ orgId: orgA, title: 'Sync failed', redelivery: 1 });

      // the dispatcher publishes the row's text as it is, so the broker hands the consumer text
      expect(await refusal(row.value)).to.equal(undefined);

      expect(stored).to.have.length(1);
      expect(stored[0]!.org).to.equal(orgA);
      expect(stored[0]!.doc).to.include({ orgId: orgA, title: 'Sync failed', assignedTo: userA });
      expect(stored[0]!.doc).to.not.have.property('redelivery');
    });

    it('is refused with signing enforced when its signed part was changed, or when it was sent unsigned', async () => {
      const { row } = await resendOf(orgA, notification(orgA, userA));
      const sent = JSON.parse(row.value);

      const otherRecipient = JSON.stringify({ ...sent, payload: String(sent.payload).replace(userA, userB) });
      expect(await refusal(otherRecipient)).to.equal('bad_signature');
      const otherOrg = JSON.stringify({ ...sent, ctx: { ...sent.ctx, orgId: orgB } });
      expect(await refusal(otherOrg)).to.equal('bad_signature');
      // a re-send written unsigned, as the outbox wrote them before re-sends were signed
      const before = stripped();
      expect(await refusal(JSON.stringify({ ...notification(orgA, userA), redelivery: 1 }))).to.equal('ctx_stripped');
      expect(stripped()).to.equal(before + 1);

      expect(stored).to.have.length(0);
    });

    it('published twice is stored once: the inbox holds its event id', async () => {
      configureInbox(new MemInbox());
      const { row } = await resendOf(orgA, notification(orgA, userA));

      await deliver(row.value);
      await deliver(row.value);

      expect(stored).to.have.length(1);
    });
  });

  describe('over Kafka, where the notification consumer commits each offset once its message is handled', () => {
    it('a notification refused as text is counted, logged and committed past: the next one on its partition is stored', async () => {
      process.env.MESSAGE_BROKER = 'kafka';
      const appConfig = { kafka: { brokers: ['localhost:9092'] }, redis: { host: 'localhost', port: 6379 } } as never;
      const connection = createNotificationMessageConsumer(appConfig, logger);
      const committed: string[] = [];
      const kafkajs = {
        connect: sinon.stub().resolves(),
        run: sinon.stub().resolves(),
        commitOffsets: sinon.stub().callsFake(async ([c]: Array<{ offset: string }>) => {
          committed.push(c!.offset);
        }),
      };
      (connection as unknown as { consumer: typeof kafkajs }).consumer = kafkajs;
      await connection.connect();
      const service = { sendToUser: sinon.stub() } as unknown as NotificationService;
      await new NotificationConsumer(connection, logger, service).consume(sinon.stub().resolves());
      const eachMessage = kafkajs.run.firstCall.args[0].eachMessage;
      await publish(orgA, notification(orgA, userA));
      const before = stripped();

      const delivered = await runPartition(eachMessage, [
        JSON.stringify(JSON.stringify(notification(orgA, userB, 'Unsigned'))),
        JSON.stringify(wire[0]),
      ]);

      expect(delivered, 'the refused one is delivered once').to.deep.equal(['41', '42']);
      expect(committed).to.deep.equal(['42', '43']);
      expect(stripped()).to.equal(before + 1);
      expect(logger.error.calledWith('Error processing message', sinon.match({ error: 'ctx_stripped' }))).to.equal(true);
      expect(stored).to.have.length(1);
      expect(stored[0]!.org).to.equal(orgA);
      expect(stored[0]!.doc).to.include({ orgId: orgA, title: 'Sync failed', assignedTo: userA });
    });
  });
});
