/**
 * NW-9: what every `WorkspaceRepository` and `WorkspaceKeyStore` must do,
 * run on the in-memory adapters (unit) and on Mongo (replica-set itest).
 */
import { expect } from 'chai';
import { WorkspaceError } from '../../../../src/modules/agent-harness/domain/workspace';
import {
  MergeRecord,
  StoredManifest,
  WorkspaceKeyStore,
  WorkspaceRepository,
  WorkspaceWriterStore,
  WriterLeaseRecord,
} from '../../../../src/modules/agent-harness/ports/workspace-store';
import { without } from './without';

/** Two organisations, in the shape every store takes. */
export const WS_ORG = '0000000000000000000000c1';
export const WS_OTHER_ORG = '0000000000000000000000c2';

export interface WorkspaceStoresUnderTest {
  repository: WorkspaceRepository;
  keys: WorkspaceKeyStore;
  writers: WorkspaceWriterStore;
  /**
   * Arms a one-shot hook: the next `eraseRetired` runs `work` after it has read the root as retired and before it
   * deletes, to force the interleaving a store without a row lock could lose. Absent: the store's erase and `work`
   * just run concurrently.
   */
  interleaveEraseCheck?: (work: () => Promise<void>) => void;
}

const record = (key: string, revision: number | null): MergeRecord => ({
  key,
  into: 'ws:s1',
  base: 1,
  theirs: 2,
  ours: 1,
  revision,
  status: 'partial',
});

const lease = (
  runId: string,
  expiresAt: number,
  workspaceId = 'ws:s1',
): WriterLeaseRecord => ({
  orgId: WS_ORG,
  sessionId: 's1',
  workspaceId,
  runId,
  expiresAt,
});

const SEALED = { v: 1, kid: 'k', kv: 1, iv: 'aXY=', tag: 'dGFn', ct: 'Y3Q=' };

export const storedManifest = (
  workspaceId: string,
  revision: number,
  orgId = WS_ORG,
): StoredManifest => ({
  orgId,
  workspaceId,
  revision,
  parentRevision: revision > 1 ? revision - 1 : null,
  contentHash: `sha256:${workspaceId}:${String(revision)}`,
  fileCount: 1,
  files: SEALED,
  reason: 'autosave',
  runId: 'run-1',
  createdAt: 1_000 + revision,
});

export async function workspaceCode(work: Promise<unknown>): Promise<string> {
  try {
    await work;
  } catch (error) {
    if (error instanceof WorkspaceError) return error.code;
    throw error;
  }
  throw new Error('expected a WorkspaceError');
}

