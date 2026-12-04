import { Logger } from '../../../../libs/services/logger.service';
import { KeyValueStoreService } from '../../../../libs/services/keyValueStore.service';
import { EncryptionService } from '../../../../libs/encryptor/encryptor';
import { storedCiphertext } from '../../../../libs/vault/versioned-secret-documents';
import { configPaths } from '../../paths/paths';
import { forEnumeratedOrg } from '../../../../libs/context/orgContext';
import { getIdentityPort } from '../../../../libs/repositories/identity';
import { getUserRepository } from '../../../../libs/repositories/user';

/**
 * Upper bound on one staged document. The store holds it as a single value,
 * so the whole list has to fit in one write — 10,000 ids is a few hundred
 * kilobytes once encrypted, comfortably inside etcd's default 1.5 MB limit,
 * and far beyond any plausible number of machine identities. Past it nothing
 * is staged at all, so the backfill stays visibly unfinished instead of
 * silently writing half a list.
 */
const MAX_STAGED_ACCOUNTS = 10_000;

export const SERVICE_ACCOUNT_KIND_STATE_VERSION = 1;

/**
 * The shared document at `configPaths.serviceAccountKindBackfill`. Written
 * here with the ids to stamp, and overwritten by the connector service with
 * `done` once it has stamped them.
 */
export interface ServiceAccountKindState {
  version: number;
  /** Set by the connector service, never here. See the class comment. */
  done?: boolean;
  /** The `userId` of every live service account, awaiting its `kind`. */
  userIds?: string[];
  /**
   * The subset of those that an administrator has switched off. Only the
   * subset, because absence of the flag already reads as not disabled — and
   * an account disabled before this shipped emits no event of its own, so
   * without this it would stay usable on the graph for good.
   */
  disabledUserIds?: string[];
  /**
   * Ids the graph already holds the right answer for. Written by whichever
   * side last knew — the connector service after an unfinished pass, or here
   * when only part of the answer has moved — so the next pass writes the
   * difference rather than every account again.
   */
  stampedUserIds?: string[];
  stagedAt?: number;
}

export interface ServiceAccountKindBackfillResult {
  accountsFound: number;
  accountsStaged: number;
  disabledStaged: number;
  skipped: boolean;
}

/**
 * Tells the permission graph which of its user nodes are service accounts.
 *
 * `kind` is new on the graph's user node. Nodes written before it existed do
 * not carry it, and the services that read the graph cannot work it out for
 * themselves — they have no access to this collection, and deriving it from
 * the reserved address would be a second copy of a rule that lives here.
 *
 * So this hands the list over rather than doing the write: it stages the
 * `userId` of every live service account in the shared store, and the
 * connector service stamps `kind` on those nodes once its schema is in place
 * (`app/migrations/service_account_kind_migration.py`). That service writes
 * `done` back to the same key, and until it does, this stages again on every
 * boot.
 *
 * Handing it over is what makes the flag honest. An earlier version
 * republished `userAdded` for each account and recorded itself finished once
 * the events were queued. During a rolling upgrade the previous replica still
 * owns the `entity-events` partition, and its handler drops a field it has
 * never heard of: it would consume those events, commit the offsets, and the
 * flag would stop every later boot from trying again. Only the process that
 * writes `kind` knows whether `kind` was written, so only it records that.
 *
 * Replaying `userAdded` was wrong for a second reason. That event means "this
 * user exists", and its handler acts accordingly — it forces `isActive`, remakes
 * the organization edge, adopts external collaborators, ensures a knowledge
 * base and adds the account to the All team. A list of ids asks for none of
 * that; the connector service sets `kind` and nothing else, so an account
 * deleted between the read here and the write there stays deleted.
 *
 * Deleted accounts are left out: their nodes are inactive and nothing reads
 * them.
 */
export class ServiceAccountKindBackfillMigration {
  constructor(
    private readonly logger: Logger,
    private readonly kvStore: KeyValueStoreService,
    /**
     * The connector service's ConfigurationService encrypts every key outside
     * an exact-match exclusion list, and `/migrations/...` keys are not on it.
     * These must match its SECRET_KEY-derived key for it to read what we stage.
     * Same contract as `ChatKbFiltersMigration`, in the other direction.
     */
    private readonly encryptionAlgorithm: string,
    private readonly encryptionSecretKey: string,
  ) {}

