import { expect } from 'chai';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import { ossJanitorTasks } from '../../../../src/libs/services/janitor/registry';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import type {
  DeletedSessionCursor,
  DeletedSessionDto,
} from '../../../../src/libs/repositories/conversation';
import {
  ConversationPurgeSteps,
  createConversationPurgeTask,
  createDeletedAtBackfillTask,
  createLegacyConversationDropTask,
} from '../../../../src/modules/enterprise_search/lifecycle/janitor-tasks';
import { silentLogger } from '../../../libs/services/janitor/fake-kv';

const DAY = 24 * 3600_000;
const NOW = new Date('2026-06-15T12:00:00Z');
const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';

const ctx = (
  over: Partial<JanitorContext> = {},
  dryRun = false,
): JanitorContext => ({
  settings: resolveDataRetention({}, {}),
  task: { enabled: true, dryRun },
  cursor: {},
  attempts: new AttemptLedger({}, NOW.getTime()),
  now: NOW,
  logger: silentLogger(),
  ...over,
});

const session = (id: string, o: Partial<DeletedSessionDto> = {}): DeletedSessionDto => ({
  orgId: ORG,
  id,
  ownerId: 'owner',
  sharedWithUserIds: [],
  deletedAt: NOW.getTime() - 40 * DAY,
  accessRevokedAt: NOW.getTime() - 40 * DAY,
  ...o,
});

/** A repository over `rows`, ordered by (deletedAt, id) as the stores order them. */
function fakeRepo(rows: DeletedSessionDto[]) {
  const sorted = () =>
    [...rows].sort((a, b) => a.deletedAt - b.deletedAt || a.id.localeCompare(b.id));
  const afterOf = (after: DeletedSessionCursor | null) => (r: DeletedSessionDto) =>
    after === null ||
    r.deletedAt > after.deletedAt ||
    (r.deletedAt === after.deletedAt && r.id > after.id);
  const revoked: string[] = [];
  return {
    revoked,
    repo: () => ({
      async listRevocationOwed(after: DeletedSessionCursor | null, limit: number) {
        return sorted().filter((r) => r.accessRevokedAt === undefined).filter(afterOf(after)).slice(0, limit);
      },
      async listPurgeable(cutoff: number, after: DeletedSessionCursor | null, limit: number) {
        return sorted().filter((r) => r.deletedAt <= cutoff).filter(afterOf(after)).slice(0, limit);
      },
      async markAccessRevoked(_org: string, id: string, at: number) {
        revoked.push(id);
        const row = rows.find((r) => r.id === id);
        if (row) row.accessRevokedAt = at;
      },
    }),
  };
}

function fakeSteps(rows: DeletedSessionDto[], o: { revokeOk?: boolean; failOn?: string; artifactsLeft?: number } = {}) {
  const log: string[] = [];
  let left = o.artifactsLeft ?? 0;
  const steps: ConversationPurgeSteps = {
    revoke: async (t) => {
      log.push(`revoke:${t.id}`);
      return o.revokeOk ?? true;
    },
    artifacts: {
      eraseConversation: async (_org, id) => {
        log.push(`artifacts:${id}`);
        const remaining = left > 0;
        if (left > 0) left -= 1;
        return { erased: 1, remaining } as never;
      },
    },
    purgeFolders: async (_org, owner, id) => {
      log.push(`folders:${id}:${owner}`);
      if (id === o.failOn) throw new Error('storage down');
    },
    slackThreads: {
      deleteByConversationIds: async (_org, ids) => {
        log.push(`slack:${ids.join(',')}`);
        return 0;
      },
    },
    conversations: {
      erase: async (_org: string, id: string) => {
        log.push(`session:${id}`);
        const i = rows.findIndex((r) => r.id === id);
        if (i >= 0) rows.splice(i, 1);
        return {} as never;
      },
    } as never,
  };
  return { steps, log };
}

