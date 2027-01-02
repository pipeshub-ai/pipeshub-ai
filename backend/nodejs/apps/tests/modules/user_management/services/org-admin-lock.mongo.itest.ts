/**
 * The organization admin lock on MongoDB, as a replica set and as a single server.
 * Needs MONGO_IT_URI (rs0); `test:itest` exits without it.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { forOrg } from '../../../../src/libs/context/orgContext';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { createUnitOfWork } from '../../../../src/libs/repositories/doc-store';
import { getUserRepository } from '../../../../src/libs/repositories/user';
import { underOrgAdminLock } from '../../../../src/modules/user_management/services/org-admin-lock';
import { ServiceUnavailableError } from '../../../../src/libs/errors/http.errors';
import { orgAdminLockContract } from './org-admin-lock.contract';

const URI = process.env.MONGO_IT_URI;

(URI ? describe : describe.skip)(
  'organization admin lock on MongoDB',
  function () {
    this.timeout(120_000);
    before(async () => {
      await mongoose.connect(URI as string, {
        dbName: `org_admin_lock_test_${Date.now()}`,
      });
      await Org.init();
    });
    after(async () => {
      await mongoose.connection.dropDatabase();
      await mongoose.disconnect();
    });
    const organization = async (): Promise<string> => {
      const _id = new mongoose.Types.ObjectId();
      await Org.collection.insertOne({
        _id,
        slug: String(_id),
        isDeleted: false,
      });
      return String(_id);
    };
    const inOrg = <T>(orgId: string, fn: () => Promise<T>): Promise<T> =>
      Promise.resolve(forOrg(orgId, 'it', fn));

    it('refuses the transaction while a server without transactions holds the lease', async () => {
      const orgId = await organization();
      let ran = false;
      const attempt = (): Promise<unknown> =>
        underOrgAdminLock([orgId], true, async () => {
          ran = true;
        });
      await inOrg(orgId, () =>
        underOrgAdminLock([orgId], false, async () => {
          const refused = await attempt().then(
            () => undefined,
            (error: unknown) => error,
          );
          expect(refused).to.be.instanceOf(ServiceUnavailableError);
          expect(ran).to.equal(false);
        }),
      );
      await inOrg(orgId, attempt);
      expect(ran).to.equal(true);
    });

    /** Whether the lease is taken while a transaction on the same organization is still open. */
    const leaseTakenBeforeCommit = async (): Promise<boolean> => {
      const orgId = await organization();
      const users = getUserRepository();
      let inside!: () => void;
      let commit!: () => void;
      const isInside = new Promise<void>((resolve) => (inside = resolve));
      const mayCommit = new Promise<void>((resolve) => (commit = resolve));
      // The body runs after the transaction has looked at the lease and before it commits.
      const transaction = inOrg(orgId, () =>
        underOrgAdminLock([orgId], true, async () => {
          inside();
          await mayCommit;
        }),
      );
      await isInside;
      let taken = false;
      const lease = inOrg(orgId, () =>
        users.withAdminLease(orgId, async () => {
          taken = true;
        }),
      );
      await new Promise((resolve) => setTimeout(resolve, 1_500));
      const early = taken;
      commit();
      await Promise.all([transaction, lease]);
      expect(taken).to.equal(true);
      return early;
    };

    it('holds back a lease taken while the transaction is open', async () => {
      expect(await leaseTakenBeforeCommit()).to.equal(false);
    });

    it('could not without its write on the organization (the test can see the fault)', async () => {
      const update = Org.updateOne.bind(Org);
      // Only the lock's own write is left out; it still reads the lease, and the lease is still released.
      const write = sinon
        .stub(Org, 'updateOne')
        .callsFake(((...args: Parameters<typeof update>) =>
          (args[1] as { $inc?: unknown }).$inc
            ? Promise.resolve({})
            : update(...args)) as never);
      try {
        expect(await leaseTakenBeforeCommit()).to.equal(true);
      } finally {
        write.restore();
      }
    });

    it('refuses the single lock too while the lease is held', async () => {
      const orgId = await organization();
      const users = getUserRepository();
      await inOrg(orgId, () =>
        users.withAdminLease(orgId, async () => {
          const refused = await createUnitOfWork(true)
            .run((tx) => users.lockOrgAdminChanges(orgId, tx))
            .then(
              () => undefined,
              (error: unknown) => error,
            );
          expect(refused).to.be.instanceOf(ServiceUnavailableError);
        }),
      );
    });

    it('says the lock is lost once the server has ended the transaction that holds it', async () => {
      const orgId = await organization();
      const admin = mongoose.connection.db!.admin();
      await inOrg(orgId, () =>
        underOrgAdminLock([orgId], true, async (held) => {
          // Several at once, as a renewal beside the question before a write.
          expect(
            await Promise.all([1, 2, 3].map(() => held.confirm())),
          ).to.deep.equal([true, true, true]);
          const open = await admin.command({
            currentOp: 1,
            'transaction.parameters.txnNumber': { $exists: true },
          });
          const ids = (open.inprog as { lsid?: { id: unknown } }[]).flatMap(
            (op) => (op.lsid ? [{ id: op.lsid.id }] : []),
          );
          expect(ids).to.not.be.empty;
          await admin.command({ killSessions: ids });
          expect(await held.confirm()).to.equal(false);
        }),
      );
    });

    describe('a replica set', () => {
      orgAdminLockContract({ organization, inOrg, rsAvailable: true });
    });
    describe('a single server', () => {
      orgAdminLockContract({ organization, inOrg, rsAvailable: false });
    });
  },
);
