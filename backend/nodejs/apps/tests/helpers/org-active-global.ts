/**
 * Loaded through the mocha `require` list before any test file, like the other `*-global.ts` helpers.
 *
 * Every authenticated request asks the organisation store whether the caller's organisation is still live (a removed
 * organisation ends every session in it). Tests that run a request through the real authentication but have no
 * database would wait out the driver's ten-second buffer on that read, so by default the answer here is "live".
 * A test that cares gives the organisation store its own answer (`setOrgRepository`), as the session tests do.
 */
import { MongoOrgRepository } from '../../src/libs/repositories/org/mongo';
import { Org } from '../../src/modules/user_management/schema/org.schema';

const real = MongoOrgRepository.prototype.isActive;

// A test that stubs the organisation model's read (`Org.findOne`) is testing that read: it gets the real answer.
MongoOrgRepository.prototype.isActive = async function (this: MongoOrgRepository, orgId: string): Promise<boolean> {
  const read = Org.findOne as unknown as { isSinonProxy?: boolean };
  return read.isSinonProxy === true ? real.call(this, orgId) : true;
};

// A new session starts after whatever last ended the account's sessions, so every sign-in reads that too. Without a database
// and without a stub on that model the default answer is "nothing has"; both a stub and a connection get the real read.
import mongoose from 'mongoose';
import { MongoActivityRepository } from '../../src/libs/repositories/activity/mongo';
import { UserActivities } from '../../src/modules/auth/schema/userActivities.schema';

const realEnding = MongoActivityRepository.prototype.latestSessionEnding;
MongoActivityRepository.prototype.latestSessionEnding = async function (this: MongoActivityRepository, userId: string, orgId: string) {
  const read = UserActivities.findOne as unknown as { isSinonProxy?: boolean };
  if (read.isSinonProxy === true || mongoose.connection.readyState !== mongoose.ConnectionStates.disconnected) {
    return realEnding.call(this, userId, orgId);
  }
  return null;
};

// Sessions are timed by the document store's clock (`libs/utils/session-clock.ts`). Tests have no store, so by default that
// clock is this process's own; a test of the clock gives it a source of its own.
import { setSessionClockSource } from '../../src/libs/utils/session-clock';
setSessionClockSource(async () => Date.now());