describe('conversationPurge janitor task', () => {
  it('revokes owed access first, then purges in order with the session last', async () => {
    const rows = [
      session('s1', { accessRevokedAt: undefined, sharedWithUserIds: ['u2'] }),
      session('s2'),
    ];
    const { repo, revoked } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows);
    const task = createConversationPurgeTask(steps, repo);

    const first = await task.runBatch(ctx());
    expect(revoked).to.deep.equal(['s1']);
    expect(first).to.include({ processed: 1, failed: 0, more: true });
    expect(first.cursor).to.deep.equal({ phase: 'purge', after: null });

    const second = await task.runBatch(ctx({ cursor: first.cursor! }));
    expect(second).to.include({ processed: 2, deleted: 2, more: false });
    expect(second.cursor).to.deep.equal({ phase: 'revoke', after: null });
    expect(log).to.deep.equal([
      'revoke:s1',
      'artifacts:s1', 'folders:s1:owner', 'slack:s1', 'session:s1',
      'artifacts:s2', 'folders:s2:owner', 'slack:s2', 'session:s2',
    ]);
    expect(rows).to.have.length(0);
  });

  it('keeps chats inside the grace window and purges a store:false one at once', async () => {
    const rows = [
      session('recent', { deletedAt: NOW.getTime() - 2 * DAY }),
      session('ephemeral', { deletedAt: 0 }),
    ];
    const { repo } = fakeRepo(rows);
    const { steps } = fakeSteps(rows);
    const result = await createConversationPurgeTask(steps, repo).runBatch(ctx({ cursor: { phase: 'purge', after: null } }));
    expect(result.deleted).to.equal(1);
    expect(rows.map((r) => r.id)).to.deep.equal(['recent']);
  });

  it('a chat whose access is still owed waits; a failed revoke is counted and retried', async () => {
    const rows = [session('s1', { accessRevokedAt: undefined, sharedWithUserIds: ['u2'] })];
    const { repo, revoked } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows, { revokeOk: false });
    const task = createConversationPurgeTask(steps, repo);
    const first = await task.runBatch(ctx());
    expect(first.failed).to.equal(1);
    expect(revoked).to.deep.equal([]);
    const second = await task.runBatch(ctx({ cursor: first.cursor! }));
    expect(second).to.include({ processed: 1, skipped: 1, deleted: 0 });
    expect(log).to.deep.equal(['revoke:s1']);
  });

  it('dry-run counts and changes nothing', async () => {
    const rows = [session('s1'), session('s2')];
    const { repo } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows);
    const result = await createConversationPurgeTask(steps, repo).runBatch(
      ctx({ cursor: { phase: 'purge', after: null } }, true),
    );
    expect(result.deleted).to.equal(2);
    expect(log).to.deep.equal([]);
    expect(rows).to.have.length(2);
  });

  it('a failing step keeps the session for a retry and goes through the attempt ledger', async () => {
    const rows = [session('s1'), session('s2')];
    const { repo } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows, { failOn: 's1' });
    const attempts = new AttemptLedger({}, NOW.getTime(), { maxAttempts: 1 });
    const task = createConversationPurgeTask(steps, repo);
    const result = await task.runBatch(ctx({ cursor: { phase: 'purge', after: null }, attempts }));
    expect(result).to.include({ failed: 1, deleted: 1 });
    expect(log).to.not.include('session:s1');
    expect(rows.map((r) => r.id)).to.deep.equal(['s1']);
    const again = await task.runBatch(ctx({ cursor: { phase: 'purge', after: null }, attempts }));
    expect(again).to.include({ skipped: 1, failed: 0 });
  });

  it('a chat with too many artifacts for one batch is skipped and finished on a later pass', async () => {
    const rows = [session('s1')];
    const { repo } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows, { artifactsLeft: 25 });
    const task = createConversationPurgeTask(steps, repo);
    const first = await task.runBatch(ctx({ cursor: { phase: 'purge', after: null } }));
    expect(first).to.include({ skipped: 1, deleted: 0 });
    expect(log.filter((l) => l === 'artifacts:s1')).to.have.length(20);
    const second = await task.runBatch(ctx({ cursor: { phase: 'purge', after: null } }));
    expect(second.deleted).to.equal(1);
    expect(rows).to.have.length(0);
  });

  it('pages through more deleted chats than one batch holds', async () => {
    const rows = Array.from({ length: 7 }, (_, i) => session(`s${i}`));
    const { repo } = fakeRepo(rows);
    const { steps } = fakeSteps(rows);
    const task = createConversationPurgeTask(steps, repo);
    const first = await task.runBatch(ctx({ cursor: { phase: 'purge', after: null } }));
    expect(first).to.include({ deleted: 5, more: true });
    const second = await task.runBatch(ctx({ cursor: first.cursor! }));
    expect(second).to.include({ deleted: 2, more: false });
    expect(rows).to.have.length(0);
  });

  it('is enabled, live and reads the soft-delete grace window', () => {
    const task = createConversationPurgeTask(fakeSteps([]).steps, fakeRepo([]).repo);
    expect(task).to.include({ name: 'conversationPurge', leased: true, defaultEnabled: true, defaultDryRun: false });
    expect(task.settingKeys).to.deep.equal(['softDeleteGraceDays']);
  });
});

