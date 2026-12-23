import { expect } from 'chai';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { isKnownJanitorTask, resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import type { UserDto } from '../../../../src/libs/repositories/user';
import { chatHandOverRuns, createChatHandOverTask } from '../../../../src/modules/user_management/janitor/chat-hand-over.task';

const ORG_A = '65a000000000000000000001';
const ORG_B = '65a000000000000000000002';
const NOW = new Date('2026-12-23T12:00:00Z');

const person = (id: string, orgId: string): UserDto => ({
  _id: id,
  orgId,
  email: `${id}@test.local`,
  isDeleted: true,
  deletedAt: new Date(NOW.getTime() - 3600_000),
  purge: { handOverBy: 'admin' },
});

function world(answer: (user: UserDto) => boolean = () => true) {
  const due: Record<string, UserDto[]> = { [ORG_A]: [person('a1', ORG_A), person('a2', ORG_A)], [ORG_B]: [person('b1', ORG_B)] };
  const taken: Array<[string, string | undefined]> = [];
  const cutoffs: Date[] = [];
  const errors: unknown[] = [];
  const task = createChatHandOverTask({
    orgs: async () => [ORG_B, ORG_A],
    users: () => ({
      listChatHandOversDue: async (orgId, cutoff) => {
        cutoffs.push(cutoff);
        return due[orgId] ?? [];
      },
    }),
    deletion: () => ({
      handOverRemoved: async (user) => {
        taken.push([user._id, getCurrentOrgId()]);
        return answer(user);
      },
    }),
  });
  const ctx = (over: Partial<JanitorContext> = {}): JanitorContext => ({
    settings: resolveDataRetention({}, {}),
    task: { enabled: true, dryRun: false },
    cursor: {},
    attempts: new AttemptLedger({}, NOW.getTime()),
    now: NOW,
    logger: { info() {}, warn() {}, error: (_m: string, meta: unknown) => errors.push(meta), debug() {} } as never,
    ...over,
  });
  return { task, ctx, taken, cutoffs, errors };
}

describe('chatHandOver janitor task', () => {
  it('is on and not a dry run by default, and its switches can be saved', () => {
    const { task } = world();
    expect(task).to.deep.include({ name: 'chatHandOver', defaultEnabled: true, defaultDryRun: false, leased: true });
    expect(isKnownJanitorTask('chatHandOver')).to.equal(true);
  });

  it('takes one organisation a batch, each person as that organisation, and none removed in the last minutes', async () => {
    const w = world();
    const first = await w.task.runBatch(w.ctx());
    expect(first).to.deep.include({ processed: 2, deleted: 2, failed: 0, more: true, cursor: { org: ORG_A } });
    const second = await w.task.runBatch(w.ctx({ cursor: first.cursor! }));
    expect(second).to.deep.include({ processed: 1, deleted: 1, more: true, cursor: { org: ORG_B } });
    expect(await w.task.runBatch(w.ctx({ cursor: second.cursor! }))).to.deep.include({ processed: 0, more: false, cursor: {} });
    expect(w.taken).to.deep.equal([['a1', ORG_A], ['a2', ORG_A], ['b1', ORG_B]]);
    expect(w.cutoffs[0]!.getTime()).to.equal(NOW.getTime() - 5 * 60_000);
  });

  it('a person that fails is logged with ids and does not hold back the next; one restored meanwhile is skipped', async () => {
    const w = world((user) => {
      if (user._id === 'a1') throw new TypeError('store down');
      return false;
    });
    expect(await w.task.runBatch(w.ctx())).to.deep.include({ processed: 2, deleted: 0, skipped: 1, failed: 1 });
    expect(w.taken.map(([id]) => id)).to.deep.equal(['a1', 'a2']);
    expect(w.errors).to.deep.equal([{ orgId: ORG_A, userId: 'a1', errorType: 'TypeError' }]);
  });

  it('a dry run hands nothing over; an aborted batch starts no further person', async () => {
    const dry = world();
    expect(await dry.task.runBatch(dry.ctx({ task: { enabled: true, dryRun: true } }))).to.deep.include({ processed: 2, deleted: 2 });
    expect(dry.taken).to.deep.equal([]);
    const aborted = world();
    await aborted.task.runBatch(aborted.ctx({ signal: AbortSignal.abort() }));
    expect(aborted.taken).to.deep.equal([]);
  });

  it('runs where a delete may hand chats over, and on PostgreSQL only with the jobs role', () => {
    const keys = ['DOC_STORE', 'PIPESHUB_HARDENED', 'PG_JOBS_URL'] as const;
    const saved = keys.map((key) => process.env[key]);
    try {
      process.env.DOC_STORE = 'postgres';
      process.env.PIPESHUB_HARDENED = 'true';
      delete process.env.PG_JOBS_URL;
      expect(chatHandOverRuns()).to.equal(false);
      process.env.PG_JOBS_URL = 'postgres://jobs';
      expect(chatHandOverRuns()).to.equal(true);
    } finally {
      keys.forEach((key, i) => {
        if (saved[i] === undefined) delete process.env[key];
        else process.env[key] = saved[i];
      });
    }
  });
});
