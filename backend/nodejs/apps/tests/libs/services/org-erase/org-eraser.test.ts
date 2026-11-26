import { expect } from 'chai';
import sinon from 'sinon';
import {
  DELETED_ORG_STATE,
  isPaidCacheTombstone,
  OrgEraser,
  orgPurgeResultKey,
  RESULT_WAIT_MS,
  type OrgEraserDeps,
} from '../../../../src/libs/services/org-erase/org-eraser';
import { defaultOrgEraseHooks, type OrgEraseHooks } from '../../../../src/libs/services/org-erase/hooks';
import type { OrgEraseRow } from '../../../../src/libs/repositories/org-erase/types';

const ORG = 'o1';
const NOW = new Date('2026-11-26T12:00:00Z');
const opts = { dryRun: false, mode: 'deleted' as const, state: DELETED_ORG_STATE };

describe('OrgEraser', () => {
  let kv: Map<string, unknown>;
  let order: string[];
  let repo: Record<string, sinon.SinonStub>;
  let redisKeys: string[];
  let hooks: OrgEraseHooks;
  let deps: OrgEraserDeps;

  const eraser = (): OrgEraser => new OrgEraser(deps);
  const org = (erase: Record<string, unknown> = {}): OrgEraseRow => ({ _id: ORG, isDeleted: true, erase });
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
      updateOrg: step('updateOrg'),
      deleteOrgDocs: step('deleteOrgDocs', { users: 2 }),
      countOrgDocs: sinon.stub().resolves({}),
      listUserEmails: step('listUserEmails', ['a@x.test']),
    };
    hooks = {
      ...defaultOrgEraseHooks(step('deleteOrgFiles')),
      extraDocs: step('extraDocs'),
      redisPatterns: () => ({ exact: ['balance:org_o1'], scan: ['edition:o1:*'] }),
    };
    deps = {
      repo: repo as never,
      kv: {
        get: async (key: string) => (kv.get(key) ?? null) as never,
        delete: async (key: string) => {
          kv.delete(key);
        },
      },
      redis: () => ({
        scan: async function* (pattern: string) {
          const re = new RegExp(`^${pattern.split('*').map((p) => p.replace(/[.+?^${}()|[\]\\]/g, '\\$&')).join('.*')}$`);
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

  it('request deletes files before publishing orgPurged', async () => {
    expect(await eraser().advance(org(), NOW, opts)).to.equal('requested');
    expect(order).to.deep.equal(['deleteOrgFiles', 'publish', 'updateOrg']);
    const publish = deps.publish as unknown as sinon.SinonStub;
    expect(publish.firstCall.args).to.deep.equal(['orgPurged', { orgId: ORG, dryRun: false, requestedAt: NOW.getTime() }]);
    expect(repo.updateOrg.firstCall.args).to.deep.equal([ORG, { set: { 'erase.requestedAt': NOW } }]);
  });

  it('a failed file delete asks nothing', async () => {
    hooks.deleteOrgFiles = sinon.stub().rejects(new Error('storage down'));
    let thrown = false;
    try {
      await eraser().advance(org(), NOW, opts);
    } catch {
      thrown = true;
    }
    expect(thrown).to.equal(true);
    expect((deps.publish as unknown as sinon.SinonStub).called).to.equal(false);
  });

  it('dry run publishes and writes nothing', async () => {
    const dry = { ...opts, dryRun: true };
    expect(await eraser().advance(org(), NOW, dry)).to.equal('requested');
    expect(order).to.deep.equal(['publish']);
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
    expect(repo.updateOrg.firstCall.args[1]).to.deep.equal({ set: { 'erase.requestedAt': NOW } });
    expect(kv.has(orgPurgeResultKey(ORG))).to.equal(false);
  });

  it('missing result re-requests after the wait', async () => {
    const requestedAt = new Date(NOW.getTime() - 60_000);
    expect(await eraser().advance(org({ requestedAt }), NOW, opts)).to.equal('waiting');
    expect(order).to.deep.equal([]);
    const old = new Date(NOW.getTime() - RESULT_WAIT_MS - 1);
    expect(await eraser().advance(org({ requestedAt: old }), NOW, opts)).to.equal('requested');
    expect(repo.updateOrg.firstCall.args[1]).to.deep.equal({
      set: { 'erase.requestedAt': NOW },
      inc: { 'erase.attempts': 1 },
    });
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
    redisKeys = ['balance:org_o1', 'edition:o1:x', 'ns:pipeshub:accessible_records:v1:user:o1:u1', 'ns:pc:deleted:{o1}', 'other:o2'];
    answer({ state: 'done', graph: 0, vector: 0, kv: 0 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('erased');
    expect(order.slice(0, 4)).to.deep.equal(['deleteOrgFiles', 'listUserEmails', 'extraDocs', 'deleteOrgDocs']);
    expect(redisKeys).to.deep.equal(['ns:pc:deleted:{o1}', 'other:o2']);
    const change = repo.updateOrg.lastCall.args[1];
    expect(change.set['erase.erasedAt']).to.equal(NOW);
    expect(change.set['erase.zeroCheck']).to.deep.equal({ at: NOW, ok: true, residual: {} });
    expect(kv.has(orgPurgeResultKey(ORG))).to.equal(false);
  });

  it('retained models are kept', async () => {
    hooks.retainedKinds = () => new Set(['Payment']);
    answer({ state: 'done' });
    await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    expect([...repo.deleteOrgDocs.firstCall.args[1]]).to.deep.equal(['Payment']);
    expect([...repo.countOrgDocs.firstCall.args[1]]).to.deep.equal(['Payment']);
  });

  it('residual clears requestedAt', async () => {
    repo.countOrgDocs.resolves({ conversations: 3 });
    answer({ state: 'done', graph: 2 });
    expect(await eraser().advance(org({ requestedAt: NOW }), NOW, opts)).to.equal('residual');
    const change = repo.updateOrg.lastCall.args[1];
    expect(change.set['erase.zeroCheck']).to.deep.include({ ok: false, residual: { graph: 2, 'docs:conversations': 3 } });
    expect(change.set).to.not.have.property('erase.erasedAt');
    expect(change.unset).to.deep.equal(['erase.requestedAt']);
  });

  it('tombstone scrubbed per hook', async () => {
    answer({ state: 'done' });
    await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    expect(repo.updateOrg.lastCall.args[1].unset).to.deep.equal(['contactEmail', 'phoneNumber', 'permanentAddress']);
    hooks.scrubTombstone = () => [];
    answer({ state: 'done' });
    await eraser().advance(org({ requestedAt: NOW }), NOW, opts);
    expect(repo.updateOrg.lastCall.args[1].unset).to.deep.equal([]);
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
