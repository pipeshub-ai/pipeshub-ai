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
  HARNESS_ERASURE_STALL_MS,
  createConversationPurgeTask,
  createDeletedAtBackfillTask,
  deletedAtOf,
  createLegacyConversationDropTask,
  withConversationLeftovers,
} from '../../../../src/modules/enterprise_search/lifecycle/janitor-tasks';
import { createInterruptedChatsTask } from '../../../../src/modules/enterprise_search/lifecycle/interrupted-chats-task';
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
  // As the stores list them: a handed-over session only once its handover is at or before `handedOverBefore`.
  const notOwnedBefore = (handedOverBefore?: number) => (r: DeletedSessionDto) =>
    r.erasureRequestedAt === undefined ||
    (handedOverBefore !== undefined && r.erasureRequestedAt <= handedOverBefore);
  const revoked: string[] = [];
  return {
    revoked,
    repo: () => ({
      async listRevocationOwed(after: DeletedSessionCursor | null, limit: number, handedOverBefore?: number) {
        return sorted()
          .filter(notOwnedBefore(handedOverBefore))
          .filter((r) => r.accessRevokedAt === undefined)
          .filter(afterOf(after))
          .slice(0, limit);
      },
      async listPurgeable(cutoff: number, after: DeletedSessionCursor | null, limit: number, handedOverBefore?: number) {
        return sorted()
          .filter(notOwnedBefore(handedOverBefore))
          .filter((r) => r.deletedAt <= cutoff)
          .filter(afterOf(after))
          .slice(0, limit);
      },
      async markAccessRevoked(_org: string, id: string, at: number) {
        revoked.push(id);
        const row = rows.find((r) => r.id === id);
        if (row) row.accessRevokedAt = at;
      },
    }),
  };
}

function fakeSteps(
  rows: DeletedSessionDto[],
  o: { revokeOk?: boolean; failOn?: string; artifactsLeft?: number; harness?: string[]; live?: string[] } = {},
) {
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
    handToHarness: async (s) => {
      if (!o.harness?.includes(s.id)) return false;
      log.push(`harness:${s.id}`);
      const i = rows.findIndex((r) => r.id === s.id);
      if (i >= 0) rows.splice(i, 1);
      return true;
    },
    conversations: {
      state: async (_org: string, id: string) =>
        o.live?.includes(id) ? 'live' : rows.some((r) => r.id === id) ? 'deleted' : 'absent',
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

  it('hands a chat to the harness erasure where the org erases through it, and purges nothing itself', async () => {
    const rows = [session('h1'), session('s2')];
    const { repo } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows, { harness: ['h1'] });
    const result = await createConversationPurgeTask(steps, repo).runBatch(ctx({ cursor: { phase: 'purge', after: null } }));
    expect(result).to.include({ deleted: 2, failed: 0 });
    expect(log).to.deep.equal(['harness:h1', 'artifacts:s2', 'folders:s2:owner', 'slack:s2', 'session:s2']);
  });

  it('takes back a chat whose harness erasure stalled, revoking and purging it itself; a recent handover is left to its job', async () => {
    const rows = [
      session('stuck', { accessRevokedAt: undefined, erasureRequestedAt: NOW.getTime() - 2 * DAY, sharedWithUserIds: ['u2'] }),
      session('fresh', { accessRevokedAt: undefined, erasureRequestedAt: NOW.getTime() - 3600_000 }),
    ];
    const { repo, revoked } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows, { harness: ['stuck', 'fresh'] });
    const task = createConversationPurgeTask(steps, repo);
    const first = await task.runBatch(ctx());
    expect(revoked).to.deep.equal(['stuck']);
    const second = await task.runBatch(ctx({ cursor: first.cursor! }));
    expect(second).to.include({ processed: 1, deleted: 1, failed: 0 });
    expect(log).to.deep.equal(['revoke:stuck', 'artifacts:stuck', 'folders:stuck:owner', 'slack:stuck', 'session:stuck']);
    expect(rows.map((r) => r.id)).to.deep.equal(['fresh']);
    expect(HARNESS_ERASURE_STALL_MS).to.equal(DAY);
  });

  it('leaves a chat that is no longer deleted when the purge reaches it', async () => {
    const rows = [session('s1')];
    const { repo } = fakeRepo(rows);
    const { steps, log } = fakeSteps(rows, { live: ['s1'], harness: ['s1'] });
    const result = await createConversationPurgeTask(steps, repo).runBatch(ctx({ cursor: { phase: 'purge', after: null } }));
    expect(result).to.include({ deleted: 0, skipped: 1 });
    expect(log).to.deep.equal([]);
    expect(rows).to.have.length(1);
  });

  it('gives up on a revoke that keeps failing and says so', async () => {
    const rows = [session('s1', { accessRevokedAt: undefined })];
    const { repo } = fakeRepo(rows);
    const { steps } = fakeSteps(rows, { revokeOk: false });
    const attempts = new AttemptLedger({}, NOW.getTime(), { maxAttempts: 1 });
    const task = createConversationPurgeTask(steps, repo);
    expect(await task.runBatch(ctx({ attempts }))).to.include({ failed: 1 });
    expect(await task.runBatch(ctx({ attempts }))).to.include({ skipped: 1, failed: 0 });
  });

  it('is enabled, dry-run by default and reads the soft-delete grace window', () => {
    const task = createConversationPurgeTask(fakeSteps([]).steps, fakeRepo([]).repo);
    expect(task).to.include({ name: 'conversationPurge', leased: true, defaultEnabled: true, defaultDryRun: true });
    expect(task.settingKeys).to.deep.equal(['softDeleteGraceDays']);
  });
});

