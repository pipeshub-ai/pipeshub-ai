import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import { CRAWLING_WORKER_DRAIN_DELAY_SECONDS } from '../../../../src/modules/crawling_manager/services/crawling_queue';

const services = join(__dirname, '../../../../src/modules/crawling_manager/services');

describe('crawling BullMQ workers: idle drainDelay wiring', () => {
  it('spaces empty polls at 30 s, the stalled-job interval', () => {
    expect(CRAWLING_WORKER_DRAIN_DELAY_SECONDS).to.equal(30);
  });

  for (const file of ['crawling_worker.ts', 'connector_schedule_sweep.ts']) {
    it(`${file} gives its Worker the shared drainDelay`, () => {
      const src = readFileSync(join(services, file), 'utf8');
      expect(src).to.match(/drainDelay:\s*CRAWLING_WORKER_DRAIN_DELAY_SECONDS/);
    });
  }
});
