/**
 * MEM-V2-CIT-3b (QA-CIT3b2-4/5/8): the `recordIndexed` consumer is a work queue in a group of its own on every broker,
 * with the notification consumer's 120 s liveness, and on Kafka a handler that throws (a park the store refused) is
 * never committed: the message comes again.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { createMockLogger } from '../../helpers/mock-logger';
import { runPartition } from '../../helpers/kafka-partition';
import {
  CITATION_VERIFY_CONSUMER_GROUP,
  createCitationVerifyMessageConsumer,
  createNotificationMessageConsumer,
  NOTIFICATION_CONSUMER_GROUP,
} from '../../../src/libs/services/message-broker.factory';

const appConfig = { kafka: { brokers: ['localhost:9092'] }, redis: { host: 'localhost', port: 6379 } } as never;

describe('MEM-V2-CIT-3b: the citation-verify consumer', () => {
  let broker: string | undefined;
  beforeEach(() => {
    broker = process.env.MESSAGE_BROKER;
  });
  afterEach(() => {
    sinon.restore();
    if (broker === undefined) delete process.env.MESSAGE_BROKER;
    else process.env.MESSAGE_BROKER = broker;
  });

  const configOf = (kind: string): Record<string, unknown> => {
    process.env.MESSAGE_BROKER = kind;
    const consumer = createCitationVerifyMessageConsumer(appConfig, createMockLogger() as never);
    return (consumer as unknown as { config: Record<string, unknown> }).config;
  };

  it('Kafka: its own group, commits by hand, 120 s session and rebalance', () => {
    expect(configOf('kafka')).to.deep.include({
      groupId: CITATION_VERIFY_CONSUMER_GROUP,
      manualCommit: true,
      sessionTimeout: 120_000,
      rebalanceTimeout: 120_000,
    });
  });

  it('Redis Streams: its own group, a claim idle of 120 s, one entry a read', () => {
    expect(configOf('redis')).to.deep.include({
      groupId: CITATION_VERIFY_CONSUMER_GROUP,
      claimMinIdleMs: 120_000,
      readCount: 1,
    });
  });

  it('PostgreSQL: its own durable group, not the notification group', () => {
    const config = configOf('postgres');
    expect(config).to.deep.include({ groupId: CITATION_VERIFY_CONSUMER_GROUP, clientId: CITATION_VERIFY_CONSUMER_GROUP });
    expect(config.ephemeral).to.not.equal(true);
  });

  it('the notification consumer keeps exactly its own PostgreSQL group, with nothing of the citation tuning', () => {
    process.env.MESSAGE_BROKER = 'postgres';
    const consumer = createNotificationMessageConsumer(appConfig, createMockLogger() as never);
    expect((consumer as unknown as { config: Record<string, unknown> }).config).to.deep.equal({
      clientId: 'notification-consumer',
      groupId: NOTIFICATION_CONSUMER_GROUP,
    });
  });

  it('Kafka: a handler that throws leaves its offset uncommitted, so the event comes again; one that returns commits', async () => {
    process.env.MESSAGE_BROKER = 'kafka';
    const connection = createCitationVerifyMessageConsumer(appConfig, createMockLogger() as never);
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
    let failures = 1;
    await connection.consume(async () => {
      if (failures-- > 0) throw new Error('the park was refused');
    });
    const eachMessage = kafkajs.run.firstCall.args[0].eachMessage;
    const event = JSON.stringify({ eventType: 'recordIndexed', payload: { orgId: 'o1', recordId: 'r1' } });
    const delivered = await runPartition(eachMessage, [event], { topic: 'entity-events' });
    expect(delivered, 'delivered again after the throw').to.deep.equal(['41', '41']);
    expect(committed).to.deep.equal(['42']);
  });
});
