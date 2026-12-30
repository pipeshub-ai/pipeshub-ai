/**
 * What the user service knows about custom sources after a restore from a backup, and beside an older release.
 *
 * The restored store can say that an organisation never had a custom source although the graph holds one. The command that closes the
 * sources after a restore (`python -m app.connectors.sources.custom_source.restore mark`) leaves a note in the configuration store, and
 * every "no" is taken back for it: not known, so a return asks the graph. The Node API does it before it answers anything, so the order
 * of that command and the schema upgrade does not matter; a note left while it runs is found by the hourly pass.
 */
import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import { getIdentityPort } from '../../../libs/repositories/identity';
import { getActivityRepository } from '../../../libs/repositories/activity';
import { getOrgRepository } from '../../../libs/repositories/org';
import { getUsedAddressRepository } from '../../../libs/repositories/used-address';
import { getUserRepository } from '../../../libs/repositories/user';
import {
  NO_CHANGE,
  NO_CIPHER,
  readConfig,
  updateConfig,
  type RawKv,
} from '../../../libs/secrets/updateConfig';
import { Logger } from '../../../libs/services/logger.service';
import { configPaths } from '../../configuration_manager/paths/paths';
import type { AppConfig } from '../../tokens_manager/config/config';
import { closeAfterReturn } from './account-return.service';
import {
  endFirstPass,
  noteLooked,
  settleChanges,
  takeAsked,
} from './older-changes.service';

export interface RestoreNote {
  /** New with every run of the command. */
  id: string;
  /** The `id` whose work is done. */
  done?: string;
}

async function eachOrg(
  job: string,
  step: (orgId: string) => Promise<void>,
): Promise<void> {
  const identity = getIdentityPort();
  for (
    let orgId = await identity.nextOrgId(null, true);
    orgId !== null;
    orgId = await identity.nextOrgId(orgId, true)
  ) {
    const org = orgId;
    await forEnumeratedOrg(org, job, () => step(org));
  }
}

/** Throws when the note cannot be read or its work cannot be finished: then nobody may be brought back yet. */
export async function forgetMarksAfterRestore(kv: RawKv): Promise<boolean> {
  const key = configPaths.customSourcesRestored;
  const { value: note } = await readConfig<RestoreNote>(kv, NO_CIPHER, key);
  if (!note || note.done === note.id) return false;
  await eachOrg('custom-source-marks-after-restore', (org) =>
    getOrgRepository().forgetNoCustomSource(org),
  );
  // Another run of the command meanwhile left another id: that one is done by the next pass.
  await updateConfig<RestoreNote>(kv, NO_CIPHER, key, (now) =>
    now?.id === note.id ? { ...now, done: note.id } : NO_CHANGE,
  );
  Logger.getInstance().info(
    'custom_source.marks_forgotten: after a restore, every return asks the graph again',
  );
  return true;
}

const ALL_ACCOUNTS_EVERY_MS = 60 * 60 * 1000;
/** A failed step is tried again after this, then after twice as long, up to the longest wait. */
const FIRST_WAIT_MS = 60 * 1000;
const LONGEST_WAIT_MS = {
  'restore note': ALL_ACCOUNTS_EVERY_MS,
  changes: 5 * 60 * 1000,
  accounts: ALL_ACCOUNTS_EVERY_MS,
};

type Step = keyof typeof LONGEST_WAIT_MS;

/**
 * What an older release left undone. Both parts are called once a minute, each kept from overlapping itself only; several processes may
 * do it at once.
 *
 * `changes`: what that release stored in the activity log (`settleChanges`), one look at an index when there is nothing. `accounts`, at
 * the start and every hour: all accounts (`UserRepository.settleOlderWrites`, `closeAfterReturn`), for what the log does not say, such as a
 * new address, and the note of a restore. The connectors service's hourly pass over open doors is a second protection. A step that fails
 * for one organisation keeps nothing else from being done, and only it is tried again.
 */
export class OlderReleaseRepair {
  private readonly failed = new Map<string, { wait: number; next: number }>();
  private allAccountsAt = 0;

  constructor(
    private readonly config: () => Promise<
      Pick<AppConfig, 'connectorBackend' | 'scopedJwtSecret'>
    >,
    private readonly restoreNote: () => Promise<unknown>,
  ) {}

  /** Returns how many changes it settled. */
  async changes(now = Date.now()): Promise<number> {
    const config = await this.config();
    let settled = 0;

    const activities = getActivityRepository();
    const look = async (org: string): Promise<void> => {
      settled += await this.attempt('changes', org, now, () =>
        settleChanges(config, org),
      );
      noteLooked(org);
    };
    // Mostly they wait for the same graph: one of them is tried every minute, and when it is done none waits any longer.
    const waiting = [...this.failed]
      .filter(([key, { next }]) => key.startsWith('changes ') && next > now)
      .sort(([, a], [, b]) => a.next - b.next);
    const first = waiting[0];
    if (first) {
      first[1].next = now;
      await look(first[0].slice('changes '.length));
      if (!this.failed.has(first[0]))
        for (const [, wait] of waiting) wait.next = now;
    }
    for (
      let next = await activities.nextOrgWithChanges(null);
      next !== null;
      next = await activities.nextOrgWithChanges(next)
    ) {
      for (const org of takeAsked()) await look(org);
      await look(next);
    }
    endFirstPass();
    return settled;
  }

  /** Returns how many accounts it settled. */
  async accounts(now = Date.now()): Promise<number> {
    const config = await this.config();
    const all = now >= this.allAccountsAt;
    let settled = 0;
    if (all || this.failed.has('restore note '))
      await this.attempt('restore note', '', now, async () => {
        await this.restoreNote();
        return 0;
      });
    // Until the note is read, "never had a custom source" may be wrong.
    const marksKnown = !this.failed.has('restore note ');
    const accounts = async (org: string): Promise<void> => {
      settled += await this.attempt('accounts', org, now, async () => {
        // What was not written reads as `to be looked up`, so nothing is open.
        await getUsedAddressRepository().noteErased(org);
        const written = await getUserRepository().settleOlderWrites(org);
        return written + (await closeAfterReturn(config, org, marksKnown));
      });
    };
    if (all) {
      await eachOrg('holds-of-an-older-release', accounts);
      this.allAccountsAt = now + ALL_ACCOUNTS_EVERY_MS;
    } else
      for (const key of [...this.failed.keys()])
        if (key.startsWith('accounts '))
          await accounts(key.slice('accounts '.length));
    return settled;
  }

  private async attempt(
    step: Step,
    orgId: string,
    now: number,
    work: () => Promise<number>,
  ): Promise<number> {
    const key = `${step} ${orgId}`;
    const before = this.failed.get(key);
    if (before && before.next > now) return 0;
    try {
      const done = orgId
        ? await forEnumeratedOrg(orgId, `older-release-${step}`, work)
        : await work();
      this.failed.delete(key);
      return done;
    } catch (error) {
      const wait = before
        ? Math.min(before.wait * 2, LONGEST_WAIT_MS[step])
        : FIRST_WAIT_MS;
      this.failed.set(key, { wait, next: now + wait });
      Logger.getInstance().error('user.older_release_not_settled', {
        step,
        orgId,
        againInSeconds: wait / 1000,
        error: error instanceof Error ? error.message : String(error),
      });
      return 0;
    }
  }
}
