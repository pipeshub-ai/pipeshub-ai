import { casViaSet } from '../../../../helpers/mock-kv-store';
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import crypto from 'crypto';
import mongoose from 'mongoose';
import {
  ServiceAccountKindBackfillMigration,
  SERVICE_ACCOUNT_KIND_STATE_VERSION,
  ServiceAccountKindState,
} from '../../../../../src/modules/configuration_manager/services/migrations/service_account_kind_backfill.migration';
import { configPaths } from '../../../../../src/modules/configuration_manager/paths/paths';
import { EncryptionService } from '../../../../../src/libs/encryptor/encryptor';
import { setIdentityPort } from '../../../../../src/libs/repositories/identity';
import { setUserRepository } from '../../../../../src/libs/repositories/user';

const algorithm = 'aes-256-gcm';
const secretKey = crypto.randomBytes(32).toString('hex');

const makeLogger = () => ({
  info: sinon.stub(),
  error: sinon.stub(),
  debug: sinon.stub(),
  warn: sinon.stub(),
});

/** A plain state: this release reads it. */
const seal = (state: ServiceAccountKindState): string => JSON.stringify(state);

/** Read as an earlier release's connector service reads it: JSON-decode, then decrypt, so a rollback reads what we wrote. */
const unseal = (raw: string): ServiceAccountKindState =>
  JSON.parse(
    EncryptionService.getInstance(algorithm, secretKey).decrypt(
      JSON.parse(raw) as string,
    ),
  );

/** What an earlier release stored and this one still writes: the ciphertext, JSON-encoded. */
const legacySeal = (state: ServiceAccountKindState): string =>
  JSON.stringify(
    EncryptionService.getInstance(algorithm, secretKey).encrypt(
      JSON.stringify(state),
    ),
  );

const makeKvStore = (stored: string | null = null) => ({
  get: sinon
    .stub()
    .callsFake((path: string) =>
      Promise.resolve(
        path === configPaths.serviceAccountKindBackfill ? stored : null,
      ),
    ),
  set: sinon.stub().resolves(),
  compareAndSet: casViaSet(),
});

/** The live service accounts, by organisation, as the identity port and the user repository answer them. */
const stubAccountsByOrg = (byOrg: Record<string, unknown[]>) => {
  const orgs = Object.keys(byOrg).sort();
  setIdentityPort({
    nextOrgId: async (after: string | null) =>
      orgs.find((o) => after === null || o > after) ?? null,
  } as any);
  // The repository answers ids as strings.
  const listServiceAccounts = sinon
    .stub()
    .callsFake(async (orgId: string) =>
      (byOrg[orgId] ?? []).map((a: any) => ({ ...a, _id: String(a._id) })),
    );
  setUserRepository({ listServiceAccounts } as any);
  return listServiceAccounts;
};

/** One organisation's live service accounts. */
const stubCursor = (accounts: unknown[]) =>
  stubAccountsByOrg({ org1: accounts });

const run = (kvStore: any) =>
  new ServiceAccountKindBackfillMigration(
    makeLogger() as any,
    kvStore as any,
    algorithm,
    secretKey,
  ).run();