export function describeWorkspaceStoresContract(
  label: string,
  make: () => Promise<WorkspaceStoresUnderTest>,
): void {
  describe(`NW-9 workspace stores contract (${label})`, () => {
    let stores: WorkspaceStoresUnderTest;

    beforeEach(async () => {
      stores = await make();
    });

    it("a fork records the root's ownership it was made under; a later move of the fork keeps it", async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1:fork:a', 1),
        expectedRevision: 0,
        forkOf: { workspaceId: 'ws:s1', revision: 0 },
        rootGeneration: 'gen-1',
      });
      await repository.append({
        manifest: storedManifest('ws:s1:fork:b', 1),
        expectedRevision: 0,
        forkOf: { workspaceId: 'ws:s1', revision: 0 },
        rootGeneration: null,
      });
      await repository.append({
        manifest: storedManifest('ws:s1:fork:a', 2),
        expectedRevision: 1,
      });
      expect(await repository.head(WS_ORG, 'ws:s1:fork:a')).to.deep.include({
        revision: 2,
        rootGeneration: 'gen-1',
      });
      expect(
        (await repository.head(WS_ORG, 'ws:s1:fork:b'))?.rootGeneration ?? null,
      ).to.equal(null);
    });

    it('appends revisions under a head CAS', async () => {
      const { repository } = stores;
      expect(await repository.head(WS_ORG, 'ws:s1')).to.equal(null);
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      await repository.append({
        manifest: storedManifest('ws:s1', 2),
        expectedRevision: 1,
      });
      const head = await repository.head(WS_ORG, 'ws:s1');
      expect(head).to.deep.include({
        revision: 2,
        forkOf: null,
        mergeBase: null,
      });
      expect(await repository.manifest(WS_ORG, 'ws:s1', 1)).to.deep.equal(
        storedManifest('ws:s1', 1),
      );
    });

    it('U3 WV-9: lists revisions newest first, bounded and paged, without their file lists', async () => {
      const { repository } = stores;
      for (let revision = 1; revision <= 5; revision += 1) {
        await repository.append({
          manifest: storedManifest('ws:s1', revision),
          expectedRevision: revision - 1,
        });
      }
      await repository.append({
        manifest: storedManifest('ws:s1', 1, WS_OTHER_ORG),
        expectedRevision: 0,
      });
      const first = await repository.revisions(WS_ORG, 'ws:s1', { limit: 3 });
      expect(first.map((m) => m.revision)).to.deep.equal([5, 4, 3]);
      const summary = without(storedManifest('ws:s1', 5), 'files');
      expect(first[0]).to.deep.equal(summary);
      expect(first[0]).not.to.have.property('files');
      const next = await repository.revisions(WS_ORG, 'ws:s1', {
        limit: 3,
        before: 3,
      });
      expect(next.map((m) => m.revision)).to.deep.equal([2, 1]);
      expect(
        await repository.revisions(WS_ORG, 'ws:other', { limit: 3 }),
      ).to.deep.equal([]);
    });

    it('a change of owner retires the session root: no move but a reopen, which clears it', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      expect(
        await repository.retireRoots(WS_ORG, ['s1', 's2'], 'u-admin', 5_000),
      ).to.equal(2);
      expect(await repository.head(WS_ORG, 'ws:s1')).to.deep.include({
        revision: 1,
        retired: true,
        principal: 'u-admin',
      });
      // A session with no workspace yet gets a retired head at 0 that no creator can take.
      expect(await repository.head(WS_ORG, 'ws:s2')).to.deep.include({
        revision: 0,
        retired: true,
        principal: 'u-admin',
      });
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s2', 1),
            expectedRevision: 0,
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s1', 2),
            expectedRevision: 1,
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      const retirement = (await repository.head(WS_ORG, 'ws:s2'))?.retirement;
      expect(retirement).to.be.a('string');
      expect((await repository.head(WS_ORG, 'ws:s1'))?.retirement).to.equal(
        retirement,
      );
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s2', 1),
            expectedRevision: 0,
            reopen: 'another-retirement',
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      await repository.append({
        manifest: storedManifest('ws:s2', 1),
        expectedRevision: 0,
        reopen: retirement!,
      });
      const reopened = await repository.head(WS_ORG, 'ws:s2');
      expect(reopened).to.deep.include({ revision: 1, principal: 'u-admin' });
      expect(reopened?.retired ?? false).to.equal(false);
      // The id stays once reopened: it names the root's current ownership, which a fork in its tree carries.
      expect(reopened?.retirement).to.equal(retirement);
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s2', 2),
            expectedRevision: 1,
            reopen: retirement!,
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      await repository.append({
        manifest: storedManifest('ws:s2', 2),
        expectedRevision: 1,
      });
      expect(await repository.head(WS_ORG, 'ws:s2')).to.deep.include({
        revision: 2,
        principal: 'u-admin',
      });
      expect(await repository.head(WS_OTHER_ORG, 'ws:s1')).to.equal(null);
    });

    it('a retired root never written reopens at 1, so a create that read 0 before the handover never lands', async () => {
      const { repository } = stores;
      await repository.retireRoots(WS_ORG, ['s3'], 'u-admin', 5_000);
      const erased = await repository.eraseRetired(WS_ORG, 's3');
      expect(erased).to.deep.include({ manifests: 0, heads: 0, writers: 0 });
      expect(erased.retirement).to.be.a('string');
      await repository.append({
        manifest: storedManifest('ws:s3', 1),
        expectedRevision: 0,
        reopen: erased.retirement!,
      });
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s3', 1),
            expectedRevision: 0,
          }),
        ),
        'a stale create from 0',
      ).to.equal('WORKSPACE_CONFLICT');
      await repository.append({
        manifest: storedManifest('ws:s3', 2),
        expectedRevision: 1,
      });
      expect(await repository.head(WS_ORG, 'ws:s3')).to.deep.include({
        revision: 2,
        principal: 'u-admin',
      });
    });

    it('a late retirement takes only an open root with no principal, never one a change of owner named', async () => {
      const { repository } = stores;
      expect(
        await repository.retireUnowned(WS_ORG, 's1', 'u-late', 5_000),
        'no root',
      ).to.equal(false);
      expect(await repository.head(WS_ORG, 'ws:s1')).to.equal(null);
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      expect(
        await repository.retireUnowned(WS_ORG, 's1', 'u-late', 5_000),
      ).to.equal(true);
      const late = await repository.head(WS_ORG, 'ws:s1');
      expect(late).to.deep.include({ retired: true, principal: 'u-late' });
      expect(late?.retirement).to.be.a('string');
      expect(
        await repository.retireUnowned(WS_ORG, 's1', 'u-other', 6_000),
        'already retired',
      ).to.equal(false);
      await repository.append({
        manifest: storedManifest('ws:s2', 1),
        expectedRevision: 0,
      });
      await repository.retireRoots(WS_ORG, ['s2'], 'u-next', 6_000);
      const named = await repository.eraseRetired(WS_ORG, 's2');
      await repository.append({
        manifest: storedManifest('ws:s2', 2),
        expectedRevision: 1,
        reopen: named.retirement!,
      });
      expect(
        await repository.retireUnowned(WS_ORG, 's2', 'u-late', 7_000),
        'open but named',
      ).to.equal(false);
      expect(await repository.head(WS_ORG, 'ws:s2')).to.deep.include({
        principal: 'u-next',
      });
      expect((await repository.head(WS_ORG, 'ws:s2'))?.retired).to.not.equal(
        true,
      );
    });

    it('a later change of owner gives the root a new retirement: a reopen of the erased one moves nothing', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      await repository.retireRoots(WS_ORG, ['s1'], 'u-admin', 5_000);
      const first = await repository.eraseRetired(WS_ORG, 's1');
      await repository.retireRoots(WS_ORG, ['s1'], 'u-next', 6_000);
      const head = await repository.head(WS_ORG, 'ws:s1');
      expect(head).to.deep.include({ retired: true, principal: 'u-next' });
      expect(head?.retirement).to.be.a('string');
      expect(head?.retirement).not.to.equal(first.retirement);
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s1', 2),
            expectedRevision: 1,
            reopen: first.retirement!,
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      expect((await repository.head(WS_ORG, 'ws:s1'))?.retired).to.equal(true);
      expect((await repository.eraseRetired(WS_ORG, 's1')).retirement).to.equal(
        head?.retirement,
      );
    });

    it('erasing a retired root drops its tree but every participant’s own, and keeps its head', async () => {
      const { repository, writers } = stores;
      const make = async (workspaceId: string, orgId = WS_ORG) => {
        await repository.append({
          manifest: storedManifest(workspaceId, 1, orgId),
          expectedRevision: 0,
        });
        await writers.acquire(
          { ...lease(`w-${workspaceId}`, 9_999, workspaceId), orgId },
          1,
        );
      };
      for (const id of [
        'ws:s1',
        'ws:s1:fork:c1',
        'ws:s1:skills:abc',
        'ws:s1:p:u2',
        'ws:s1:p:u2:fork:c2',
        'ws:s10',
      ]) {
        await make(id);
      }
      await make('ws:s1', WS_OTHER_ORG);
      expect(await repository.eraseRetired(WS_ORG, 's1')).to.deep.equal({
        manifests: 0,
        heads: 0,
        writers: 0,
        retirement: null,
      });
      await repository.retireRoots(WS_ORG, ['s1'], 'u-admin', 5_000);
      const retirement = (await repository.head(WS_ORG, 'ws:s1'))?.retirement;
      expect(await repository.eraseRetired(WS_ORG, 's1')).to.deep.equal({
        manifests: 3,
        heads: 2,
        writers: 3,
        retirement,
      });
      expect(await repository.eraseRetired(WS_ORG, 's1')).to.deep.equal({
        manifests: 0,
        heads: 0,
        writers: 0,
        retirement,
      });
      expect(await repository.head(WS_ORG, 'ws:s1')).to.deep.include({
        revision: 1,
        retired: true,
      });
      expect(await repository.manifest(WS_ORG, 'ws:s1', 1)).to.equal(null);
      for (const gone of ['ws:s1:fork:c1', 'ws:s1:skills:abc']) {
        expect(await repository.head(WS_ORG, gone)).to.equal(null);
        expect(await repository.manifest(WS_ORG, gone, 1)).to.equal(null);
      }
      for (const kept of ['ws:s1:p:u2', 'ws:s1:p:u2:fork:c2', 'ws:s10']) {
        expect((await repository.head(WS_ORG, kept))?.revision).to.equal(1);
        expect(await repository.manifest(WS_ORG, kept, 1)).not.to.equal(null);
        expect(
          (await writers.acquire(lease('other', 9_999, kept), 1)).acquired,
        ).to.equal(false);
      }
      expect(
        (await writers.acquire(lease('other', 9_999, 'ws:s1:fork:c1'), 1))
          .acquired,
      ).to.equal(true);
      expect(
        await repository.manifest(WS_OTHER_ORG, 'ws:s1', 1),
      ).not.to.equal(null);
    });

    it('an erase that overlaps the reopen and the new owner’s first writes never deletes them', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      await repository.retireRoots(WS_ORG, ['s1'], 'u-admin', 5_000);
      const retirement = (await repository.head(WS_ORG, 'ws:s1'))!.retirement!;
      const reopenAndWrite = async () => {
        await repository.append({
          manifest: storedManifest('ws:s1', 2),
          expectedRevision: 1,
          reopen: retirement,
        });
        await repository.append({
          manifest: storedManifest('ws:s1', 3),
          expectedRevision: 2,
        });
        await repository.append({
          manifest: storedManifest('ws:s1:fork:c9', 1),
          expectedRevision: 0,
        });
      };
      if (stores.interleaveEraseCheck === undefined) {
        await Promise.all([
          repository.eraseRetired(WS_ORG, 's1'),
          reopenAndWrite(),
        ]);
      } else {
        stores.interleaveEraseCheck(reopenAndWrite);
        await repository.eraseRetired(WS_ORG, 's1');
      }
      const head = await repository.head(WS_ORG, 'ws:s1');
      expect(head).to.deep.include({ revision: 3, principal: 'u-admin' });
      expect(head?.retired ?? false).to.equal(false);
      for (const [id, revision] of [
        ['ws:s1', 2],
        ['ws:s1', 3],
        ['ws:s1:fork:c9', 1],
      ] as const) {
        expect(
          await repository.manifest(WS_ORG, id, revision),
          `${id}@${String(revision)}`,
        ).not.to.equal(null);
      }
      expect(await repository.head(WS_ORG, 'ws:s1:fork:c9')).not.to.equal(
        null,
      );
    });

    it('a stale expected revision writes nothing', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s1', 1),
            expectedRevision: 0,
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s1', 3),
            expectedRevision: 2,
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      expect(await repository.manifest(WS_ORG, 'ws:s1', 3)).to.equal(null);
      expect((await repository.head(WS_ORG, 'ws:s1'))?.revision).to.equal(1);
    });

    it('records a fork’s origin and moves its merge base with the merge', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      await repository.append({
        manifest: storedManifest('ws:s1:c', 1),
        expectedRevision: 0,
        forkOf: { workspaceId: 'ws:s1', revision: 1 },
      });
      expect(await repository.head(WS_ORG, 'ws:s1:c')).to.deep.include({
        forkOf: { workspaceId: 'ws:s1', revision: 1 },
        mergeBase: 1,
      });
      await repository.append({
        manifest: storedManifest('ws:s1:c', 2),
        expectedRevision: 1,
      });
      await repository.append({
        manifest: storedManifest('ws:s1', 2),
        expectedRevision: 1,
        mergedFork: { workspaceId: 'ws:s1:c', mergeBase: 2 },
      });
      expect((await repository.head(WS_ORG, 'ws:s1:c'))?.mergeBase).to.equal(
        2,
      );
      await repository.setMergeBase(WS_ORG, 'ws:s1:c', 3);
      expect((await repository.head(WS_ORG, 'ws:s1:c'))?.mergeBase).to.equal(
        3,
      );
    });

    it('P6.4: a keyed merge is recorded on the fork with the merge base, revisions only', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      await repository.append({
        manifest: storedManifest('ws:s1:fork:c', 1),
        expectedRevision: 0,
        forkOf: { workspaceId: 'ws:s1', revision: 1 },
      });
      await repository.append({
        manifest: storedManifest('ws:s1:fork:c', 2),
        expectedRevision: 1,
      });
      await repository.append({
        manifest: storedManifest('ws:s1', 2),
        expectedRevision: 1,
        mergedFork: {
          workspaceId: 'ws:s1:fork:c',
          mergeBase: 2,
          record: record('child-c', 2),
        },
      });
      expect(await repository.head(WS_ORG, 'ws:s1:fork:c')).to.deep.include({
        mergeBase: 2,
        lastMerge: record('child-c', 2),
      });
      await repository.setMergeBase(
        WS_ORG,
        'ws:s1:fork:c',
        2,
        record('child-d', null),
      );
      expect(
        (await repository.head(WS_ORG, 'ws:s1:fork:c'))?.lastMerge,
      ).to.deep.equal(record('child-d', null));
      await repository.append({
        manifest: storedManifest('ws:s1:fork:c', 3),
        expectedRevision: 2,
      });
      expect(
        (await repository.head(WS_ORG, 'ws:s1:fork:c'))?.lastMerge,
      ).to.deep.equal(record('child-d', null));
      expect((await repository.head(WS_ORG, 'ws:s1'))?.lastMerge ?? null).to.equal(
        null,
      );
    });

    it('P6.4 NF-2: one live writer per workspace; the holder renews and releases', async () => {
      const { writers } = stores;
      expect(await writers.acquire(lease('run-a', 2_000), 1_000)).to.deep.equal({
        acquired: true,
        lease: lease('run-a', 2_000),
        renewed: false,
      });
      expect(await writers.acquire(lease('run-b', 2_500), 1_100)).to.deep.equal({
        acquired: false,
        holder: 'run-a',
      });
      expect(
        (await writers.acquire(lease('run-a', 3_000), 1_200)).acquired,
      ).to.equal(true);
      expect(await writers.acquire(lease('run-a', 3_000), 1_200)).to.deep.include({
        renewed: true,
      });
      expect(
        await writers.acquire(lease('run-b', 4_000, 'ws:s1:fork:x'), 1_300),
      ).to.deep.include({ acquired: true });
      expect(await writers.release(WS_ORG, 'ws:s1', 'run-b')).to.equal(false);
      expect(
        (await writers.acquire(lease('run-b', 4_000), 1_300)).acquired,
      ).to.equal(false);
      expect(await writers.release(WS_ORG, 'ws:s1', 'run-a')).to.equal(true);
      expect(await writers.acquire(lease('run-b', 4_000), 1_400)).to.deep.include({
        acquired: true,
        renewed: false,
      });
      expect(await writers.acquire(lease('run-a', 9_000), 4_000)).to.deep.include({
        acquired: true,
        renewed: false,
      });
      expect(
        await writers.acquire({ ...lease('run-z', 9_000), orgId: WS_OTHER_ORG }, 4_100),
      ).to.deep.include({ acquired: true });
    });

    it('a merge naming something that is not a fork moves nothing', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      expect(
        await workspaceCode(
          repository.append({
            manifest: storedManifest('ws:s1', 2),
            expectedRevision: 1,
            mergedFork: { workspaceId: 'ws:s1', mergeBase: 1 },
          }),
        ),
      ).to.equal('WORKSPACE_NOT_A_FORK');
      expect((await repository.head(WS_ORG, 'ws:s1'))?.revision).to.equal(1);
      expect(await repository.manifest(WS_ORG, 'ws:s1', 2)).to.equal(null);
      expect(
        await workspaceCode(repository.setMergeBase(WS_ORG, 'ws:s1', 1)),
      ).to.equal('WORKSPACE_NOT_A_FORK');
    });

    it('orgs do not see each other’s workspaces', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      expect(await repository.head(WS_OTHER_ORG, 'ws:s1')).to.equal(null);
      expect(await repository.manifest(WS_OTHER_ORG, 'ws:s1', 1)).to.equal(null);
      await repository.append({
        manifest: storedManifest('ws:s1', 1, WS_OTHER_ORG),
        expectedRevision: 0,
      });
    });

    it('keeps one key per session and a tombstone after a shred', async () => {
      const { keys } = stores;
      const record = {
        orgId: WS_ORG,
        sessionId: 's1',
        keyId: 'key-1',
        wrapped: SEALED,
        createdAt: 1,
        destroyedAt: null,
      };
      expect(await keys.get(WS_ORG, 's1')).to.equal(null);
      expect(await keys.insert(record)).to.equal(true);
      expect(await keys.insert({ ...record, keyId: 'key-2' })).to.equal(false);
      expect(await keys.get(WS_ORG, 's1')).to.deep.equal(record);
      expect(await keys.get(WS_OTHER_ORG, 's1')).to.equal(null);
      expect(await keys.destroy(WS_ORG, 's1', 5)).to.equal(true);
      expect(await keys.get(WS_ORG, 's1')).to.deep.include({
        keyId: 'key-1',
        wrapped: null,
        destroyedAt: 5,
      });
      expect(await keys.destroy(WS_ORG, 's1', 9)).to.equal(false);
      expect((await keys.get(WS_ORG, 's1'))?.destroyedAt).to.equal(5);
      expect(await keys.insert(record)).to.equal(false);
      expect(await keys.destroy(WS_ORG, 'never-keyed', 7)).to.equal(false);
      expect(
        await keys.insert({ ...record, sessionId: 'never-keyed' }),
      ).to.equal(false);
    });

    it('P6.4 NF-2: of concurrent acquirers of one workspace exactly one holds it', async () => {
      const { writers } = stores;
      for (const round of [1, 2, 3]) {
        const workspaceId = `ws:s1:round-${String(round)}`;
        const answers = await Promise.all(
          Array.from({ length: 8 }, (_, index) =>
            writers.acquire(
              {
                orgId: WS_ORG,
                sessionId: 's1',
                workspaceId,
                runId: `run-${String(index)}`,
                expiresAt: 10_000,
              },
              1_000,
            ),
          ),
        );
        const winners = answers.filter((answer) => answer.acquired);
        expect(winners, JSON.stringify(answers)).to.have.length(1);
        const holder = winners[0]!.acquired ? winners[0]!.lease.runId : '';
        for (const answer of answers) {
          if (!answer.acquired) expect(answer.holder).to.equal(holder);
        }
      }
      // An expired lease taken by two at once: still one winner.
      const expired = await Promise.all(
        ['run-x', 'run-y', 'run-z'].map((runId) =>
          writers.acquire(
            {
              orgId: WS_ORG,
              sessionId: 's1',
              workspaceId: 'ws:s1:round-1',
              runId,
              expiresAt: 30_000,
            },
            20_000,
          ),
        ),
      );
      expect(expired.filter((answer) => answer.acquired)).to.have.length(1);
    });

    it('NW-10: of concurrent commits on one base exactly one wins', async () => {
      const { repository } = stores;
      await repository.append({
        manifest: storedManifest('ws:s1', 1),
        expectedRevision: 0,
      });
      const outcomes = await Promise.all(
        Array.from({ length: 8 }, (_, index) =>
          workspaceCode(
            repository.append({
              manifest: {
                ...storedManifest('ws:s1', 2),
                runId: `run-${String(index)}`,
              },
              expectedRevision: 1,
            }),
          ).catch((error: unknown) => {
            if (error instanceof Error && error.message === 'expected a WorkspaceError') return 'ok';
            throw error;
          }),
        ),
      );
      expect(outcomes.filter((o) => o === 'ok')).to.have.length(1);
      expect(outcomes.filter((o) => o === 'WORKSPACE_CONFLICT')).to.have.length(7);
      expect(
        (await repository.revisions(WS_ORG, 'ws:s1', { limit: 10 })).map((m) => m.revision),
      ).to.deep.equal([2, 1]);
    });

    it('NW-10: concurrent first commits create one head', async () => {
      const { repository } = stores;
      const outcomes = await Promise.all(
        Array.from({ length: 6 }, () =>
          workspaceCode(
            repository.append({
              manifest: storedManifest('ws:s2', 1),
              expectedRevision: 0,
            }),
          ).catch(() => 'ok'),
        ),
      );
      expect(outcomes.filter((o) => o === 'ok')).to.have.length(1);
      expect((await repository.head(WS_ORG, 'ws:s2'))?.revision).to.equal(1);
    });
  });
}
