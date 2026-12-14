import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { createMockLogger } from '../../helpers/mock-logger';
import * as runtimeBoot from '../../../src/libs/db/runtime-boot';
import { BasePgQueueConsumerConnection } from '../../../src/libs/services/pg-queue.service';

class TestConsumer extends BasePgQueueConsumerConnection {}

function recordQueries(): string[] {
  const seen: string[] = [];
  const tx = {
    query: sinon.stub().callsFake(async (sql: string) => {
      seen.push(sql);
      return { rows: [], rowCount: 0 };
    }),
  };
  sinon.stub(runtimeBoot, 'ensurePgRuntime').returns({
    withUow: (_opts: unknown, fn: (t: unknown) => Promise<unknown>) => fn(tx),
  } as unknown as ReturnType<typeof runtimeBoot.ensurePgRuntime>);
  return seen;
}

function consumer(ephemeral: boolean): {
  heartbeat: () => Promise<void>;
} {
  const c = new TestConsumer(
    { groupId: 'g', ephemeral } as never,
    createMockLogger() as never,
  );
  (c as unknown as { topics: string[] }).topics = ['t'];
  return c as unknown as { heartbeat: () => Promise<void> };
}

describe('PostgreSQL queue consumer: group refresh', () => {
  afterEach(() => sinon.restore());

  it('a durable group is refreshed on the sweep beat, whatever its kind', async () => {
    const seen = recordQueries();
    await consumer(false).heartbeat();
    const touch = seen.find((s) => s.includes('pipeshub:queue.touch'));
    expect(touch).to.be.a('string');
    expect(touch).to.not.match(/ephemeral/);
  });

  it('an idle durable group touches the database only on the sweep beat', async () => {
    const seen = recordQueries();
    const c = consumer(false);
    await c.heartbeat();
    const after = seen.length;
    await c.heartbeat();
    expect(seen.length).to.equal(after);
  });

  it('an ephemeral group is refreshed on every beat', async () => {
    const seen = recordQueries();
    const c = consumer(true);
    await c.heartbeat();
    await c.heartbeat();
    expect(
      seen.filter((s) => s.includes('pipeshub:queue.touch')),
    ).to.have.length(2);
  });
});
