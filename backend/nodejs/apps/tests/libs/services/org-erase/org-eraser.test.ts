import { expect } from 'chai';
import * as fs from 'fs';
import * as path from 'path';
import { CONNECTIONS_USED_PREFIX } from '../../../../src/libs/services/org-erase/org-eraser';
import sinon from 'sinon';
import {
  isPaidCacheTombstone,
  OrgEraser,
  orgPurgeRequestedKey,
  orgPurgeResultKey,
  RESULT_WAIT_MS,
  SWEEP_RETRY_MS,
  type OrgEraserDeps,
} from '../../../../src/libs/services/org-erase/org-eraser';
import { defaultOrgEraseHooks, type OrgEraseHooks } from '../../../../src/libs/services/org-erase/hooks';
import type { OrgEraseProgress } from '../../../../src/libs/repositories/org-erase/types';
import { SESSION_ENDED_PREFIX } from '../../../../src/libs/utils/session-ended-marker';
import { CITATION_BACKFILL_DONE_PREFIX, CITATION_PARKED_PREFIX } from '../../../../src/libs/utils/citation-parked-keys';

const ORG = 'o1';
const NOW = new Date('2026-11-26T12:00:00Z');
const opts = { dryRun: false, mode: 'deleted' as const };

describe('OrgEraser', () => {
  let kv: Map<string, unknown>;
  let order: string[];
  let repo: Record<'getProgress' | 'markRequested' | 'markChecked' | 'deleteOrgDocs' | 'countOrgDocs' | 'listUserEmails', sinon.SinonStub>;
  let redisKeys: string[];
  let hooks: OrgEraseHooks;
  let deps: OrgEraserDeps;

  const eraser = (): OrgEraser => new OrgEraser(deps);
  /** The org with this progress stored. */
  const org = (progress: OrgEraseProgress = {}): string => {
    repo.getProgress.resolves(progress);
    return ORG;
  };
  const answer = (result: Record<string, unknown>): void => {
    kv.set(orgPurgeResultKey(ORG), JSON.stringify(result));
  };

  beforeEach(() => {
    kv = new Map();
    order = [];
    redisKeys = [];
    const step = (name: string, value?: unknown) => sinon.stub().callsFake(async () => {
      order.push(name);
      return value;
    });
    repo = {
      getProgress: sinon.stub().resolves({}),
      markRequested: step('markRequested'),
      markChecked: step('markChecked'),
      deleteOrgDocs: step('deleteOrgDocs', { users: 2 }),
      countOrgDocs: sinon.stub().resolves({}),
      listUserEmails: step('listUserEmails', ['a@x.test']),
    };
    hooks = {
      ...defaultOrgEraseHooks(step('deleteOrgFiles', 0)),
      extraDocs: step('extraDocs'),
      redisPatterns: () => ({ exact: ['balance:org_o1'], scan: ['edition:o1:*'] }),
    };
    deps = {
      repo: repo as never,
      kv: {
        get: async (key: string) => (kv.get(key) ?? null) as never,
        set: async (key: string, value: unknown) => {
          kv.set(key, value);
        },
        delete: async (key: string) => {
          kv.delete(key);
        },
        listKeysInDirectory: async (directory: string) => [...kv.keys()].filter((k) => k.startsWith(directory)),
      },
      redis: () => ({
        scan: async function* (pattern: string) {
          const re = new RegExp(`^${pattern.split('*').map((p) => p.replace(/[.+?^${}()|[\]\\]/g, '\\$&')).join('.*')}$`, 's');
          for (const k of [...redisKeys]) if (re.test(k)) yield k;
        },
        del: async (key: string) => {
          order.push(`del:${key}`);
          redisKeys = redisKeys.filter((k) => k !== key);
        },
      }),
      publish: step('publish') as never,
      hooks: () => hooks,
      logger: { info: sinon.stub(), error: sinon.stub(), warn: sinon.stub() } as never,
    };
  });

  it('request marks the request and publishes orgPurged; no file goes before the guard answered', async () => {
    expect(await eraser().advance(org(), NOW, opts)).to.equal('requested');
    expect(order).to.deep.equal(['publish', 'markRequested']);
    expect(kv.get(orgPurgeRequestedKey(ORG))).to.equal(JSON.stringify({ at: NOW.getTime() }));
    const publish = deps.publish as unknown as sinon.SinonStub;
    expect(publish.firstCall.args).to.deep.equal(['orgPurged', { orgId: ORG, dryRun: false, requestedAt: NOW.getTime() }]);
    expect(repo.markRequested.firstCall.args).to.deep.equal([ORG, 'deleted', NOW, false]);
  });

  it('a failed file delete removes no document', async () => {
    hooks.deleteOrgFiles = sinon.stub().rejects(new Error('storage down'));
    answer({ state: 'done' });
    let thrown = false;
    try {
      await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    } catch {
      thrown = true;
    }
    expect(thrown).to.equal(true);
    expect(repo.deleteOrgDocs.called).to.equal(false);
    expect(repo.markChecked.called).to.equal(false);
  });

  it('files left keep the erase open', async () => {
    hooks.deleteOrgFiles = sinon.stub().resolves(1);
    answer({ state: 'done' });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('residual');
    expect(repo.markChecked.lastCall.args[2]).to.deep.include({ ok: false, residual: { files: 1 } });
  });

  it('dry run publishes and writes nothing', async () => {
    const dry = { ...opts, dryRun: true };
    expect(await eraser().advance(org(), NOW, dry)).to.equal('requested');
    expect(order).to.deep.equal(['publish']);
    expect(kv.has(orgPurgeRequestedKey(ORG))).to.equal(false);
    expect((deps.publish as unknown as sinon.SinonStub).firstCall.args[1]).to.include({ dryRun: true });
    answer({ state: 'dryRun', counts: { graph: 5 } });
    expect(await eraser().advance(org(), NOW, dry)).to.equal('dryRun');
    expect(order).to.deep.equal(['publish']);
    expect(kv.has(orgPurgeResultKey(ORG))).to.equal(false);
    expect(repo.countOrgDocs.calledOnce).to.equal(true);
  });

  it('busy asks for the next pass and keeps attempts', async () => {
    answer({ state: 'busy', reason: 'connectors' });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('requested');
    expect(repo.markRequested.firstCall.args).to.deep.equal([ORG, 'deleted', NOW, false]);
    expect(kv.has(orgPurgeResultKey(ORG))).to.equal(false);
  });

  it('missing result re-requests after the wait', async () => {
    const requestedAt = new Date(NOW.getTime() - 60_000);
    expect(await eraser().advance(org({ requestedAt }), NOW, opts)).to.equal('waiting');
    expect(order).to.deep.equal([]);
    const old = new Date(NOW.getTime() - RESULT_WAIT_MS - 1);
    expect(await eraser().advance(org({ requestedAt: old }), NOW, opts)).to.equal('requested');
    expect(repo.markRequested.firstCall.args).to.deep.equal([ORG, 'deleted', NOW, true]);
  });

  it('after ten failures it retries once a day', async () => {
    answer({ state: 'failed' });
    const recent = new Date(NOW.getTime() - 3_600_000);
    expect(await eraser().advance(org({ requestedAt: recent, attempts: 10 }), NOW, opts)).to.equal('waiting');
    const dayOld = new Date(NOW.getTime() - 25 * 3_600_000);
    expect(await eraser().advance(org({ requestedAt: dayOld, attempts: 10 }), NOW, opts)).to.equal('requested');
  });

  it('refused stops without erasing anything', async () => {
    answer({ state: 'refused', reason: 'orgActive' });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('refused');
    expect(order).to.deep.equal([]);
  });

  it('done finishes: docs, outbox, redis, zero-check, erasedAt', async () => {
    redisKeys = [
      'balance:org_o1', 'edition:o1:x', 'ns:pipeshub:accessible_records:v1:user:o1:u1', 'ns:pipeshub:viewer_scopes:v1:ver:o1', 'ns:pc:deleted:{o1}', 'other:o2',
      `kv:${orgPurgeRequestedKey(ORG)}`,
    ];
    kv.set(orgPurgeRequestedKey(ORG), '{}');
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(order.slice(0, 4)).to.deep.equal(['deleteOrgFiles', 'listUserEmails', 'extraDocs', 'deleteOrgDocs']);
    expect(redisKeys).to.deep.equal(['ns:pc:deleted:{o1}', 'other:o2', `kv:${orgPurgeRequestedKey(ORG)}`]);
    expect(repo.markChecked.lastCall.args.slice(0, 3)).to.deep.equal([ORG, 'deleted', { at: NOW, ok: true, residual: {} }]);
    expect(kv.has(orgPurgeResultKey(ORG))).to.equal(false);
    expect(kv.has(orgPurgeRequestedKey(ORG))).to.equal(false);
  });

  it('removes the session-end records of the org before the zero check, and no other org\'s', async () => {
    const mine = [`${SESSION_ENDED_PREFIX}${ORG}/u1`, `${SESSION_ENDED_PREFIX}${ORG}/_org`];
    const other = `${SESSION_ENDED_PREFIX}o2/u1`;
    for (const key of [...mine, other]) kv.set(key, '{"at":1,"type":"LOGOUT"}');
    let leftAtCheck: string[] | undefined;
    repo.countOrgDocs.callsFake(async () => {
      leftAtCheck = mine.filter((key) => kv.has(key));
      return {};
    });
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(leftAtCheck).to.deep.equal([]);
    expect(repo.markChecked.lastCall.args[2]).to.deep.equal({ at: NOW, ok: true, residual: {} });
    expect(kv.has(other)).to.equal(true);
  });

  it('MEM-V2-CIT-3b: once erased, removes the org\'s parked citation records, and no other org\'s', async () => {
    const mine = [`${CITATION_PARKED_PREFIX}${ORG}/rec-1/5.5.00aa11bb22cc33dd`, `${CITATION_PARKED_PREFIX}${ORG}/rec-2/6.6.00aa11bb22cc33de`];
    const other = `${CITATION_PARKED_PREFIX}o2/rec-1/5.5.00aa11bb22cc33dd`;
    for (const key of [...mine, other]) kv.set(key, '1');
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(mine.filter((key) => kv.has(key))).to.deep.equal([]);
    expect(kv.has(other)).to.equal(true);
  });

  it('MEM-V2-CIT-5: once erased, removes the org\'s citation backfill mark, and no other org\'s', async () => {
    const mine = `${CITATION_BACKFILL_DONE_PREFIX}${ORG}`;
    const other = `${CITATION_BACKFILL_DONE_PREFIX}o2`;
    kv.set(mine, 1);
    kv.set(other, 1);
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(kv.has(mine)).to.equal(false);
    expect(kv.has(other)).to.equal(true);
  });

  it('session-end records the store keeps are residual, so the erase is not stamped', async () => {
    const mine = [`${SESSION_ENDED_PREFIX}${ORG}/u1`, `${SESSION_ENDED_PREFIX}${ORG}/_org`];
    for (const key of mine) kv.set(key, '{"at":1,"type":"LOGOUT"}');
    deps.kv.delete = async (key: string) => {
      if (key.startsWith(SESSION_ENDED_PREFIX)) throw new Error('refused');
      kv.delete(key);
    };
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('residual');
    expect(repo.markChecked.lastCall.args[2]).to.deep.equal({ at: NOW, ok: false, residual: { 'kv:sessionEnded': 2 } });
  });

  it('removes which connection each person of the org last used, and no other org’s', async () => {
    const mine = [`${CONNECTIONS_USED_PREFIX}${ORG}/user:u1/jira`, `${CONNECTIONS_USED_PREFIX}${ORG}/chat:c1/jira`];
    const other = `${CONNECTIONS_USED_PREFIX}64b000000000000000000099/user:u1/jira`;
    for (const key of [...mine, other]) kv.set(key, '{"instanceId":"i","at":1}');
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect([...mine, other].map((key) => kv.has(key))).to.deep.equal([false, false, true]);
  });

  it('is not complete while a record of a used connection is left', async () => {
    kv.set(`${CONNECTIONS_USED_PREFIX}${ORG}/user:u1/jira`, '{"at":1}');
    deps.kv.delete = async () => undefined;
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('residual');
    expect(repo.markChecked.lastCall.args[2]).to.deep.equal({ at: NOW, ok: false, residual: { 'kv:connectionsUsed': 1 } });
  });

  it('names the directory the query service writes to', () => {
    const python = fs.readFileSync(
      path.resolve(__dirname, '../../../../../../python/app/agents/agent_loop/connection_guard.py'),
      'utf8',
    );
    expect(/^USED_DIRECTORY = "([^"]+)"/m.exec(python)?.[1]).to.equal(CONNECTIONS_USED_PREFIX);
  });

  it('once erased, removes session-end records written for the org after the zero check', async () => {
    const late = `${SESSION_ENDED_PREFIX}${ORG}/u1`;
    // a held record retried while the erase ran, written after the check: still there when the erase is stamped
    repo.markChecked = sinon.stub().callsFake(async () => {
      kv.set(late, '{"at":1,"type":"LOGOUT"}');
    });
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(kv.has(late)).to.equal(false);
  });

  it('an erase whose session-end sweep fails still completes, and says so', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      // the store goes down once the erase is stamped
      repo.markChecked = sinon.stub().callsFake(async () => {
        deps.kv.listKeysInDirectory = async () => {
          throw new Error('store down');
        };
      });
      answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
      expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
      expect((deps.logger.warn as unknown as sinon.SinonStub).calledWithMatch('Session-end records of an erased organisation not swept')).to.equal(true);
    } finally {
      clock.restore();
    }
  });

  it('a sweep that fails every try is tried again later until the records go, and no other org\'s', async () => {
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const key = `${SESSION_ENDED_PREFIX}${ORG}/u1`;
      const other = `${SESSION_ENDED_PREFIX}o2/u1`;
      kv.set(key, '{"at":1,"type":"LOGOUT"}');
      kv.set(other, '{"at":1,"type":"LOGOUT"}');
      const list = deps.kv.listKeysInDirectory;
      let down = false;
      deps.kv.listKeysInDirectory = async (dir: string) => {
        if (down) throw new Error('store down');
        return list(dir);
      };
      // written late, and the store goes down once the erase is stamped
      repo.markChecked = sinon.stub().callsFake(async () => {
        kv.set(key, '{"at":1,"type":"LOGOUT"}');
        down = true;
      });
      const e = eraser();
      answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
      expect(await e.advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
      expect(kv.has(key)).to.equal(true);
      // still down at the next try: kept for the one after
      expect(await e.retryUnsweptSessionEnds()).to.equal(1);
      down = false;
      await clock.tickAsync(SWEEP_RETRY_MS);
      expect(kv.has(key)).to.equal(false);
      expect(kv.has(other)).to.equal(true);
      expect(await e.retryUnsweptSessionEnds()).to.equal(0);
    } finally {
      clock.restore();
    }
  });

  it('a store that cannot list the session-end records stops the step before the erase is stamped', async () => {
    deps.kv.listKeysInDirectory = async () => {
      throw new Error('store down');
    };
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    const failed = await eraser().advance(org({ requestedAt: NOW }), NOW, opts).catch((e: unknown) => e);
    expect(failed).to.be.instanceOf(Error);
    expect(repo.markChecked.called).to.equal(false);
  });

  it('a sweep that fails before the final check is not reported as the sweep of an erased organisation', async () => {
    const key = `${SESSION_ENDED_PREFIX}${ORG}/u1`;
    kv.set(key, '{"at":1,"type":"LOGOUT"}');
    // the store refuses to remove the session-end records; the rest of the step goes on
    const del = deps.kv.delete;
    deps.kv.delete = async (k: string) => {
      if (k.startsWith(SESSION_ENDED_PREFIX)) throw new Error('store down');
      return del(k);
    };
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('residual');
    const warn = deps.logger.warn as unknown as sinon.SinonStub;
    expect(warn.calledWithMatch('Session-end records not swept before the final check')).to.equal(true);
    expect(warn.calledWithMatch('Session-end records of an erased organisation not swept')).to.equal(false);
  });

  it('a sweep that fails once is tried again and removes the records', async () => {
    const key = `${SESSION_ENDED_PREFIX}${ORG}/u1`;
    kv.set(key, '{"at":1,"type":"LOGOUT"}');
    const list = deps.kv.listKeysInDirectory;
    let calls = 0;
    deps.kv.listKeysInDirectory = async (dir: string) => {
      if (++calls === 1) throw new Error('store down');
      return list(dir);
    };
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(kv.has(key)).to.equal(false);
    expect((deps.logger.warn as unknown as sinon.SinonStub).calledWithMatch('Session-end records of an erased organisation not swept')).to.equal(false);
  });

  it('the sign-in revocations, run spend and paid-cache refresh markers of the org go, so the zero check passes', async () => {
    redisKeys = [
      'harness:signin:revoked:o1', 'harness:signin:revoked:o1:u:u1', 'ns:harness:signin:revoked:o1:s:s1',
      'harness:spend:{o1:run1}', 'ns:pc:refresh:{o1:rec1}:ev1', 'pc:refreshdone:{o1:rec1}:ev1', 'ns:pc:deleted:{o1}',
      'harness:signin:revoked:o2:u:u1', 'pc:refresh:{o2:rec1}:ev1',
    ];
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(redisKeys).to.deep.equal(['ns:pc:deleted:{o1}', 'harness:signin:revoked:o2:u:u1', 'pc:refresh:{o2:rec1}:ev1']);
    expect(repo.markChecked.lastCall.args[2]).to.deep.equal({ at: NOW, ok: true, residual: {} });
  });

  it('the permission epochs and the indexing places of the org go, so the zero check passes', async () => {
    redisKeys = [
      'state:epoch:ge:o1:conn-1', 'ns:state:epoch:ge:o1:kb', 'state:epoch:pe:o1:u1',
      'state:indexing:lost_handoff_walk:o1', 'ns:state:indexing:owed_copy_repair:o1',
      'state:epoch:ge:o2:kb', 'state:indexing:lost_handoff_walk:o2',
    ];
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(redisKeys).to.deep.equal(['state:epoch:ge:o2:kb', 'state:indexing:lost_handoff_walk:o2']);
    expect(repo.markChecked.lastCall.args[2]).to.deep.equal({ at: NOW, ok: true, residual: {} });
  });

  it('removes the keys of every pattern that names the org in one pass, and scans any other pattern on its own', async () => {
    const inner = deps.redis()!;
    const scanned: string[] = [];
    deps.redis = () => ({
      del: inner.del,
      scan: (pattern: string) => {
        scanned.push(pattern);
        return inner.scan(pattern);
      },
    });
    hooks.redisPatterns = () => ({ exact: [], scan: ['added:o1:*', 'cache:*:list'] });
    // The pass over the org's keys also returns another org's keys whose id contains this one: the patterns keep them.
    const others = ['added:o12:x', 'ns:harness:spend:{o12:run1}', 'ns:pc:deleted:{o12}'];
    redisKeys = ['added:o1:x', 'added:o1:a\nb', 'ns:harness:spend:{o1:run1}', 'cache:o1:list', 'cache:x:list', 'ns:pc:deleted:{o1}', 'added:o2:x', ...others];
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    // Not asserted: the zero check counts every key that names the id, these included (real ids have one length).
    await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    // The pass over the org's keys, the pattern without the org, and the zero check.
    expect(scanned).to.deep.equal(['*o1*', 'cache:*:list', '*o1*']);
    expect(redisKeys).to.deep.equal(['ns:pc:deleted:{o1}', 'added:o2:x', ...others]);
  });

  it('retained models are kept', async () => {
    hooks.retainedKinds = () => new Set(['Payment']);
    answer({ state: 'done' });
    await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    expect([...repo.deleteOrgDocs.firstCall.args[1]]).to.deep.equal(['Payment']);
    expect([...repo.countOrgDocs.firstCall.args[1]]).to.deep.equal(['Payment']);
  });

  it('residual is stored as a failed check', async () => {
    repo.countOrgDocs.resolves({ conversations: 3 });
    answer({ state: 'done', graph: 2 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('residual');
    expect(repo.markChecked.lastCall.args[2]).to.deep.include({ ok: false, residual: { graph: 2, 'docs:conversations': 3 } });
  });

  it('a failed check backs off 1 h, 2 h, 4 h ... up to 7 days, and the log line says when it tries again', async () => {
    const hour = 3_600_000;
    const waits: number[] = [];
    for (let before = 0; before < 12; before += 1) {
      repo.countOrgDocs.resolves({ conversations: 3 });
      answer({ state: 'done' });
      const stored = before ? { residualChecks: before, retryAt: new Date(NOW.getTime() - 1) } : {};
      expect(await eraser().advance(org({ requestedAt: NOW, ...stored }), NOW, opts)).to.equal('residual');
      waits.push(((repo.markChecked.lastCall.args[4] as Date).getTime() - NOW.getTime()) / hour);
    }
    expect(waits).to.deep.equal([1, 2, 4, 8, 16, 32, 64, 128, 168, 168, 168, 168]);
    const error = deps.logger.error as unknown as sinon.SinonStub;
    expect(error.lastCall.args).to.deep.equal([
      'Org purge left data behind',
      { org_id: ORG, residual: 'docs:conversations', residual_checks: 12, retry_at: new Date(NOW.getTime() + 168 * hour).toISOString() },
    ]);
  });

  it('waits until the retry time, then asks again', async () => {
    const retryAt = new Date(NOW.getTime() + 1);
    expect(await eraser().advance(org({ residualChecks: 1, retryAt }), NOW, opts)).to.equal('waiting');
    expect(order).to.deep.equal([]);
    expect(await eraser().advance(org({ residualChecks: 1, retryAt }), retryAt, opts)).to.equal('requested');
    expect(order).to.deep.equal(['publish', 'markRequested']);
  });

  it('a passed check after failed ones ends the cycle: erased, with no retry time', async () => {
    answer({ state: 'done' });
    const stored = { requestedAt: NOW, residualChecks: 3, retryAt: new Date(NOW.getTime() - 1) };
    expect(await eraser().advance(org(stored), NOW, opts)).to.equal('erased');
    expect(repo.markChecked.lastCall.args[2]).to.deep.equal({ at: NOW, ok: true, residual: {} });
    expect(repo.markChecked.lastCall.args[4]).to.equal(undefined);
  });

  it('tombstone scrubbed per hook', async () => {
    answer({ state: 'done' });
    await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    expect(repo.markChecked.lastCall.args[3]).to.deep.equal(['contactEmail', 'phoneNumber', 'permanentAddress']);
    hooks.scrubTombstone = () => [];
    answer({ state: 'done' });
    await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    expect(repo.markChecked.lastCall.args[3]).to.deep.equal([]);
  });

  it('runs without Redis', async () => {
    deps.redis = () => null;
    answer({ state: 'done' });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
  });

  it('kept keys are not residual and go once erased', async () => {
    const afterErased = sinon.stub().resolves();
    hooks.keptKeys = () => ['o1/services/inheritance'];
    hooks.afterErased = afterErased;
    redisKeys = ['kv:o1/services/inheritance'];
    answer({ state: 'done' });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(afterErased.calledOnceWithExactly(ORG)).to.equal(true);
  });

  it('tells paid-cache tombstones from data', () => {
    expect(isPaidCacheTombstone('pc:deleted:{o1}', 'o1')).to.equal(true);
    expect(isPaidCacheTombstone('ns:pc:deleted:{o1:r1}', 'o1')).to.equal(true);
    expect(isPaidCacheTombstone('pc:deleted:{o10}', 'o1')).to.equal(false);
    expect(isPaidCacheTombstone('pc:val:{o1}', 'o1')).to.equal(false);
  });
});
