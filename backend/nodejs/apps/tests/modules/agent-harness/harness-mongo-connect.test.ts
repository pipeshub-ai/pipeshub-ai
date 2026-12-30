/**
 * A MongoDB that cannot be reached fails a harness suite's connect hook with the driver's own error, within a
 * bound: the replica-set lane's mongod was killed for memory and every later suite looked for it until its
 * hook's hang guard, so the lane ended at its timeout with no error printed. No store needed.
 */
import { expect } from 'chai';
import mongoose from 'mongoose';
import {
  HARNESS_SERVER_SELECTION_TIMEOUT_MS,
  harnessConnectOptions,
} from './support/harness-mongo';

describe('harness itest connect options', function () {
  it('bound the server selection, well under the connect hook guard (300 s)', () => {
    const options = harnessConnectOptions('db');
    expect(options.serverSelectionTimeoutMS).to.equal(HARNESS_SERVER_SELECTION_TIMEOUT_MS);
    expect(HARNESS_SERVER_SELECTION_TIMEOUT_MS).to.be.within(1_000, 60_000);
  });

  it('fail an unreachable server with its error inside the bound', async function () {
    // The bound: past the selection timeout plus a margin, mocha fails this test as a hang, long before the hook's
    // 300 s guard would.
    this.timeout(HARNESS_SERVER_SELECTION_TIMEOUT_MS + 10_000);
    const connection = mongoose.createConnection();
    let failure: Error | undefined;
    try {
      // Nothing listens on port 1.
      await connection.openUri('mongodb://127.0.0.1:1/?directConnection=true', harnessConnectOptions('db'));
    } catch (error) {
      failure = error as Error;
    } finally {
      await connection.close().catch(() => undefined);
    }
    expect(failure, 'the connect must fail').to.be.instanceOf(Error);
    expect(failure!.name).to.equal('MongooseServerSelectionError');
    expect(failure!.message).to.match(/ECONNREFUSED|127\.0\.0\.1:1/);
  });
});
