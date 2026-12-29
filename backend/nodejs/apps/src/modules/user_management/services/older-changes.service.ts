/**
 * What an older release running beside this one changed about accounts (MongoDB). It writes no holds, but it stores an entry in the
 * activity log before it removes, switches off or brings back anybody. This release marks its own entries, so an entry without the
 * mark is a change nobody has looked at. Until the pass has, the account counts as on hold; the pass puts it on hold and closes the
 * graph for it, also when it is on again and nothing in the account shows that it was away.
 */
import type { AppConfig } from '../../tokens_manager/config/config';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { inEveryProcess } from '../../../libs/services/api-processes';
import {
  getActivityRepository,
  type AccountChange,
} from '../../../libs/repositories/activity';
import { getOrgRepository } from '../../../libs/repositories/org';
import { getUserRepository } from '../../../libs/repositories/user';
import type { ChangedAccount } from '../../../libs/repositories/user/push-hold';
import { CLOSE_BATCH, closeAccounts } from './account-return.service';

type Config = Pick<AppConfig, 'connectorBackend' | 'scopedJwtSecret'>;

/** A return whose entry is stored but whose account is still off this much later did not happen. */
export const RETURN_FAILED_AFTER_MS = 60 * 60 * 1000;

/** From the start of the server until its first pass has ended: the organisations that pass has looked at, and those that asked before. */
let firstPass: { looked: Set<string>; asked: Set<string> } | null = null;

export const startFirstPass = (): void => {
  firstPass = { looked: new Set(), asked: new Set() };
};

/**
 * Only the first API process of a container runs the pass, so it tells the others. It says so again after each later look, which is
 * what a process that started again hears.
 */
const tellPassEnded = inEveryProcess<null>(
  'first-pass-of-older-changes',
  () => {
    firstPass = null;
  },
);

export const endFirstPass = (): void => {
  tellPassEnded(null);
};

/** Also when it failed: what it could not settle stays on hold, account by account. */
export const noteLooked = (orgId: string): void => {
  firstPass?.looked.add(orgId);
};

/** The organisations somebody is waiting for: the pass looks at them next. */
export function takeAsked(): string[] {
  const asked = [...(firstPass?.asked ?? [])];
  firstPass?.asked.clear();
  return asked;
}

/** The first pass, while it has not looked at this organisation. */
const passAhead = (orgId: string): typeof firstPass =>
  firstPass?.looked.has(orgId) ? null : firstPass;

/**
 * In an organisation with a change nobody has looked at since the start, nobody is told who has an address and no hold is lifted. It
 * waits for its own look only: not for other organisations, and not at all without such a change.
 */
export async function requireChangesLooked(orgId: string): Promise<void> {
  if (!passAhead(orgId)) return;
  if (
    (await getActivityRepository().openChanges(orgId, null, 1)).length === 0
  ) {
    noteLooked(orgId);
    return;
  }
  // The pass may have looked at it, or ended, meanwhile.
  const pass = passAhead(orgId);
  if (!pass) return;
  pass.asked.add(orgId);
  throw new ServiceUnavailableError(
    'The accounts are still being checked. Try again in a moment.',
    { retryAfter: '5' },
  );
}

async function* pages(orgId: string): AsyncGenerator<AccountChange[]> {
  let after: string | null = null;
  for (;;) {
    const page: AccountChange[] = await getActivityRepository().openChanges(
      orgId,
      after,
      CLOSE_BATCH,
    );
    const last = page.at(-1);
    if (!last) return;
    yield page;
    after = last.id;
  }
}

/** The accounts with a change to look at. Ask before the accounts are read: an account that is not named then changes later. */
export async function changingAccounts(orgId: string): Promise<Set<string>> {
  const found = new Set<string>();
  for await (const page of pages(orgId))
    for (const { userId } of page) if (userId) found.add(userId);
  return found;
}

/** Marks the entries; one of an erased account goes instead, since its address and IP must not outlast the erase. */
async function settle(orgId: string, changes: AccountChange[]): Promise<void> {
  const ids = [
    ...new Set(changes.flatMap((c) => (c.userId ? [c.userId] : []))),
  ];
  const there = new Set(
    (ids.length === 0
      ? []
      : await getUserRepository().listFieldsByIds(ids, ['_id', 'orgId'])
    )
      .filter((account) => account.orgId === orgId)
      .map((account) => account._id),
  );
  const erased = (c: AccountChange): boolean =>
    c.userId !== undefined && !there.has(c.userId);
  const activities = getActivityRepository();
  await activities.deleteByIds(
    orgId,
    changes.filter(erased).map((c) => c.id),
  );
  await activities.noteChangesSettled(
    orgId,
    changes.filter((c) => !erased(c)).map((c) => c.id),
  );
}

/**
 * Before an organisation's first custom source: what was changed until now took nothing from a source and needs no hold. Only where it
 * is certain that there was none: where it is not known (a restore, or an organisation of an older release), the changes stay to be
 * looked at. The mark is read after the entries, so a change made beside the first source is never taken for an earlier one.
 */
export async function noteCustomSource(orgId: string): Promise<void> {
  const orgs = getOrgRepository();
  if ((await orgs.hadCustomSource(orgId)) === true) return;
  for await (const page of pages(orgId)) {
    if ((await orgs.hadCustomSource(orgId)) !== false) break;
    await settle(orgId, page);
  }
  await orgs.noteCustomSource(orgId);
}

/** Whether the change is dealt with, given what became of the account. */
function isSettled(
  change: AccountChange,
  state: ChangedAccount['state'],
  newest: boolean,
): boolean {
  if (state === 'changing') return false;
  // The entry of a return is stored before the account is on: it is looked at again once it is.
  return !(
    state === 'off' &&
    change.back &&
    newest &&
    Date.now() - change.at.getTime() < RETURN_FAILED_AFTER_MS
  );
}

/** Throws when the graph did not answer; the changes then stay to be looked at. Returns how many it settled. */
export async function settleChanges(
  config: Config,
  orgId: string,
): Promise<number> {
  const users = getUserRepository();
  let settled = 0;
  for await (const page of pages(orgId)) {
    // Read after the entries, as in `noteCustomSource`. Not known counts as had one.
    const had = (await getOrgRepository().hadCustomSource(orgId)) !== false;
    const newest = new Map(page.map((c) => [c.userId, c.id]));
    const ids = [...newest.keys()].filter((id) => id !== undefined);
    const accounts = new Map(
      (had ? await users.holdChanged(orgId, ids) : []).map((a) => [a.id, a]),
    );
    const due = [...accounts.values()].flatMap((a) =>
      a.state === 'on' && a.life ? [{ id: a.id, life: a.life }] : [],
    );
    if (due.length > 0) {
      await closeAccounts(config, orgId, due);
      if ((await users.noteClosedAfterReturn(orgId, due)) < due.length)
        throw new Error('an account changed while it was being closed');
    }
    const done = page.filter((change) =>
      isSettled(
        change,
        accounts.get(change.userId ?? '')?.state ?? 'gone',
        newest.get(change.userId) === change.id,
      ),
    );
    await settle(orgId, done);
    settled += done.length;
  }
  return settled;
}
