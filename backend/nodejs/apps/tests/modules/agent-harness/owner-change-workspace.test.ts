/**
 * When a deleted person's shared conversation moves to an admin, the session's
 * workspace (`ws:{sessionId}`) does not move with it. It is retired in the
 * handover's transaction, so no run and no person reaches what the previous
 * owner's runs wrote there; the user erasure job then deletes the tree's
 * manifests, fork and skill heads and write leases (the sealed objects and
 * the session key stay) and reopens it, empty, to the admin. Access is cut by
 * the retirement, never by the delete: one that fails or has not run yet
 * leaves the files out of reach.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { setProjectRepository } from '../../../src/libs/repositories/project';
import { setUserRepository } from '../../../src/libs/repositories/user';
import { passOnConversations, PrincipalDeletionService } from '../../../src/modules/user_management/services/principal-deletion.service';
import {
  InMemoryWorkspaceKeyStore,
  InMemoryWorkspaceRepository,
  InMemoryWorkspaceWriterStore,
} from '../../../src/modules/agent-harness/adapters/in-memory-workspace-store';
import { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { SessionWorkspaceKeys } from '../../../src/modules/agent-harness/application/session-workspace-keys';
import { WorkspaceService } from '../../../src/modules/agent-harness/application/workspace-service';
import { AttemptClaims } from '../../../src/modules/agent-harness/domain/authority';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { ERROR_CODES } from '../../../src/modules/agent-harness/contracts/generated/ext/pipeshub/errors';
import {
  childForkId,
  WORKSPACE_OWNER_CHANGING_MESSAGE,
  WorkspaceError,
  WorkspaceFileEntry,
} from '../../../src/modules/agent-harness/domain/workspace';
import { dataKeyRing } from './support/data-protection';
import { workspaceCode } from './support/workspace-repository-contract';

const ORG = 'org-1';
const ROOT = 'ws:s1';
const EXPORT = 'exports/records.jsonl';
const COLLABORATORS = 'ws:s1:p:u2';

const file = (path: string, text: string): WorkspaceFileEntry => ({
  path,
  objectId: `obj-${text}`,
  contentHash: `hmac-sha256:${text}`,
  sizeBytes: text.length,
  mimeType: 'text/plain',
});

const run = (
  runId: string,
  actorId: string,
  sessionRole: 'owner' | 'collaborator',
): HarnessRun =>
  ({
    runId,
    orgId: ORG,
    sessionId: 's1',
    actorId,
    sessionRole,
    status: 'running',
    workerId: 'worker-1',
    attemptId: `attempt-${runId}`,
    fence: 1,
  }) as HarnessRun;

const claims = (r: HarnessRun): AttemptClaims => ({
  orgId: r.orgId,
  runId: r.runId,
  attemptId: r.attemptId ?? '',
  fence: r.fence,
  workerId: r.workerId ?? '',
});

describe("a conversation's workspace when its owner changes", () => {
  const previous = run('run-previous', 'u1', 'owner');
  const collaborator = run('run-collab', 'u2', 'collaborator');
  const admin = run('run-admin', 'u9', 'owner');
  const asAdmin = { orgId: ORG, sessionId: 's1', actorId: 'u9' };
  let repository: InMemoryWorkspaceRepository;
  let service: WorkspaceService;
  let lines: Array<[string, Record<string, unknown>]>;
  let writers: InMemoryWorkspaceWriterStore;

  beforeEach(async () => {
    lines = [];
    const at = (message: string, meta: Record<string, unknown> = {}) => {
      lines.push([message, meta]);
    };
    const logger: HarnessLogger = { debug: at, info: at, warn: at, error: at };
    const ring = dataKeyRing();
    const runs = new Map<string, HarnessRun>();
    for (const r of [previous, collaborator, admin]) runs.set(r.runId, r);
    writers = new InMemoryWorkspaceWriterStore();
    repository = new InMemoryWorkspaceRepository(writers);
    service = new WorkspaceService({
      runs: { get: async (_orgId, runId) => runs.get(runId) ?? null },
      repository,
      cipher: ring.cipher,
      keys: new SessionWorkspaceKeys({
        store: new InMemoryWorkspaceKeyStore(),
        cipher: ring.cipher,
        logger,
        now: () => 42,
      }),
      writers,
      logger,
      now: () => 1_000,
    });
    await service.commit(claims(previous), ROOT, {
      baseRevision: 0,
      reason: 'autosave',
      changes: { upserts: [file(EXPORT, 'u1-export')], deletes: [] },
    });
    await service.fork(claims(previous), ROOT, {
      atRevision: 1,
      forkId: childForkId('s1', 'c1'),
    });
    await service.commit(claims(collaborator), COLLABORATORS, {
      baseRevision: 0,
      reason: 'autosave',
      changes: { upserts: [file('mine.txt', 'u2')], deletes: [] },
    });
  });

  const handOver = () => repository.retireRoots(ORG, ['s1'], 'u9', 5_000);

  it('an account whose removal handed nothing over: its purge closes the workspace to the next owner too', async () => {
    sinon.stub(process, 'env').value({ ...process.env, REPLICA_SET_AVAILABLE: 'true', DOC_STORE: 'mongo' });
    setConversationRepository({
      listOwnedForHandover: async () => [{ sessionId: 's1', shared: false, projectId: 'p1' }],
      transferOwners: async () => ['s1'],
    } as never);
    setProjectRepository({
      getLive: async () => ({ _id: 'p1', orgId: ORG, userId: 'u9', visibility: 'private', members: [{ principalType: 'user', principalId: 'u2', role: 'viewer' }] }),
    } as never);
    setUserRepository({ getAny: async () => ({ isDeleted: false }) } as never);
    try {
      expect((await service.sessionFiles(asAdmin)).files, 'what there is to keep from them').to.have.length(1);
      const jobs = { now: async () => 5_000, requestUser: async () => undefined };
      await passOnConversations(
        ORG,
        'u1',
        () => new PrincipalDeletionService(jobs as never, {} as never, (work) => work({} as never), repository as never),
      );
      expect((await service.sessionFiles(asAdmin)).files).to.deep.equal([]);
      expect(await workspaceCode(service.revision(claims(admin), ROOT, 1))).to.equal('WORKSPACE_OWNER_CHANGING');
    } finally {
      sinon.restore();
      setConversationRepository();
      setProjectRepository();
      setUserRepository();
    }
  });

  it("the new owner's runs and views never reach the previous owner's files, before any erase", async () => {
    await handOver();
    for (const id of [ROOT, childForkId('s1', 'c1')]) {
      expect(await workspaceCode(service.head(claims(admin), id)), id).to.equal(
        'WORKSPACE_OWNER_CHANGING',
      );
      expect(
        await workspaceCode(service.revision(claims(admin), id, 1)),
        id,
      ).to.equal('WORKSPACE_OWNER_CHANGING');
    }
    expect(
      await workspaceCode(
        service.commit(claims(admin), ROOT, {
          baseRevision: 1,
          reason: 'autosave',
          changes: { upserts: [file('a.txt', 'a')], deletes: [] },
        }),
      ),
    ).to.equal('WORKSPACE_OWNER_CHANGING');
    expect((await service.sessionFiles(asAdmin)).files).to.deep.equal([]);
    expect(
      await workspaceCode(service.sessionFiles(asAdmin, 1)),
    ).to.equal('WORKSPACE_REVISION_NOT_FOUND');
    expect(await service.versions(asAdmin, { limit: 10 })).to.deep.equal({
      workspaceId: ROOT,
      head: 0,
      versions: [],
    });
    expect(await service.lastTurn(asAdmin)).to.equal(null);
    expect(
      await service.forkSession(
        { orgId: ORG, fromSessionId: 's1', toSessionId: 's2', actorId: 'u9' },
        async () => async (entry) => entry,
        (revision) => service.sessionFiles(asAdmin, revision),
      ),
    ).to.equal(null);
    expect(
      await workspaceCode(
        service.restore({
          ...asAdmin,
          revision: 1,
          baseRevision: 1,
          idempotencyKey: 'k',
        }),
      ),
    ).to.equal('WORKSPACE_REVISION_NOT_FOUND');
    expect(
      await workspaceCode(
        service.upload({
          ...asAdmin,
          baseRevision: 1,
          idempotencyKey: 'k',
          files: [file('b.txt', 'b')],
        }),
      ),
    ).to.equal('WORKSPACE_OWNER_CHANGING');
    const refused = lines.filter(([message]) => message === 'workspace.refused');
    expect(refused[0]?.[1]).to.include({ reason: 'retired', sessionId: 's1' });
    expect(JSON.stringify(refused)).to.not.contain(EXPORT);
  });

  it("a new owner whose runs work in their own workspace sees that one, never the previous owner's, before and after the erase", async () => {
    const inOwn = { ...asAdmin, own: 'u9' };
    await handOver();
    const { revision } = await service.upload({
      ...inOwn,
      baseRevision: 0,
      idempotencyKey: 'k',
      files: [file('b.txt', 'b')],
    });
    for (const stage of ['before the erase', 'after it']) {
      const seen = await service.sessionFiles(inOwn);
      expect([seen.workspaceId, seen.revision, seen.files.map((f) => f.path)], stage).to.deep.equal([
        `${ROOT}:p:u9`,
        revision,
        ['b.txt'],
      ]);
      expect((await service.versions(inOwn, { limit: 10 })).versions, stage).to.have.length(1);
      expect((await service.sessionFiles(asAdmin)).files, stage).to.deep.equal([]);
      await service.reopenRetired(ORG, 's1', 'u9');
    }
  });

  it('while the workspace is being set up, the new owner is told to try again, not that they belong to someone else', async () => {
    await handOver();
    const refusal = async (pending: Promise<unknown>) =>
      pending.then(
        () => null,
        (error: unknown) =>
          error instanceof WorkspaceError
            ? { code: error.code, message: error.message }
            : null,
      );
    const preparing = {
      code: 'WORKSPACE_OWNER_CHANGING',
      message: WORKSPACE_OWNER_CHANGING_MESSAGE,
    };
    expect(await refusal(service.head(claims(admin), ROOT))).to.deep.equal(
      preparing,
    );
    expect(
      await refusal(
        service.upload({
          ...asAdmin,
          baseRevision: 1,
          idempotencyKey: 'k',
          files: [file('b.txt', 'b')],
        }),
      ),
    ).to.deep.equal(preparing);
    expect(ERROR_CODES.WORKSPACE_OWNER_CHANGING).to.include({
      retryable: true,
    });
    expect(ERROR_CODES.WORKSPACE_OWNER_CHANGING.nextAction.kind).to.equal(
      'wait_then_retry',
    );
  });

  it("the previous owner's runs still at work lose the workspace too", async () => {
    await handOver();
    expect(await workspaceCode(service.head(claims(previous), ROOT))).to.equal(
      'WORKSPACE_FORBIDDEN',
    );
  });

  it('a failed erase leaves the files out of reach, and a retry deletes their manifests and heads and reopens the workspace empty', async () => {
    await handOver();
    const erase = repository.eraseRetired.bind(repository);
    repository.eraseRetired = async () => {
      throw new Error('store down');
    };
    expect(
      await service.reopenRetired(ORG, 's1', 'u9').catch((error: Error) => error.message),
    ).to.equal('store down');
    expect(await workspaceCode(service.head(claims(admin), ROOT))).to.equal(
      'WORKSPACE_OWNER_CHANGING',
    );
    repository.eraseRetired = erase;

    expect(await service.reopenRetired(ORG, 's1', 'u9')).to.deep.equal({
      manifests: 2,
      workspaces: 1,
      writers: 0,
      reopened: true,
    });
    const head = await service.head(claims(admin), ROOT);
    expect(head).to.include({ revision: 2 });
    expect(head.files).to.deep.equal([]);
    expect(await repository.manifest(ORG, ROOT, 1)).to.equal(null);
    expect(await repository.head(ORG, childForkId('s1', 'c1'))).to.equal(null);
    expect((await service.sessionFiles(asAdmin)).files).to.deep.equal([]);
    expect((await service.versions(asAdmin, { limit: 10 })).versions).to.deep.equal([
      {
        revision: 2,
        parentRevision: 1,
        reason: 'rollback',
        createdAt: 1_000,
        fileCount: 0,
        contentHash: head.contentHash,
        restoredByUser: false,
      },
    ]);
    expect(await service.lastTurn(asAdmin)).to.equal(null);
    const committed = await service.commit(claims(admin), ROOT, {
      baseRevision: 2,
      reason: 'autosave',
      changes: { upserts: [file('a.txt', 'a')], deletes: [] },
    });
    expect(committed.files.map((entry) => entry.path)).to.deep.equal(['a.txt']);
    expect(await workspaceCode(service.head(claims(previous), ROOT))).to.equal(
      'WORKSPACE_FORBIDDEN',
    );
    expect(
      (await service.head(claims(collaborator), COLLABORATORS)).files.map(
        (entry) => entry.path,
      ),
    ).to.deep.equal(['mine.txt']);
    expect(
      lines.find(([message]) => message === 'workspace.root_reopened')?.[1],
    ).to.include({ orgId: ORG, sessionId: 's1', revision: 2, manifests: 2 });

    expect(await service.reopenRetired(ORG, 's1', 'u9')).to.deep.equal({
      manifests: 0,
      workspaces: 0,
      writers: 0,
      reopened: false,
    });
    expect((await service.head(claims(admin), ROOT)).revision).to.equal(3);
  });

  it('a conversation that had no workspace yet reopens empty at 1, so a write that read 0 before the handover never lands', async () => {
    await repository.retireRoots(ORG, ['s3'], 'u9', 5_000);
    const adminIn3 = { ...admin, runId: 'run-admin-3', sessionId: 's3' };
    const previousIn3 = { ...previous, runId: 'run-prev-3', sessionId: 's3' };
    const runs = new Map([adminIn3, previousIn3].map((r) => [r.runId, r]));
    const original = (service as unknown as { runs: { get: unknown } }).runs;
    (service as unknown as { runs: unknown }).runs = {
      get: async (_orgId: string, runId: string) => runs.get(runId) ?? null,
    };
    try {
      expect(
        await workspaceCode(
          service.commit(claims(previousIn3), 'ws:s3', {
            baseRevision: 0,
            reason: 'autosave',
            changes: { upserts: [file('late.txt', 'late')], deletes: [] },
          }),
        ),
      ).to.equal('WORKSPACE_FORBIDDEN');
      expect((await service.reopenRetired(ORG, 's3', 'u9')).reopened).to.equal(true);
      const opened = await service.head(claims(adminIn3), 'ws:s3');
      expect(opened).to.include({ revision: 1 });
      expect(opened.files).to.deep.equal([]);
      // What a write that read the head before the handover carries: it loses, whoever sends it.
      expect(
        await workspaceCode(
          service.commit(claims(adminIn3), 'ws:s3', {
            baseRevision: 0,
            reason: 'autosave',
            changes: { upserts: [file('late.txt', 'late')], deletes: [] },
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      const first = await service.commit(claims(adminIn3), 'ws:s3', {
        baseRevision: 1,
        reason: 'autosave',
        changes: { upserts: [file('a.txt', 'a')], deletes: [] },
      });
      expect(first.revision).to.equal(2);
      expect(first.files.map((entry) => entry.path)).to.deep.equal(['a.txt']);
      expect(
        await workspaceCode(service.head(claims(previousIn3), 'ws:s3')),
      ).to.equal('WORKSPACE_FORBIDDEN');
    } finally {
      (service as unknown as { runs: unknown }).runs = original;
    }
  });

  describe('a write admitted at revision 0 before the handover, resumed after the reopen', () => {
    const asPreviousIn3 = { orgId: ORG, sessionId: 's3', actorId: 'u1' };
    const previousIn3 = { ...previous, runId: 'run-prev-3', sessionId: 's3' };
    const adminIn3 = { ...admin, runId: 'run-admin-3', sessionId: 's3' };
    const handOverAndReopen = async () => {
      await repository.retireRoots(ORG, ['s3'], 'u9', 5_000);
      expect((await service.reopenRetired(ORG, 's3', 'u9')).reopened).to.equal(true);
    };
    const freshAdminWrite = async () => {
      const first = await service.commit(claims(adminIn3), 'ws:s3', {
        baseRevision: 1,
        reason: 'autosave',
        changes: { upserts: [file('a.txt', 'a')], deletes: [] },
      });
      expect(first.revision).to.equal(2);
      expect(first.files.map((entry) => entry.path)).to.deep.equal(['a.txt']);
    };
    let original: unknown;

    beforeEach(() => {
      original = (service as unknown as { runs: unknown }).runs;
      const runs = new Map([adminIn3, previousIn3].map((r) => [r.runId, r]));
      (service as unknown as { runs: unknown }).runs = {
        get: async (_orgId: string, runId: string) => runs.get(runId) ?? null,
      };
    });
    afterEach(() => {
      (service as unknown as { runs: unknown }).runs = original;
    });

    it("an owner's upload waiting for its writer lease never lands", async () => {
      const acquire = writers.acquire.bind(writers);
      writers.acquire = async (...args) => {
        writers.acquire = acquire;
        await handOverAndReopen();
        return acquire(...args);
      };
      expect(
        await workspaceCode(
          service.upload({
            ...asPreviousIn3,
            baseRevision: 0,
            idempotencyKey: 'k',
            files: [file('late.txt', 'late')],
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      expect(await repository.head(ORG, 'ws:s3')).to.deep.include({
        revision: 1,
        principal: 'u9',
      });
      expect((await service.head(claims(adminIn3), 'ws:s3')).files).to.deep.equal([]);
      await freshAdminWrite();
    });

    it("a worker's commit paused while it seals never lands", async () => {
      const append = repository.append.bind(repository);
      repository.append = async (move) => {
        repository.append = append;
        await handOverAndReopen();
        return append(move);
      };
      expect(
        await workspaceCode(
          service.commit(claims(previousIn3), 'ws:s3', {
            baseRevision: 0,
            reason: 'autosave',
            changes: { upserts: [file('late.txt', 'late')], deletes: [] },
          }),
        ),
      ).to.equal('WORKSPACE_CONFLICT');
      expect(await repository.head(ORG, 'ws:s3')).to.deep.include({
        revision: 1,
        principal: 'u9',
      });
      expect((await service.head(claims(adminIn3), 'ws:s3')).files).to.deep.equal([]);
      await freshAdminWrite();
    });
  });

  it("a previous owner's writer lease taken after the root was erased is given back, so the new owner is not kept waiting", async () => {
    // The previous owner's run passes its access check; the conversation moves and its root is erased and reopened
    // before the lease is taken.
    const acquire = writers.acquire.bind(writers);
    writers.acquire = async (...args) => {
      writers.acquire = acquire;
      await handOver();
      expect((await service.reopenRetired(ORG, 's1', 'u9')).reopened).to.equal(true);
      return acquire(...args);
    };
    expect(
      await workspaceCode(service.acquireWriter(claims(previous), ROOT, { ttlMs: 600_000 })),
    ).to.equal('WORKSPACE_FORBIDDEN');
    const taken = await service.acquireWriter(claims(admin), ROOT, { ttlMs: 60_000 });
    expect(taken).to.include({ acquired: true, holder: admin.runId });
  });

  it("a fork the previous owner's run made from what it read before the change of owner, landing after the erase, is out of everyone's reach", async () => {
    const late = childForkId('s1', 'c2');
    const append = repository.append.bind(repository);
    repository.append = async (write) => {
      if (write.manifest.workspaceId === late) {
        repository.append = append;
        // The source is read; the conversation moves and its root tree is erased and reopened before the fork lands.
        await handOver();
        expect((await service.reopenRetired(ORG, 's1', 'u9')).reopened).to.equal(true);
      }
      return append(write);
    };
    await service.fork(claims(previous), ROOT, { atRevision: 1, forkId: late });
    expect(await repository.head(ORG, late), 'the late fork was written').to.not.equal(null);
    for (const read of [
      () => service.head(claims(admin), late),
      () => service.revision(claims(admin), late, 1),
    ]) {
      expect(await workspaceCode(read())).to.equal('WORKSPACE_FORBIDDEN');
    }
    expect(
      lines.find(([message, meta]) => message === 'workspace.refused' && meta.reason === 'stale_fork')?.[1],
    ).to.include({ workspaceId: late });
    // The new owner's own forks, made after the reopen, are theirs.
    const own = childForkId('s1', 'c3');
    await service.fork(claims(admin), ROOT, { atRevision: 2, forkId: own });
    expect((await service.head(claims(admin), own)).files).to.deep.equal([]);
  });

  describe("a previous owner's late fork landing between the new owner's access check and its read", () => {
    const reads = [
      ['head', (forkId: string) => service.head(claims(admin), forkId)],
      ['revision', (forkId: string) => service.revision(claims(admin), forkId, 1)],
      [
        'commit',
        (forkId: string) =>
          service.commit(claims(admin), forkId, {
            baseRevision: 1,
            reason: 'autosave',
            changes: { upserts: [file('a.txt', 'a')], deletes: [] },
          }),
      ],
      ['rollback', (forkId: string) => service.rollback(claims(admin), forkId, { toRevision: 1 })],
      ['a merge of it', (forkId: string) => service.merge(claims(admin), ROOT, { forkId })],
      [
        'a fork from it',
        (forkId: string) =>
          service.fork(claims(admin), forkId, { atRevision: 1, forkId: childForkId('s1', 'c3') }),
      ],
    ] as const;
    for (const [name, read] of reads) {
      it(`refuses ${name}`, async () => {
        const late = childForkId('s1', 'c2');
        let reopened!: () => void;
        const reopen = new Promise<void>((resolve) => {
          reopened = resolve;
        });
        let release!: () => void;
        const released = new Promise<void>((resolve) => {
          release = resolve;
        });
        const append = repository.append.bind(repository);
        repository.append = async (write) => {
          if (write.manifest.workspaceId === late) {
            repository.append = append;
            // The previous owner's run has read the source; the conversation moves and its root is erased and
            // reopened, and the fork waits until the new owner's read has passed its access check.
            await handOver();
            expect((await service.reopenRetired(ORG, 's1', 'u9')).reopened).to.equal(true);
            reopened();
            await released;
          }
          return append(write);
        };
        const forking = service.fork(claims(previous), ROOT, { atRevision: 1, forkId: late });
        await reopen;
        const head = repository.head.bind(repository);
        repository.head = async (orgId, workspaceId) => {
          const seen = await head(orgId, workspaceId);
          if (workspaceId === late) {
            // The access check saw no fork; it lands before the read goes on.
            repository.head = head;
            release();
            await forking;
          }
          return seen;
        };
        expect(await workspaceCode(read(late))).to.equal('WORKSPACE_FORBIDDEN');
        expect(await repository.head(ORG, late), 'the late fork was written').to.not.equal(null);
        expect(
          lines.find(([message, meta]) => message === 'workspace.refused' && meta.reason === 'stale_fork')?.[1],
        ).to.include({ workspaceId: late });
      });
    }
  });

  it('an attempt that lost its run while its new writer lease is checked leaves the lease to the run', async () => {
    // The previous attempt takes a new lease; the run is reclaimed by a newer attempt, which renews it.
    const replacement = { ...admin, attemptId: 'attempt-run-admin-2', fence: 2 };
    const acquire = writers.acquire.bind(writers);
    writers.acquire = async (...args) => {
      writers.acquire = acquire;
      const taken = await acquire(...args);
      Object.assign(admin, { attemptId: replacement.attemptId, fence: replacement.fence });
      expect(
        await service.acquireWriter(claims(replacement), ROOT, { ttlMs: 120_000 }),
      ).to.include({ acquired: true, renewed: true });
      return taken;
    };
    try {
      const stale = await service
        .acquireWriter(claims({ ...admin, attemptId: 'attempt-run-admin', fence: 1 }), ROOT, { ttlMs: 60_000 })
        .then(
          () => null,
          (error: unknown) => error,
        );
      expect(stale, 'the stale attempt is refused').to.not.equal(null);
      expect([...writers.leases.values()].find((lease) => lease.workspaceId === ROOT)).to.deep.include({
        runId: admin.runId,
        expiresAt: 1_000 + 120_000,
      });
    } finally {
      Object.assign(admin, { attemptId: 'attempt-run-admin', fence: 1 });
    }
  });

  it('a pass that finds the root already open never reopens a later change of owner it did not erase', async () => {
    await handOver();
    expect((await service.reopenRetired(ORG, 's1', 'u9')).reopened).to.equal(true);
    await service.commit(claims(admin), ROOT, {
      baseRevision: 2,
      reason: 'autosave',
      changes: { upserts: [file('admin.txt', 'admin')], deletes: [] },
    });
    // The retry of the first pass erases nothing on the open root; the admin's own deletion retires it meanwhile.
    const erase = repository.eraseRetired.bind(repository);
    repository.eraseRetired = async (orgId, sessionId) => {
      const erased = await erase(orgId, sessionId);
      repository.eraseRetired = erase;
      await repository.retireRoots(ORG, ['s1'], 'u7', 6_000);
      return erased;
    };
    expect(await service.reopenRetired(ORG, 's1', 'u9')).to.deep.equal({
      manifests: 0,
      workspaces: 0,
      writers: 0,
      reopened: false,
    });
    expect(await repository.head(ORG, ROOT)).to.deep.include({
      revision: 3,
      retired: true,
      principal: 'u7',
    });
    expect(await repository.manifest(ORG, ROOT, 3)).not.to.equal(null);
    // The later change's own pass erases what the admin wrote and reopens it to its new owner.
    expect(await service.reopenRetired(ORG, 's1', 'u7')).to.deep.include({
      manifests: 2,
      reopened: true,
    });
    expect(await repository.manifest(ORG, ROOT, 3)).to.equal(null);
  });

  it('a conversation moved before roots were retired is retired, erased and reopened by its pass', async () => {
    // The conversation moved to u9 by a deletion that kept the workspace as it was: no retirement, no principal.
    expect(await repository.head(ORG, ROOT)).to.not.have.property('principal');
    expect(await service.reopenRetired(ORG, 's1', 'u9')).to.deep.include({
      manifests: 2,
      workspaces: 1,
      reopened: true,
    });
    expect(await repository.manifest(ORG, ROOT, 1)).to.equal(null);
    expect(await repository.head(ORG, childForkId('s1', 'c1'))).to.equal(null);
    expect(await repository.head(ORG, ROOT)).to.deep.include({
      revision: 2,
      principal: 'u9',
    });
    expect((await service.head(claims(admin), ROOT)).files).to.deep.equal([]);
    expect(await workspaceCode(service.head(claims(previous), ROOT))).to.equal(
      'WORKSPACE_FORBIDDEN',
    );
    expect(
      lines.find(([message]) => message === 'workspace.root_retired_late')?.[1],
    ).to.include({ orgId: ORG, sessionId: 's1', revision: 1 });
    // Its new owner's files after that are theirs: a later pass leaves them.
    await service.commit(claims(admin), ROOT, {
      baseRevision: 2,
      reason: 'autosave',
      changes: { upserts: [file('a.txt', 'a')], deletes: [] },
    });
    expect((await service.reopenRetired(ORG, 's1', 'u9')).reopened).to.equal(false);
    expect(await repository.manifest(ORG, ROOT, 3)).not.to.equal(null);
  });

  it('a pass for a conversation moved before roots were retired never takes over a later change of owner that lands meanwhile', async () => {
    // The pass reads the root open and unowned; the conversation moves on to u7 before the pass retires it.
    const read = repository.head.bind(repository);
    repository.head = async (orgId, workspaceId) => {
      const head = await read(orgId, workspaceId);
      repository.head = read;
      await repository.retireRoots(ORG, ['s1'], 'u7', 6_000);
      return head;
    };
    await service.reopenRetired(ORG, 's1', 'u9');
    expect(await repository.head(ORG, ROOT)).to.deep.include({
      principal: 'u7',
    });
    expect(
      lines.some(([message]) => message === 'workspace.root_retired_late'),
    ).to.equal(false);
  });
});
