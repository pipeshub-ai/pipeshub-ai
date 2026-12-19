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

  beforeEach(async () => {
    lines = [];
    const at = (message: string, meta: Record<string, unknown> = {}) => {
      lines.push([message, meta]);
    };
    const logger: HarnessLogger = { debug: at, info: at, warn: at, error: at };
    const ring = dataKeyRing();
    const runs = new Map<string, HarnessRun>();
    for (const r of [previous, collaborator, admin]) runs.set(r.runId, r);
    const writers = new InMemoryWorkspaceWriterStore();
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

  it('while the files are being prepared, the new owner is told to try again, not that they belong to someone else', async () => {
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
      await service.reopenRetired(ORG, 's1').catch((error: Error) => error.message),
    ).to.equal('store down');
    expect(await workspaceCode(service.head(claims(admin), ROOT))).to.equal(
      'WORKSPACE_OWNER_CHANGING',
    );
    repository.eraseRetired = erase;

    expect(await service.reopenRetired(ORG, 's1')).to.deep.equal({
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

    expect(await service.reopenRetired(ORG, 's1')).to.deep.equal({
      manifests: 0,
      workspaces: 0,
      writers: 0,
      reopened: false,
    });
    expect((await service.head(claims(admin), ROOT)).revision).to.equal(3);
  });

  it('a conversation that had no workspace yet gets none until the new owner writes one, and only they reach it', async () => {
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
      expect((await service.reopenRetired(ORG, 's3')).reopened).to.equal(true);
      expect((await service.head(claims(adminIn3), 'ws:s3')).revision).to.equal(0);
      expect(await service.versions({ ...asAdmin, sessionId: 's3' }, { limit: 10 })).to.deep.equal({
        workspaceId: 'ws:s3',
        head: 0,
        versions: [],
      });
      const first = await service.commit(claims(adminIn3), 'ws:s3', {
        baseRevision: 0,
        reason: 'autosave',
        changes: { upserts: [file('a.txt', 'a')], deletes: [] },
      });
      expect(first.revision).to.equal(1);
      expect(
        await workspaceCode(service.head(claims(previousIn3), 'ws:s3')),
      ).to.equal('WORKSPACE_FORBIDDEN');
    } finally {
      (service as unknown as { runs: unknown }).runs = original;
    }
  });
});