describe('ServiceAccountKindBackfillMigration', () => {
  const first = new mongoose.Types.ObjectId();
  const second = new mongoose.Types.ObjectId();
  const accounts = [{ _id: first }, { _id: second }];

  beforeEach(() => {
    (EncryptionService as any).instance = undefined;
  });

  afterEach(() => {
    sinon.restore();
    setIdentityPort();
    setUserRepository();
    (EncryptionService as any).instance = undefined;
  });

  it('stages the service accounts of every organisation, read through the user repository', async () => {
    const third = new mongoose.Types.ObjectId();
    const list = stubAccountsByOrg({
      orgA: [{ _id: first }],
      orgB: [{ _id: second, isDisabled: true }, { _id: third }],
    });
    const kvStore = makeKvStore();

    const result = await run(kvStore);

    expect(list.args.map((a) => a[0])).to.deep.equal(['orgA', 'orgB']);
    expect(result).to.include({
      accountsFound: 3,
      accountsStaged: 3,
      disabledStaged: 1,
      skipped: false,
    });
    const staged = unseal(kvStore.set.firstCall.args[1]);
    expect(staged.userIds).to.deep.equal([
      String(first),
      String(second),
      String(third),
    ]);
    expect(staged.disabledUserIds).to.deep.equal([String(second)]);
  });

  it('stages the id of every live service account', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore();

    const result = await run(kvStore);

    expect(result.accountsFound).to.equal(2);
    expect(result.accountsStaged).to.equal(2);
    expect(result.skipped).to.equal(false);
    expect(kvStore.set.calledOnce).to.equal(true);
    expect(kvStore.set.firstCall.args[0]).to.equal(
      configPaths.serviceAccountKindBackfill,
    );
  });

  it("asks the user repository for each organisation's live service accounts", async () => {
    const list = stubCursor(accounts);
    await run(makeKvStore());

    expect(list.args.map((a) => a[0])).to.deep.equal(['org1']);
  });

  it('writes the form an earlier release of the connector service reads back', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore();

    await run(kvStore);

    const state = unseal(kvStore.set.firstCall.args[1]);
    expect(state.version).to.equal(SERVICE_ACCOUNT_KIND_STATE_VERSION);
    expect(state.userIds).to.deep.equal([String(first), String(second)]);
    expect(state.stagedAt).to.be.a('number');
  });

  it('still reads a state an earlier release stored encrypted', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore(
      legacySeal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        done: true,
        userIds: [String(first), String(second)],
        disabledUserIds: [],
      }),
    );

    const result = await run(kvStore);

    expect(result.skipped).to.equal(true); // the legacy state was read: nothing new to stage
    expect(kvStore.set.called).to.equal(false);
  });

  it('never records the work as done itself', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore();

    await run(kvStore);

    expect(unseal(kvStore.set.firstCall.args[1]).done).to.equal(undefined);
  });

  it('writes nothing once the answer it reported done still holds', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore(
      seal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        done: true,
        userIds: [String(first), String(second)],
        disabledUserIds: [],
      }),
    );

    const result = await run(kvStore);

    expect(result.skipped).to.equal(true);
    expect(kvStore.set.called).to.equal(false);
  });

  it('reads its state as the bare ciphertext the store hands back now', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore(
      JSON.parse(
        legacySeal({
          version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
          done: true,
          userIds: [String(first), String(second)],
          disabledUserIds: [],
        }),
      ),
    );

    const result = await run(kvStore);

    expect(result.skipped).to.equal(true);
    expect(kvStore.set.called).to.equal(false);
  });

  it('stages again when an account appears after done', async () => {
    // `done` says the accounts staged then were marked, not that the answer
    // has not moved. A rolling upgrade can finish the backfill in a new pod
    // while an older one still drops the fields from the events it consumes.
    stubCursor(accounts);
    const kvStore = makeKvStore(
      seal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        done: true,
        userIds: [String(first)],
        disabledUserIds: [],
      }),
    );

    const result = await run(kvStore);

    expect(result.skipped).to.equal(false);
    const state = unseal(kvStore.set.firstCall.args[1]);
    expect(state.done).to.equal(undefined);
    expect(state.userIds).to.have.members([String(first), String(second)]);
    // The one already marked is named, so only the newcomer is written.
    expect(state.stampedUserIds).to.deep.equal([String(first)]);
  });

  it('stages again when an account is switched off after done', async () => {
    stubCursor([{ _id: first }, { _id: second, isDisabled: true }]);
    const kvStore = makeKvStore(
      seal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        done: true,
        userIds: [String(first), String(second)],
        disabledUserIds: [],
      }),
    );

    const result = await run(kvStore);

    expect(result.skipped).to.equal(false);
    const state = unseal(kvStore.set.firstCall.args[1]);
    expect(state.disabledUserIds).to.deep.equal([String(second)]);
    // Its answer changed, so it is not treated as already written.
    expect(state.stampedUserIds).to.deep.equal([String(first)]);
  });

  it('does not rewrite a staged list that still matches', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore(
      seal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        userIds: [String(second), String(first)],
        disabledUserIds: [],
      }),
    );

    const result = await run(kvStore);

    expect(result.accountsStaged).to.equal(0);
    expect(result.skipped).to.equal(true);
    expect(kvStore.set.called).to.equal(false);
  });

  it('stages again once an account has been added', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore(
      seal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        userIds: [String(first)],
      }),
    );

    const result = await run(kvStore);

    expect(result.accountsStaged).to.equal(2);
    expect(unseal(kvStore.set.firstCall.args[1]).userIds).to.have.members([
      String(first),
      String(second),
    ]);
  });

  it('stages anyway when the stored state cannot be read', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore('not something we wrote');

    const result = await run(kvStore);

    expect(result.accountsStaged).to.equal(2);
    expect(kvStore.set.calledOnce).to.equal(true);
  });

  it('names the accounts an administrator has switched off', async () => {
    // They emit no event of their own, so the staged list is the only way the
    // connector service learns about them.
    stubCursor([{ _id: first }, { _id: second, isDisabled: true }]);
    const kvStore = makeKvStore();

    const result = await run(kvStore);

    expect(result.disabledStaged).to.equal(1);
    const state = unseal(kvStore.set.firstCall.args[1]);
    expect(state.userIds).to.deep.equal([String(first), String(second)]);
    expect(state.disabledUserIds).to.deep.equal([String(second)]);
  });

  it('stages an empty disabled list when none are switched off', async () => {
    stubCursor(accounts);
    const kvStore = makeKvStore();

    await run(kvStore);

    expect(unseal(kvStore.set.firstCall.args[1]).disabledUserIds).to.deep.equal(
      [],
    );
  });

  it('stages again when an account has since been switched off', async () => {
    stubCursor([{ _id: first }, { _id: second, isDisabled: true }]);
    const kvStore = makeKvStore(
      seal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        userIds: [String(first), String(second)],
        disabledUserIds: [],
      }),
    );

    const result = await run(kvStore);

    expect(result.skipped).to.equal(false);
    expect(unseal(kvStore.set.firstCall.args[1]).disabledUserIds).to.deep.equal(
      [String(second)],
    );
  });

  it('stages an explicit empty list when there are no service accounts', async () => {
    // Otherwise the connector service cannot tell "none to mark" from "not
    // written yet", and waits for a list that is never coming.
    stubCursor([]);
    const kvStore = makeKvStore();

    const result = await run(kvStore);

    expect(result.accountsFound).to.equal(0);
    expect(kvStore.set.calledOnce).to.equal(true);
    expect(unseal(kvStore.set.firstCall.args[1]).userIds).to.deep.equal([]);
  });

  it('does not restage an empty list it has already written', async () => {
    stubCursor([]);
    const kvStore = makeKvStore(
      seal({
        version: SERVICE_ACCOUNT_KIND_STATE_VERSION,
        userIds: [],
        disabledUserIds: [],
      }),
    );

    const result = await run(kvStore);

    expect(result.skipped).to.equal(true);
    expect(kvStore.set.called).to.equal(false);
  });

  it('stages nothing rather than half a list when there are too many', async () => {
    const tooMany = Array.from({ length: 10_001 }, () => ({
      _id: new mongoose.Types.ObjectId(),
    }));
    stubCursor(tooMany);
    const kvStore = makeKvStore();

    const result = await run(kvStore);

    expect(result.accountsStaged).to.equal(0);
    expect(kvStore.set.called).to.equal(false);
  });
});
