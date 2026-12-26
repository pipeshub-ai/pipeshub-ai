/**
 * OWD-16 (SEC-AZ-04): a workspace belongs to one principal. In a shared
 * conversation with collaborator turns on, the session's workspace
 * (`ws:{sessionId}`) is its owner's; a collaborator's run, and every child it
 * spawns, reaches only the collaborator's own workspace and its forks.
 * Node's workspace routes enforce it whatever a worker asks for.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import {
  InMemoryWorkspaceKeyStore,
  InMemoryWorkspaceRepository,
  InMemoryWorkspaceWriterStore,
} from '../../../src/modules/agent-harness/adapters/in-memory-workspace-store';
import { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { SessionWorkspaceKeys } from '../../../src/modules/agent-harness/application/session-workspace-keys';
import { WorkspaceService } from '../../../src/modules/agent-harness/application/workspace-service';
import { AttemptClaims } from '../../../src/modules/agent-harness/domain/authority';
import { childRunDocument } from '../../../src/modules/agent-harness/domain/child-runs';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import {
  childForkId,
  childForkOf,
  principalWorkspaceId,
  WorkspaceFileEntry,
  withheldWorkspaceId,
  workspaceOfPrincipal,
} from '../../../src/modules/agent-harness/domain/workspace';
import { dataKeyRing } from './support/data-protection';
import { workspaceCode } from './support/workspace-repository-contract';

interface PrincipalCase {
  name: string;
  sessionRole?: 'owner' | 'collaborator';
  pinnedHistory: boolean;
  childRunId?: string;
  workspaceId: string;
}

const VECTORS = JSON.parse(
  readFileSync(
    path.resolve(__dirname, '../../../../../../contracts/harness/vectors/principal-workspace.json'),
    'utf8',
  ),
) as { cases: PrincipalCase[] };

const OWNER_WS = 'ws:s1';
const MINE = 'ws:s1:p:u2';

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
  sessionRole?: 'owner' | 'collaborator',
  parent?: HarnessRun['parent'],
): HarnessRun =>
  ({
    runId,
    orgId: 'org-1',
    sessionId: 's1',
    actorId,
    ...(sessionRole !== undefined ? { sessionRole } : {}),
    ...(parent !== undefined ? { parent } : {}),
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

describe('OWD-16 per-principal workspaces in a shared conversation', () => {
  let runs: Map<string, HarnessRun>;
  let repository: InMemoryWorkspaceRepository;
  let service: WorkspaceService;
  let lines: Array<[string, Record<string, unknown>]>;
  const owner = run('run-owner', 'u1', 'owner');
  const collaborator = run('run-collab', 'u2', 'collaborator');

  beforeEach(() => {
    runs = new Map();
    lines = [];
    const at = (message: string, meta: Record<string, unknown> = {}) => {
      lines.push([message, meta]);
    };
    const logger: HarnessLogger = { debug: at, info: at, warn: at, error: at };
    const ring = dataKeyRing();
    repository = new InMemoryWorkspaceRepository();
    service = new WorkspaceService({
      runs: {
        get: async (orgId, runId) => runs.get(`${orgId}/${runId}`) ?? null,
      },
      repository,
      cipher: ring.cipher,
      keys: new SessionWorkspaceKeys({
        store: new InMemoryWorkspaceKeyStore(),
        cipher: ring.cipher,
        logger,
        now: () => 42,
      }),
      writers: new InMemoryWorkspaceWriterStore(),
      logger,
      now: () => 1_000,
    });
    for (const r of [owner, collaborator]) runs.set(`org-1/${r.runId}`, r);
  });

  const commit = (r: HarnessRun, workspaceId: string, base = 0) =>
    service.commit(claims(r), workspaceId, {
      baseRevision: base,
      reason: 'autosave',
      changes: { upserts: [file('notes.txt', r.actorId)], deletes: [] },
    });

  it("OWD-16: a collaborator's run cannot read or write the owner's ws:{sessionId}", async () => {
    await commit(owner, OWNER_WS);
    expect(await workspaceCode(service.head(claims(collaborator), OWNER_WS))).to.equal(
      'WORKSPACE_FORBIDDEN',
    );
    expect(await workspaceCode(commit(collaborator, OWNER_WS, 1))).to.equal(
      'WORKSPACE_FORBIDDEN',
    );
    expect(
      await workspaceCode(
        service.fork(claims(collaborator), OWNER_WS, {
          atRevision: 1,
          forkId: `${MINE}:fork:c9`,
        }),
      ),
    ).to.equal('WORKSPACE_FORBIDDEN');
    const refused = lines.find(([message]) => message === 'workspace.refused');
    expect(refused?.[1]).to.include({ reason: 'other_principal' });
    expect(JSON.stringify(refused?.[1])).to.not.contain('notes.txt');
  });

  it('OWD-16: the collaborator works in their own workspace, which the owner cannot reach', async () => {
    const mine = await commit(collaborator, MINE);
    expect(mine.revision).to.equal(1);
    expect((await service.head(claims(collaborator), MINE)).files).to.have.length(1);
    expect(await workspaceCode(service.head(claims(owner), MINE))).to.equal(
      'WORKSPACE_FORBIDDEN',
    );
    expect(await service.head(claims(owner), OWNER_WS)).to.include({ revision: 0 });
  });

  it("OWD-16: a collaborator's child inherits the role and writes only its own fork of their workspace", async () => {
    const child = childRunDocument(
      collaborator,
      {
        childRunId: 'c1',
        invocationId: 'inv-1',
        requestHash: 'sha256:x',
        input: { query: 'q' } as never,
      } as never,
      1_000,
      { digest: (_org: string, key: string) => key },
    );
    expect(child).to.include({ actorId: 'u2', sessionRole: 'collaborator' });
    const forkId = childForkOf(MINE, 'c1');
    expect(forkId).to.equal('ws:s1:p:u2:fork:c1');
    const running = { ...child, status: 'running', workerId: 'worker-1', attemptId: 'attempt-c1', fence: 1 } as HarnessRun;
    runs.set('org-1/c1', running);
    await commit(collaborator, MINE);
    await service.fork(claims(collaborator), MINE, { atRevision: 1, forkId });
    expect((await commit(running, forkId, 1)).revision).to.equal(2);
    for (const other of [OWNER_WS, childForkId('s1', 'c1'), MINE]) {
      expect(await workspaceCode(commit(running, other, 1))).to.equal('WORKSPACE_FORBIDDEN');
    }
  });

  it('a run whose history leaves answers out reaches no file of an earlier turn, only a workspace of its own', () => {
    const KEY = 'a'.repeat(32);
    for (const [of, ownId] of [[run('r1', 'u1', 'owner'), 'ws:s1:p:u1'], [run('r2', 'u2', 'collaborator'), MINE]] as const) {
      const principal = { ...of, historyWithheld: true as const, withheldKey: KEY };
      const workspace = withheldWorkspaceId(principal, KEY);
      expect(workspace).to.equal(`${ownId}:fork:withheld-${KEY}`);
      expect(workspaceOfPrincipal(principal, workspace)).to.equal(true);
      for (const other of [OWNER_WS, ownId, `${ownId}:fork:c1`, `${ownId}:fork:withheld-${'b'.repeat(32)}`, 'ws:s1:p:u9', 'ws:s1:fork:c1', `ws:s1:p:u9:fork:withheld-${KEY}`, 'ws:s2'])
        expect(workspaceOfPrincipal(principal, other), other).to.equal(false);
      // The skills it runs with are kept under its person's workspace, whatever it leaves out.
      expect(workspaceOfPrincipal(principal, `${ownId}:skills:${'ab'.repeat(32)}`)).to.equal(true);
      for (const other of [`${ownId}:skills:notahex`, `ws:s1:p:u9:skills:${'ab'.repeat(32)}`])
        expect(workspaceOfPrincipal(principal, other), other).to.equal(false);
    }
  });

  it("its children work on forks of that workspace, and none of its tree reaches a fork an earlier run's child made", async () => {
    const child = (runId: string, parent: string): HarnessRun => {
      const made = run(runId, 'u1', 'owner', { runId: parent, invocationId: 'i', depth: 1 });
      runs.set(`org-1/${runId}`, made);
      return made;
    };
    const pinned = { ...owner, requires: { foldVersion: 1, features: ['pinned_history'] } } as HarnessRun;
    const root = (runId: string, over: Partial<HarnessRun>): HarnessRun => {
      const made = { ...pinned, runId, attemptId: `attempt-${runId}`, ...over } as HarnessRun;
      runs.set(`org-1/${runId}`, made);
      return made;
    };
    const own = 'ws:s1:p:u1';
    // Two earlier runs of the same person: one whose host pinned its history, one that left something else out.
    const before = root('before', {});
    await commit(before, own);
    await service.forkForChild(claims(before), own, childForkOf(own, 'c-before'));
    const other = root('other', { historyWithheld: true, withheldKey: 'k0' });
    const otherWs = withheldWorkspaceId(other, 'k0');
    await commit(other, otherWs);
    await service.forkForChild(claims(other), otherWs, childForkOf(otherWs, 'c-other'));

    const withheld = root('withheld', { historyWithheld: true, withheldKey: 'k1' });
    const mine = withheldWorkspaceId(withheld, 'k1');
    await commit(withheld, mine);
    const kid = child('kid', 'withheld');
    const kidFork = childForkOf(mine, 'kid');
    await service.forkForChild(claims(withheld), mine, kidFork);
    expect((await commit(kid, kidFork, 1)).revision).to.equal(2);
    // A child's own child, forked from the fork, reads it and its parent merges it.
    const grand = child('grand', 'kid');
    const grandFork = childForkOf(kidFork, 'grand');
    await service.forkForChild(claims(kid), kidFork, grandFork);
    expect((await service.head(claims(grand), grandFork)).files).to.have.length(1);
    await service.merge(claims(kid), kidFork, { forkId: grandFork, mergeKey: 'merge-grand' });

    for (const reader of [withheld, kid, grand])
      for (const lost of [OWNER_WS, own, otherWs, childForkOf(own, 'c-before'), childForkOf(own, 'c-other')])
        expect(await workspaceCode(service.head(claims(reader), lost)), `${reader.runId} ${lost}`).to.equal('WORKSPACE_FORBIDDEN');
  });

  it('a fork that is made while a run binds it is judged by what it was forked from', async () => {
    const pinned = (runId: string, over: Partial<HarnessRun>): HarnessRun => {
      const made = { ...owner, requires: { foldVersion: 1, features: ['pinned_history'] }, runId, attemptId: `attempt-${runId}`, ...over } as HarnessRun;
      runs.set(`org-1/${runId}`, made);
      return made;
    };
    const own = 'ws:s1:p:u1';
    const before = pinned('before', {});
    await commit(before, own);
    const fork = childForkOf(own, 'c-before');
    await service.forkForChild(claims(before), own, fork);
    const withheld = pinned('withheld', { historyWithheld: true, withheldKey: 'k1' });
    const mine = withheldWorkspaceId(withheld, 'k1');
    await commit(withheld, mine);
    const mineFork = childForkOf(mine, 'c-mine');
    await service.forkForChild(claims(withheld), mine, mineFork);
    const head = sinon.stub(repository, 'head').callThrough();
    // Not there yet as the run binds it, there as its files are read.
    for (const [id, expected] of [[fork, 'WORKSPACE_FORBIDDEN'], [mineFork, undefined]] as const) {
      head.withArgs('org-1', id).callThrough().onFirstCall().resolves(null);
      const code = await service.head(claims(withheld), id).then(() => undefined, (error: { code?: string }) => error.code);
      expect(code, id).to.equal(expected);
    }
    head.restore();
  });

  for (const vector of VECTORS.cases) {
    it(`names the workspace the worker names: ${vector.name}`, () => {
      const root = principalWorkspaceId({
        sessionId: 's1',
        actorId: 'u2',
        ...(vector.sessionRole !== undefined ? { sessionRole: vector.sessionRole } : {}),
        ...(vector.pinnedHistory ? { requires: { features: ['pinned_history'] } } : {}),
      });
      expect(vector.childRunId === undefined ? root : childForkOf(root, vector.childRunId)).to.equal(vector.workspaceId);
    });
  }

  it("a collaborator's run and its child store the skills they run with under their own workspace, never the owner's", async () => {
    const child = run('c1', 'u2', 'collaborator', { runId: 'run-collab', invocationId: 't1.0', depth: 1 } as never);
    runs.set('org-1/c1', child);
    const seed = (r: HarnessRun, workspaceId: string) =>
      service.commit(claims(r), workspaceId, {
        baseRevision: 0,
        reason: 'seed',
        changes: { upserts: [file('SKILL.md', 'x')], deletes: [] },
      });
    const [one, two] = ['ab'.repeat(32), 'cd'.repeat(32)];
    expect((await seed(collaborator, `${MINE}:skills:${one}`)).revision).to.equal(1);
    expect((await service.head(claims(child), `${MINE}:skills:${one}`)).revision).to.equal(1);
    expect((await seed(child, `${MINE}:skills:${two}`)).revision).to.equal(1);
    for (const [r, target] of [
      [collaborator, `${OWNER_WS}:skills:${one}`],
      [child, `${OWNER_WS}:skills:${one}`],
      [child, `ws:s1:p:u3:skills:${one}`],
      [child, `ws:s2:p:u2:skills:${one}`],
      [child, `${MINE}:skills:notahex`],
    ] as const) {
      expect(await workspaceCode(seed(r, target)), target).to.equal('WORKSPACE_FORBIDDEN');
    }
  });

  describe('F3: a group chat turn whose history the host pinned', () => {
    // The chat's owner changed (u1 to u3): the session's workspace holds what u1's runs fetched under u1's access.
    const pinned = { ...run('run-pinned', 'u3', 'owner'), requires: { foldVersion: 1, features: ['pinned_history'] } } as HarnessRun;
    const NEW_OWNERS = 'ws:s1:p:u3';

    beforeEach(() => runs.set(`org-1/${pinned.runId}`, pinned));

    it("works in its asker's own workspace, the owner's too, as the worker names it", () => {
      expect(principalWorkspaceId(pinned)).to.equal(NEW_OWNERS);
      expect(principalWorkspaceId({ ...pinned, sessionRole: 'collaborator' })).to.equal(NEW_OWNERS);
    });

    it("never reads or writes the session's workspace, which today's loop (no session workspace) shows nobody", async () => {
      await commit(owner, OWNER_WS);
      expect(await workspaceCode(commit(pinned, OWNER_WS, 1))).to.equal('WORKSPACE_FORBIDDEN');
      expect(await workspaceCode(commit(pinned, childForkId('s1', 'c9')))).to.equal('WORKSPACE_FORBIDDEN');
      expect((await commit(pinned, NEW_OWNERS)).revision).to.equal(1);
    });

    it("its child forks the asker's own workspace and writes only that fork", async () => {
      const child = childRunDocument(
        pinned,
        { childRunId: 'c2', invocationId: 'inv-2', requestHash: 'sha256:y', input: { query: 'q' } as never } as never,
        1_000,
        { digest: (_org: string, key: string) => key },
      );
      const running = { ...child, status: 'running', workerId: 'worker-1', attemptId: 'attempt-c2', fence: 1 } as HarnessRun;
      runs.set('org-1/c2', running);
      await commit(pinned, NEW_OWNERS);
      const forkId = childForkOf(principalWorkspaceId(pinned), 'c2');
      expect(forkId).to.equal('ws:s1:p:u3:fork:c2');
      await service.fork(claims(pinned), NEW_OWNERS, { atRevision: 1, forkId });
      expect((await commit(running, forkId, 1)).revision).to.equal(2);
      for (const other of [NEW_OWNERS, OWNER_WS, MINE]) {
        expect(await workspaceCode(commit(running, other, 1)), other).to.equal('WORKSPACE_FORBIDDEN');
      }
    });

    it("its child, whose stores rebuild its requirements without pinned_history, never reads the session's workspace", async () => {
      await commit(owner, OWNER_WS);
      const child = childRunDocument(
        pinned,
        { childRunId: 'c3', invocationId: 'inv-3', requestHash: 'sha256:z', input: { query: 'q' } as never } as never,
        1_000,
        { digest: (_org: string, key: string) => key },
      );
      // As the Mongo and PostgreSQL child stores admit it: the child's own features, not its parent's pin.
      const running = {
        ...child,
        requires: { foldVersion: 1, features: ['child_runs'] },
        status: 'running',
        workerId: 'worker-1',
        attemptId: 'attempt-c3',
        fence: 1,
      } as HarnessRun;
      runs.set('org-1/c3', running);
      // The pinned parent cannot read it; neither can its child.
      expect(await workspaceCode(service.head(claims(pinned), OWNER_WS))).to.equal('WORKSPACE_FORBIDDEN');
      expect(await workspaceCode(service.head(claims(running), OWNER_WS))).to.equal('WORKSPACE_FORBIDDEN');
      expect(await workspaceCode(service.head(claims(running), childForkId('s1', 'c9')))).to.equal('WORKSPACE_FORBIDDEN');
      // A parent the store no longer holds: the child is refused the session's all the same.
      const orphan = { ...running, runId: 'c4', attemptId: 'attempt-c4', parent: { runId: 'gone', invocationId: 'i', depth: 1 } } as HarnessRun;
      runs.set('org-1/c4', orphan);
      expect(await workspaceCode(service.head(claims(orphan), OWNER_WS))).to.equal('WORKSPACE_FORBIDDEN');
      // A child of the owner's unpinned run still reads the session's, as before.
      const ownersChild = { ...running, runId: 'c5', attemptId: 'attempt-c5', parent: { runId: owner.runId, invocationId: 'i', depth: 1 } } as HarnessRun;
      runs.set('org-1/c5', ownersChild);
      expect((await service.head(claims(ownersChild), OWNER_WS))).to.not.equal(null);
    });

    it("a child's own child merge is found under the asker's workspace, where the child forked it", async () => {
      const child = childRunDocument(
        pinned,
        { childRunId: 'c8', invocationId: 'inv-8', requestHash: 'sha256:c8', input: { query: 'q' } as never } as never,
        1_000,
        { digest: (_org: string, key: string) => key },
      );
      // As the child stores admit it: its own features, never its parent's pin.
      const running = {
        ...child,
        requires: { foldVersion: 1, features: ['child_runs'] },
        status: 'running',
        workerId: 'worker-1',
        attemptId: 'attempt-c8',
        fence: 1,
      } as HarnessRun;
      runs.set('org-1/c8', running);
      await commit(pinned, NEW_OWNERS);
      const childFork = childForkOf(principalWorkspaceId(pinned), 'c8');
      await service.fork(claims(pinned), NEW_OWNERS, { atRevision: 1, forkId: childFork });
      // The child's own child forks the child's fork (`childForkOf` of its pinned workspace), and merges back.
      const grandFork = childForkOf(childFork, 'g1');
      expect(grandFork).to.equal('ws:s1:p:u3:fork:g1');
      await service.forkForChild(claims(running), childFork, grandFork);
      await service.merge(claims(running), childFork, { forkId: grandFork, mergeKey: 'merge-g1' });
      expect(await service.childMerge(running, 'g1')).to.not.equal(null);
      // An unpinned owner's tree is looked up under the session's, as before.
      expect(await service.childMerge(owner, 'g1')).to.equal(null);
    });

    it('a root a store holds with `parent: null` is a root: it reads, and a child walks up to it', async () => {
      await commit(owner, OWNER_WS);
      const nullRoot = { ...run('run-null', 'u1', 'owner'), parent: null } as unknown as HarnessRun;
      runs.set('org-1/run-null', nullRoot);
      expect(await service.head(claims(nullRoot), OWNER_WS)).to.not.equal(null);
      const child = { ...run('c6', 'u1', 'owner', { runId: 'run-null', invocationId: 'i', depth: 1 }) } as HarnessRun;
      runs.set('org-1/c6', child);
      expect(await service.head(claims(child), OWNER_WS)).to.not.equal(null);
      // The same under a pinned root held with `parent: null`: refused.
      const pinnedNull = { ...pinned, runId: 'run-pinned-null', attemptId: 'attempt-run-pinned-null', parent: null } as unknown as HarnessRun;
      runs.set('org-1/run-pinned-null', pinnedNull);
      const pinnedChild = { ...run('c7', 'u3', 'owner', { runId: 'run-pinned-null', invocationId: 'i', depth: 1 }) } as HarnessRun;
      runs.set('org-1/c7', pinnedChild);
      expect(await workspaceCode(service.head(claims(pinnedChild), OWNER_WS))).to.equal('WORKSPACE_FORBIDDEN');
    });
  });

  it("OWD-16: the owner's ids are unchanged, and match the worker's (harness_core.workspace.forks)", () => {
    expect(principalWorkspaceId({ sessionId: 's1', actorId: 'u1' })).to.equal('ws:s1');
    expect(principalWorkspaceId({ sessionId: 's1', actorId: 'u1', sessionRole: 'owner' })).to.equal('ws:s1');
    expect(principalWorkspaceId({ sessionId: 's1', actorId: 'u2', sessionRole: 'collaborator' })).to.equal(MINE);
    expect(childForkOf('ws:s1:fork:c0', 'c1')).to.equal(childForkId('s1', 'c1'));
    const cases: Array<[string, boolean, boolean]> = [
      ['ws:s1', true, false],
      ['ws:s1:fork:c1', true, false],
      ['ws:s1:p:u2', false, true],
      ['ws:s1:p:u2:fork:c1', false, true],
      ['ws:s1:p:u3', false, false],
      ['ws:s1:p:u2x', false, false],
      ['ws:s2', false, false],
      // The owner's own beside the session's: a pinned turn of theirs worked there.
      ['ws:s1:p:u1', true, false],
      ['ws:s1:p:u1:fork:c1', true, false],
    ];
    for (const [workspaceId, ownerReaches, collaboratorReaches] of cases) {
      expect(workspaceOfPrincipal({ sessionId: 's1', actorId: 'u1' }, workspaceId), workspaceId).to.equal(ownerReaches);
      expect(
        workspaceOfPrincipal({ sessionId: 's1', actorId: 'u2', sessionRole: 'collaborator' }, workspaceId),
        workspaceId,
      ).to.equal(collaboratorReaches);
    }
  });
});