describe("the harness session erasure's conversation step", () => {
  it("purges the storage folders and Slack thread links before the conversation's own rows", async () => {
    const { steps, log } = fakeSteps([session('s1')]);
    const eraser = withConversationLeftovers(steps.conversations, steps);
    await eraser.erase(ORG, 's1');
    expect(log).to.deep.equal(['folders:s1:undefined', 'slack:s1', 'session:s1']);
    expect(await eraser.state(ORG, 's1')).to.equal('absent');
  });

  it("a failed folder purge leaves the rows for the job's retry", async () => {
    const { steps, log } = fakeSteps([session('s1')], { failOn: 's1' });
    const eraser = withConversationLeftovers(steps.conversations, steps);
    const failed = await eraser.erase(ORG, 's1').catch((e: unknown) => e);
    expect(failed).to.be.instanceOf(Error);
    expect(log).to.deep.equal(['folders:s1:undefined']);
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

describe('interruptedChats janitor task', () => {
  const MINUTE = 60_000;
  /** Ticks at the given minutes; `activityAt` is the chat's last sign of life as each tick reads it. */
  const run = async (minutes: number[], activityAt: (minute: number) => number, fail = async () => true) => {
    const start = NOW.getTime();
    const marked: number[] = [];
    let minute = 0;
    const task = createInterruptedChatsTask(
      () => ({
        isConnected: () => true,
        listIdleRuns: async (_since: number, until: number) =>
          [{ orgId: ORG, id: 's1', userId: 'u1', lastActivityAt: start + activityAt(minute) * MINUTE }].filter((c) => c.lastActivityAt <= until),
      }),
      async () => {
        marked.push(minute);
        return fail();
      },
    );
    let cursor: Record<string, unknown> = {};
    for (minute of minutes) {
      const out = await task.runBatch(ctx({ now: new Date(start + minute * MINUTE), cursor }));
      // The runner stores the cursor as JSON.
      cursor = JSON.parse(JSON.stringify(out.cursor)) as Record<string, unknown>;
    }
    return marked;
  };

  it('marks a chat whose run stopped beating, at the third look', async () => {
    expect(await run([1, 2, 3, 4], () => 0)).to.deep.equal([4]);
  });

  it('never marks a live run, however long it takes, nor one that beats again after a database outage', async () => {
    const hour = Array.from({ length: 60 }, (_, i) => i + 1);
    expect(await run(hour, (m) => m - 0.5)).to.deep.equal([]);
    // Away from minute 10 to 20: the first looks after it see the last beat before it, then the run beats again.
    expect(await run([9, 20, 21, 22, 23], (m) => (m < 21 ? 8.5 : m - 0.5))).to.deep.equal([]);
  });

  it('looks once a minute and never marks a run that beats once a minute, as the release before the 15 s heartbeat does', async () => {
    expect(createInterruptedChatsTask().intervalMs).to.equal(MINUTE);
    // Two of three beats fail: some looks find the run silent for two and a half minutes.
    const hour = Array.from({ length: 60 }, (_, i) => i + 1);
    expect(await run(hour, (m) => m - (m % 3) - 0.5)).to.deep.equal([]);
  });

  it('looks closer together than a minute count once', async () => {
    expect(await run([3, 3.1, 3.2, 3.3], () => 0)).to.deep.equal([]);
  });

  it('tries again when the chat could not be marked', async () => {
    let calls = 0;
    const marked = await run([2, 3, 4, 5], () => 0, async () => {
      calls += 1;
      if (calls === 1) throw new Error('database away');
      return true;
    });
    expect(marked).to.deep.equal([4, 5]);
  });
});

describe('conversationDeletedAtBackfill janitor task', () => {
  /** Undated deleted sessions s0000.. of org o1; `dated` holds what the task set; the first `undatable` have no organisation. */
  const store = (n: number, undatable = 0) => {
    const dated = new Map<string, number>();
    const sessions = Array.from({ length: n }, (_, i) => ({ orgId: i < undatable ? '' : 'o1', id: `s${String(i).padStart(4, '0')}`, lastActivityAt: 1000 + i }));
    const calls: Array<string | null> = [];
    return {
      dated,
      calls,
      repo: () => ({
        async listUndatedDeleted(after: string | null, limit: number) {
          calls.push(after);
          return sessions.filter((s) => !dated.has(s.id) && (after === null || s.id > after)).slice(0, limit);
        },
        async setDeletedAtIfUndated(dates: ReadonlyArray<{ orgId: string; id: string; deletedAt: number }>) {
          const valid = dates.filter((d) => d.orgId !== '');
          for (const d of valid) dated.set(d.id, d.deletedAt);
          return valid.length;
        },
      }),
    };
  };

  it('dates a session by its last activity, else its last change, else now', () => {
    expect(deletedAtOf({ orgId: 'o', id: 's', lastActivityAt: 5, updatedAt: 9 }, 100)).to.equal(5);
    expect(deletedAtOf({ orgId: 'o', id: 's', updatedAt: 9 }, 100)).to.equal(9);
    expect(deletedAtOf({ orgId: 'o', id: 's' }, 100)).to.equal(100);
  });

  it('ships dry-run and pages its preview and a live run by id until nothing is left', async () => {
    const s = store(501);
    const task = createDeletedAtBackfillTask(s.repo);
    expect(task.defaultDryRun).to.equal(true);
    const preview = await task.runBatch(ctx({}, true));
    expect(preview).to.include({ deleted: 500, more: true });
    expect(await task.runBatch(ctx({ cursor: preview.cursor! }, true))).to.include({ deleted: 1, more: false });
    expect(s.dated.size).to.equal(0);

    const live = await task.runBatch(ctx());
    expect(live).to.include({ deleted: 500, more: true });
    expect(await task.runBatch(ctx({ cursor: live.cursor! }))).to.include({ deleted: 1, more: false });
    expect(s.dated.size).to.equal(501);
    expect(s.dated.get('s0007')).to.equal(1007);
  });

  it('a full page of rows it cannot date does not stop it: they are passed and the rows after them dated', async () => {
    const s = store(600, 500);
    const task = createDeletedAtBackfillTask(s.repo);
    const first = await task.runBatch(ctx());
    expect(first).to.include({ processed: 500, deleted: 0, skipped: 500, more: true });
    expect(await task.runBatch(ctx({ cursor: first.cursor! }))).to.include({ deleted: 100, more: false });
    expect(s.dated.size).to.equal(100);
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
