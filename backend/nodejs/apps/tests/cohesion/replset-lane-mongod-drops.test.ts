import { expect } from 'chai';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

/**
 * The replica-set lane runs every `*.mongo.itest.ts` suite in one mocha process against one mongod held to 2 GiB.
 * Each suite builds a database (~130 collections, ~480 indexes) and drops it; MongoDB keeps a dropped table open
 * until its drop is older than the snapshot history window (300 s by default). Some 25000 open tables later mongod
 * was killed for memory, every later suite's connect failed, and the lane ran to its timeout with no error printed.
 */
const SCRIPT = readFileSync(
  join(__dirname, '../../../../../deployment/docker-compose/tests/agent_harness_replset_test.sh'),
  'utf8',
);
const beforeMocha = SCRIPT.slice(0, SCRIPT.indexOf('npx mocha'));
const afterMocha = SCRIPT.slice(SCRIPT.indexOf('npx mocha'));

describe('the replica-set lane keeps mongod alive through the itest suites', () => {
  it('shortens the snapshot history window before the suites start, and reads it back', () => {
    expect(beforeMocha).to.match(/setParameter: 1, minSnapshotHistoryWindowInSeconds: \d{1,2}\}/);
    expect(beforeMocha).to.match(/getParameter: 1, minSnapshotHistoryWindowInSeconds: 1/);
  });

  it('gives mongod more than the base file\'s 2 GiB, which the suites\' churn came within 0.25 GiB of', () => {
    expect(beforeMocha).to.match(/export MONGO_MEMORY_LIMIT="\$\{MONGO_MEMORY_LIMIT:-[4-9]G\}"/);
  });

  it('keeps mocha\'s own exit status through the checks, so a failed suite and a dead mongod are both reported', () => {
    expect(afterMocha).to.include('mocha_status=$?');
    expect(afterMocha).to.include('exit "${mocha_status}"');
  });

  it('fails the lane, with the reason, when mongod was restarted during the suites', () => {
    expect(afterMocha).to.include('restarts={{.RestartCount}}');
    expect(afterMocha).to.match(/did not stay up through the suites/);
  });

  it('finds a mongod that is dead and not restarted, and says how it ended', () => {
    expect(afterMocha).to.include('ps --all --quiet mongodb');
    expect(afterMocha).to.include('.State.OOMKilled');
    expect(afterMocha).to.include('.State.ExitCode');
    expect(afterMocha).to.match(/\.State\.Status/);
  });

  it('fails the lane when dropped tables pile up open behind the suites', () => {
    expect(afterMocha).to.include('storageEngine.dropPendingIdents');
  });
});