describe('chat janitor task registration', () => {
  it('registers the chat tasks only when the service config is given', () => {
    const deps = { logger: silentLogger(), kv: {} as never };
    expect(ossJanitorTasks(deps).map((t) => t.name)).to.not.include('conversationPurge');
    const names = ossJanitorTasks({ ...deps, appConfig: {} as never }).map((t) => t.name);
    expect(names).to.include.members(['conversationPurge', 'conversationDeletedAtBackfill', 'legacyConversationDrop']);
  });
});

describe('conversationDeletedAtBackfill janitor task', () => {
  it('ships dry-run, pages its preview and restarts a live run until nothing is left', async () => {
    const calls: Array<[string | null, boolean]> = [];
    let undated = 3;
    const task = createDeletedAtBackfillTask(() => ({
      async backfillDeletedAt(after: string | null, _limit: number, dryRun: boolean) {
        calls.push([after, dryRun]);
        if (dryRun) return { found: 2, updated: 0, next: after === null ? 'x' : null };
        const updated = Math.min(undated, 2);
        undated -= updated;
        return { found: updated, updated, next: null };
      },
    }));
    expect(task.defaultDryRun).to.equal(true);
    const preview = await task.runBatch(ctx({}, true));
    expect(preview).to.include({ deleted: 2, more: true });
    expect((await task.runBatch(ctx({ cursor: preview.cursor! }, true))).more).to.equal(false);

    expect(await task.runBatch(ctx({ cursor: { after: 'x' } }))).to.include({ deleted: 2, more: true });
    expect(await task.runBatch(ctx())).to.include({ deleted: 1, more: true });
    expect(await task.runBatch(ctx())).to.include({ deleted: 0, more: false });
    expect(calls.slice(2).every(([after]) => after === null)).to.equal(true);
  });
});

describe('legacyConversationDrop janitor task', () => {
  it('drops only the kinds the migration flagged, chat then agent', async () => {
    const kinds: string[] = [];
    const task = createLegacyConversationDropTask(
      async () => ({ chat: false, agent: true }),
      () => ({
        async dropMigratedLegacyCopies(kind: 'chat' | 'agent', after: string | null) {
          kinds.push(kind);
          return after === null
            ? { scanned: 3, matched: 2, deleted: 2, next: 'k' }
            : { scanned: 1, matched: 1, deleted: 1, next: null };
        },
      }),
    );
    expect(task.defaultDryRun).to.equal(true);
    const first = await task.runBatch(ctx());
    expect(first).to.include({ processed: 0, more: true });
    expect(first.cursor).to.deep.equal({ kind: 'agent', after: null });
    const second = await task.runBatch(ctx({ cursor: first.cursor! }));
    expect(second).to.include({ processed: 3, deleted: 2, skipped: 1, more: true });
    const third = await task.runBatch(ctx({ cursor: second.cursor! }));
    expect(third).to.include({ deleted: 1, more: false });
    expect(third.cursor).to.deep.equal({ kind: 'chat', after: null });
    expect(kinds).to.deep.equal(['agent', 'agent']);
  });

  it('in dry-run counts what it would drop', async () => {
    const task = createLegacyConversationDropTask(
      async () => ({ chat: true, agent: true }),
      () => ({
        async dropMigratedLegacyCopies() {
          return { scanned: 4, matched: 3, deleted: 0, next: null };
        },
      }),
    );
    expect(await task.runBatch(ctx({}, true))).to.include({ deleted: 3, skipped: 1 });
  });
});