  async run(): Promise<ServiceAccountKindBackfillResult> {
    const state = await this.readState();

    // Read even when the last pass reported done. `done` says the accounts
    // staged then were marked, not that the answer has not moved since: a
    // rolling upgrade can finish this backfill in a new pod while an older
    // one still owns the `entity-events` partition and drops the fields it
    // has never heard of, so an account created or switched off in that
    // window gets no usable event and nothing else would ever correct it.
    const userIds: string[] = [];
    const disabledUserIds: string[] = [];
    // Through the repositories, one organisation at a time, so the accounts are read from the document store in use.
    const identity = getIdentityPort();
    const users = getUserRepository();
    for (
      let orgId = await identity.nextOrgId(null, false);
      orgId !== null;
      orgId = await identity.nextOrgId(orgId, false)
    ) {
      const org = orgId;
      const accounts = await forEnumeratedOrg(
        org,
        'service-account-kind-backfill',
        () => users.listServiceAccounts(org),
      );
      for (const account of accounts) {
        userIds.push(String(account._id));
        if (account.isDisabled === true)
          disabledUserIds.push(String(account._id));
      }
      if (userIds.length > MAX_STAGED_ACCOUNTS) {
        this.logger.error(
          'More service accounts than one staged document can hold; nothing staged',
          { limit: MAX_STAGED_ACCOUNTS },
        );
        return {
          accountsFound: userIds.length,
          accountsStaged: 0,
          disabledStaged: 0,
          skipped: false,
        };
      }
    }

    // An empty list is staged too, rather than nothing. The connector service
    // cannot otherwise tell "this deployment has no service accounts" from
    // "the list has not been written yet", and would wait for a list that is
    // never coming.
    //
    // Staging the same answer again would only churn the key and its cache
    // invalidation, whether the connector service has answered yet or not.
    if (
      this.sameList(state?.userIds, userIds) &&
      this.sameList(state?.disabledUserIds, disabledUserIds)
    ) {
      return {
        accountsFound: userIds.length,
        accountsStaged: 0,
        disabledStaged: 0,
        skipped: true,
      };
    }

    // What the graph already holds the right answer for, so the connector
    // service writes only the difference rather than every account again.
    // After a clean pass that is everything it was given; after an unfinished
    // one it is what that pass managed.
    const settled = new Set(
      (state?.done === true ? state.userIds : state?.stampedUserIds) ?? [],
    );
    const wasDisabled = new Set(state?.disabledUserIds ?? []);
    const isDisabledNow = new Set(disabledUserIds);
    const stampedUserIds = userIds.filter(
      (id) => settled.has(id) && wasDisabled.has(id) === isDisabledNow.has(id),
    );

    await this.writeState({
      version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
      userIds,
      disabledUserIds,
      stampedUserIds,
      stagedAt: Date.now(),
    });

    return {
      accountsFound: userIds.length,
      accountsStaged: userIds.length,
      disabledStaged: disabledUserIds.length,
      skipped: false,
    };
  }

  private sameList(stored: string[] | undefined, found: string[]): boolean {
    if (stored?.length !== found.length) return false;
    const have = new Set(stored);
    return found.every((id) => have.has(id));
  }

  private async readState(): Promise<ServiceAccountKindState | null> {
    try {
      const raw = await this.kvStore.get<string>(
        configPaths.serviceAccountKindBackfill,
      );
      if (raw === null || raw === '') return null;
      // the bare ciphertext as the store hands it back, or a quoted one an older reader returned as stored
      const ciphertext = storedCiphertext(raw);
      const plaintext = EncryptionService.getInstance(
        this.encryptionAlgorithm,
        this.encryptionSecretKey,
      ).decrypt(ciphertext);
      return JSON.parse(plaintext) as ServiceAccountKindState;
    } catch (error) {
      // Not being able to read the state is a reason to stage again, not a
      // reason to stop: the connector service's write is an idempotent stamp.
      this.logger.warn('Could not read the service-account kind state', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
      return null;
    }
  }

  private async writeState(state: ServiceAccountKindState): Promise<void> {
    const ciphertext = EncryptionService.getInstance(
      this.encryptionAlgorithm,
      this.encryptionSecretKey,
    ).encrypt(JSON.stringify(state));
    // The connector service's store JSON-decodes whatever it reads before
    // decrypting it, so the ciphertext goes in quoted, as it writes its own.
    await this.kvStore.set<string>(
      configPaths.serviceAccountKindBackfill,
      JSON.stringify(ciphertext),
    );
  }
}
