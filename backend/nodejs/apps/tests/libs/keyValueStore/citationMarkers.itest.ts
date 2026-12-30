/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { Logger } from '../../../src/libs/services/logger.service';
import type { JanitorContext } from '../../../src/libs/services/janitor/types';
import { CITATION_BACKFILL_DONE_PREFIX } from '../../../src/libs/utils/citation-parked-keys';
import { createCitationBackfillTask } from '../../../src/modules/enterprise_search/services/citation-backfill';
import {
  configureCitationTriggers,
  KeyValueParkedRecords,
  resetCitationTriggers,
} from '../../../src/modules/enterprise_search/services/citation-verification-triggers';
import { connectStore, forgetProcessSingletons } from './wrongKeyRestart.sweep';

/**
 * The citation markers through the real configuration store and its serializer, over a real Redis (KV_IT_REDIS_HOST/PORT,
 * 127.0.0.1:6389). Run with `npm run test:kv-cas`; it fails, not skips, without Redis.
 */
describe('citation markers in the real key-value store', function () {
  this.timeout(120000);
  const env = { ...process.env };
  const ORGS = ['a'.repeat(24), 'b'.repeat(24)];
  let kv: KeyValueStoreService;

  before(async () => {
    process.env.KV_STORE_TYPE = 'redis';
    process.env.REDIS_HOST = process.env.KV_IT_REDIS_HOST ?? '127.0.0.1';
    process.env.REDIS_PORT = process.env.KV_IT_REDIS_PORT ?? '6389';
    process.env.REDIS_KV_PREFIX = `citation-markers-it:${Date.now()}:`;
    process.env.SECRET_KEY =
      process.env.SECRET_KEY ?? 'citation-markers-it-key';
    await forgetProcessSingletons();
    kv = await connectStore();
  });
  after(async () => {
    resetCitationTriggers();
    await forgetProcessSingletons();
    process.env = env;
  });

  it('the backfill marks each organization done, reaches the next one, and reads neither again', async () => {
    configureCitationTriggers({
      verifier: { verify: async () => [] },
      locator: { locateBlocks: async () => [] },
      harnessOn: async () => true,
      memoryOn: async () => true,
    });
    const read: string[] = [];
    const task = createCitationBackfillTask(kv, {
      listOrgIds: async () => ORGS,
      repo: () => ({
        citationsAfter: async (orgId: string) => {
          read.push(orgId);
          return [];
        },
        fillCitationBlocks: async () => 0,
      }),
      available: () => true,
    });
    const pass = async (): Promise<void> => {
      let cursor: Record<string, unknown> = {};
      for (let i = 0; i < 10; i++) {
        const result = await task.runBatch({
          cursor,
          now: new Date(1_800_000_000_000),
          task: { enabled: true, dryRun: false },
          attempts: {
            blocked: () => false,
            fail: () => undefined,
            succeed: () => undefined,
          } as never,
          settings: {} as never,
          logger: Logger.getInstance({ service: 'test' }),
        } as JanitorContext);
        if (!result.more) return;
        cursor = result.cursor ?? {};
      }
    };

    await pass();
    expect(read).to.deep.equal(ORGS);
    for (const org of ORGS) {
      expect(
        await kv.get<string>(`${CITATION_BACKFILL_DONE_PREFIX}${org}`),
      ).to.equal('1800000000000');
    }
    await pass();
    expect(read, 'a finished organization is not read again').to.deep.equal(
      ORGS,
    );
  });

  it('a record is parked, retried and unparked for each organization on its own', async () => {
    const parking = new KeyValueParkedRecords(kv);
    for (const org of ORGS) await parking.park(org, 'r1');
    for (const org of ORGS) {
      const [record] = await parking.parked(org, 10);
      expect(record?.recordId).to.equal('r1');
      await parking.attempted(org, record!);
    }
    const [first] = await parking.parked(ORGS[0]!, 10);
    await parking.unpark(ORGS[0]!, first!);
    expect(await parking.parked(ORGS[0]!, 10)).to.deep.equal([]);
    expect(
      (await parking.parked(ORGS[1]!, 10)).map((r) => r.recordId),
    ).to.deep.equal(['r1']);
  });
});
