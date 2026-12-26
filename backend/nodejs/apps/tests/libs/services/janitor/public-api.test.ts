import { expect } from 'chai';
import * as janitor from '../../../../src/libs/services/janitor';
import * as state from '../../../../src/libs/services/janitor/state';
import * as lease from '../../../../src/libs/services/janitor/lease';
import * as settings from '../../../../src/libs/services/janitor/settings';
import * as runner from '../../../../src/libs/services/janitor/runner';
import * as registry from '../../../../src/libs/services/janitor/registry';
import * as orgs from '../../../../src/libs/services/janitor/orgs';
import * as status from '../../../../src/libs/services/janitor/status';

// Later tasks import the janitor from its index only: each name it promises must be the module's own export.
describe('janitor public API', () => {
  const promised: Array<[string, Record<string, unknown>]> = [
    ['AttemptLedger', state],
    ['STATE_PREFIX', state],
    ['loadState', state],
    ['saveState', state],
    ['stateFromStored', state],
    ['stateKey', state],
    ['LEASE_TTL_MS', lease],
    ['kvLeaseFactory', lease],
    ['leaseKey', lease],
    ['nullLease', lease],
    ['readJanitorRetention', settings],
    ['readRetention', settings],
    ['setJanitorRetentionReader', settings],
    ['JanitorRunner', runner],
    ['Outcome', runner],
    ['janitorDisabled', runner],
    ['retentionEnvOverrides', runner],
    ['taskIntervalMs', runner],
    ['buildJanitorTasks', registry],
    ['ossJanitorTasks', registry],
    ['registeredJanitorTaskNames', registry],
    ['forEachOrg', orgs],
    ['readJanitorStatus', status],
  ];

  for (const [name, source] of promised) {
    it(`exports ${name} from its module`, () => {
      const exported = (janitor as Record<string, unknown>)[name];
      expect(exported, name).to.not.equal(undefined);
      expect(exported).to.equal(source[name]);
    });
  }

  it('keys the state and the lease of a task under its own directory', () => {
    expect(janitor.stateKey('someTask')).to.equal(`${janitor.STATE_PREFIX}someTask/state`);
    expect(janitor.leaseKey('someTask')).to.equal(`${janitor.STATE_PREFIX}someTask/lease`);
  });
});
