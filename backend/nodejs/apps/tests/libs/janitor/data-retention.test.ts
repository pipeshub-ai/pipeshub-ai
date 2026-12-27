import { expect } from 'chai';
import {
  DATA_RETENTION_BOUNDS,
  DATA_RETENTION_DEFAULTS,
  DAY_MS,
  HOUR_MS,
  JANITOR_TASK_NAME,
  overrideEnvName,
  registerAgeKey,
  resolveDataRetention,
  resolveDataRetentionForDisplay,
  retentionMs,
  taskSwitches,
  upperSnake,
} from '../../../src/libs/janitor/data-retention';

describe('dataRetention settings', () => {
  it('fills every key with its default when nothing is stored', () => {
    const r = resolveDataRetention(undefined, {});
    expect(retentionMs(r, 'userActivitiesDays')).to.equal(180 * DAY_MS);
    expect(retentionMs(r, 'abandonedUploadHours')).to.equal(24 * HOUR_MS);
    expect(r.counts.fileVersionsKeep).to.equal(10);
    expect(r.tasks).to.deep.equal({});
  });

  it('clamps a stored value to its bounds and reads anything else as the default', () => {
    const r = resolveDataRetention(
      { userActivitiesDays: 1, mailLogDays: 99999, docstoreChangesDays: 'abc', softDeleteGraceDays: true, feedbackAttachmentDays: 1.5 },
      {},
    );
    expect(retentionMs(r, 'userActivitiesDays')).to.equal(31 * DAY_MS);
    expect(retentionMs(r, 'mailLogDays')).to.equal(3650 * DAY_MS);
    expect(retentionMs(r, 'docstoreChangesDays')).to.equal(14 * DAY_MS);
    expect(retentionMs(r, 'softDeleteGraceDays')).to.equal(30 * DAY_MS);
    expect(retentionMs(r, 'feedbackAttachmentDays')).to.equal(90 * DAY_MS);
  });

  it('takes DATA_RETENTION_<KEY>_SECONDS over the stored value and the floor', () => {
    expect(overrideEnvName('userActivitiesDays')).to.equal('DATA_RETENTION_USER_ACTIVITIES_SECONDS');
    expect(overrideEnvName('tempDirMaxAgeHours')).to.equal('DATA_RETENTION_TEMP_DIR_MAX_AGE_SECONDS');
    const r = resolveDataRetention({ userActivitiesDays: 200 }, { DATA_RETENTION_USER_ACTIVITIES_SECONDS: '5' });
    expect(retentionMs(r, 'userActivitiesDays')).to.equal(5000);
  });

  it('throws for a key nobody declared, and resolves a registered extra key from the stored value', () => {
    const r = resolveDataRetention({ janitorTestExtraDays: 50 }, {});
    expect(() => retentionMs(r, 'nope')).to.throw(/nope/);
    registerAgeKey('janitorTestExtraDays', { default: 40, low: 30, high: 60 });
    expect(retentionMs(r, 'janitorTestExtraDays')).to.equal(50 * DAY_MS);
    expect(retentionMs(resolveDataRetention({ janitorTestExtraDays: 1 }, {}), 'janitorTestExtraDays')).to.equal(30 * DAY_MS);
    expect(() => registerAgeKey('mailLogDays', { default: 1, low: 1, high: 2 })).to.throw();
  });

  it('task switches: the task default, then the stored switch, then JANITOR_<TASK>_DRY_RUN', () => {
    const defaults = { enabled: true, dryRun: true };
    expect(taskSwitches(resolveDataRetention({}, {}), 'userActivities', defaults)).to.deep.equal(defaults);
    const stored = resolveDataRetention({ tasks: { userActivities: { dryRun: false, enabled: false } } }, {});
    expect(taskSwitches(stored, 'userActivities', defaults)).to.deep.equal({ enabled: false, dryRun: false });
    const forced = resolveDataRetention({ tasks: { userActivities: { dryRun: false } } }, { JANITOR_USER_ACTIVITIES_DRY_RUN: 'true' });
    expect(taskSwitches(forced, 'userActivities', defaults).dryRun).to.equal(true);
  });

  it('task names are camelCase', () => {
    expect(upperSnake('ttlSweep')).to.equal('TTL_SWEEP');
    for (const ok of ['heartbeat', 'ttlSweep', 'userActivities2']) expect(JANITOR_TASK_NAME.test(ok)).to.equal(true);
    for (const bad of ['Heartbeat', 'a', 'ttl_sweep', 'ttl-sweep', '9lives', 'x'.repeat(65)])
      expect(JANITOR_TASK_NAME.test(bad)).to.equal(false);
  });

  it('display keeps stored values with defaults filled in, ignores env overrides and passes unknown keys through', () => {
    const shown = resolveDataRetentionForDisplay({ userActivitiesDays: 200, aiUsageLedgerDays: 400, tasks: { heartbeat: { dryRun: true } } });
    expect(shown.userActivitiesDays).to.equal(200);
    expect(shown.mailLogDays).to.equal(DATA_RETENTION_DEFAULTS.mailLogDays);
    expect(shown.aiUsageLedgerDays).to.equal(400);
    expect(shown.tasks).to.deep.equal({ heartbeat: { dryRun: true } });
  });

  it('every default lies within its bounds', () => {
    for (const [key, value] of Object.entries(DATA_RETENTION_DEFAULTS)) {
      const [low, high] = DATA_RETENTION_BOUNDS[key as keyof typeof DATA_RETENTION_DEFAULTS];
      expect(value, key).to.be.within(low, high);
    }
  });
});
