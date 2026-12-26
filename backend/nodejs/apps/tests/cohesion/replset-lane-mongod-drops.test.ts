import { expect } from 'chai';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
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

  describe('waiting for the dropped tables to close', () => {
    // The wait as the script has it, from its first read to its verdict, run with a stand-in mongod and sleep.
    const wait = afterMocha.slice(afterMocha.indexOf('pending=-1'), afterMocha.indexOf('# Failed suites are reported'));

    /** Runs the wait with `answers` as the successive counts mongod reports; returns its exit status and sleeps. */
    const runWait = (answers: number[]): { status: number; sleeps: number } => {
      const dir = mkdtempSync(join(tmpdir(), 'replset-wait-'));
      try {
        writeFileSync(join(dir, 'answers'), `${answers.join('\n')}\n`);
        const script = [
          'set -euo pipefail',
          `dir='${dir}'`,
          'mongosh_admin() { local n; n=$(cat "$dir/reads" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$dir/reads"; sed -n "${n}p" "$dir/answers"; }',
          'sleep() { echo x >> "$dir/sleeps"; }',
          wait,
          'exit 0',
        ].join('\n');
        let status = 0;
        try {
          execFileSync('bash', ['-c', script], { stdio: 'pipe' });
        } catch (error) {
          status = (error as { status: number }).status;
        }
        let sleeps = 0;
        try {
          sleeps = readFileSync(join(dir, 'sleeps'), 'utf8').trim().split('\n').length;
        } catch {
          sleeps = 0;
        }
        return { status, sleeps };
      } finally {
        rmSync(dir, { recursive: true, force: true });
      }
    };

    it('passes at once when the count is already low', () => {
      expect(runWait([10])).to.deep.equal({ status: 0, sleeps: 0 });
    });

    it('reads the count again after the last wait, and passes when it fell during it', () => {
      expect(runWait([...Array(24).fill(900), 10])).to.deep.equal({ status: 0, sleeps: 24 });
    });

    it('fails after two minutes when the count stays high', () => {
      expect(runWait(Array(25).fill(900))).to.deep.equal({ status: 1, sleeps: 24 });
    });
  });
});
