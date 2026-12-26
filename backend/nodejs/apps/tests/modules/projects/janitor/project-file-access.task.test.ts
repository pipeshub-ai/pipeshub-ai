import { expect } from 'chai';
import sinon from 'sinon';
import { getCurrentOrgId } from '../../../../src/libs/context/orgContext';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { setIdentityPort, type IdentityPort } from '../../../../src/libs/repositories/identity';
import { getProjectRepository } from '../../../../src/libs/repositories/project';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import {
  createProjectFileAccessTask,
  MARKED_A_RUN,
  NEVER_CHECKED_A_RUN,
} from '../../../../src/modules/projects/janitor/project-file-access.task';
import { silentLogger } from '../../../libs/services/janitor/fake-kv';

const [O1, O2] = ['a'.repeat(24), 'b'.repeat(24)] as [string, string];
const id = (n: number) => n.toString(16).padStart(24, '0');

describe('projectFileAccess janitor task', () => {
  /** The projects of each organization, with their note. */
  let projects: Record<string, Map<string, string | null>>;
  let check: sinon.SinonStub;

  const run = (cursor: Record<string, unknown> = {}, dryRun = false) =>
    createProjectFileAccessTask({} as never, check).runBatch({
      settings: resolveDataRetention({}, {}),
      task: { enabled: true, dryRun },
      cursor,
      attempts: new AttemptLedger({}, Date.now()),
      now: new Date(),
      logger: silentLogger(),
    });
  const checked = () => check.getCalls().map((c) => [c.args[1], c.args[2]]);

  beforeEach(() => {
    projects = { [O1]: new Map(), [O2]: new Map() };
    setIdentityPort({
      nextOrgId: async (after: string | null) => [O1, O2].find((o) => after === null || o > after) ?? null,
    } as unknown as IdentityPort);
    sinon.stub(getProjectRepository(), 'listAccessToCheck').callsFake(async (orgId, never, limit, afterId) => {
      expect(getCurrentOrgId(), 'as the organization it reads').to.equal(orgId);
      return [...projects[orgId]!]
        .filter(([p, mark]) => (never ? mark === null : !!mark) && (!afterId || p > afterId))
        .sort()
        .slice(0, limit)
        .map(([projectId, mark]) => ({ projectId, mark }));
    });
    check = sinon.stub().callsFake(async (_config, orgId, projectId, mark) => {
      expect(getCurrentOrgId()).to.equal(orgId);
      if (mark === null) projects[orgId]!.set(projectId, '');
      return 1;
    });
  });
  afterEach(() => {
    sinon.restore();
    setIdentityPort();
  });

  it('checks the noted projects and the ones never checked of every organization, each as its own', async () => {
    projects[O1]!.set(id(1), '1:x').set(id(2), '').set(id(3), null);
    projects[O2]!.set(id(4), '1:y');
    expect(await run()).to.deep.include({ processed: 3, deleted: 3, failed: 0, more: false, cursor: {} });
    expect(checked()).to.deep.equal([[O1, id(1)], [O1, id(3)], [O2, id(4)]]);
    expect(check.firstCall.args[3]).to.equal('1:x');
  });

  it('takes the projects from before in small lots, one run a minute, and each once', async () => {
    for (let i = 1; i <= 2 * NEVER_CHECKED_A_RUN + 5; i++) projects[i % 2 ? O1 : O2]!.set(id(i), null);
    const task = createProjectFileAccessTask({} as never, check);
    expect(task).to.include({ intervalMs: 60_000, leased: true, defaultEnabled: true, defaultDryRun: false });
    const lots: number[] = [];
    for (let i = 0; i < 4; i++) lots.push((await run()).processed);
    expect(lots).to.deep.equal([NEVER_CHECKED_A_RUN, NEVER_CHECKED_A_RUN, 5, 0]);
  });

  it('goes on where the last run ended, so that no project keeps others waiting', async () => {
    for (let i = 1; i <= MARKED_A_RUN + 2; i++) projects[O1]!.set(id(i), '1:x');
    projects[O2]!.set(id(900), '1:y');
    const first = await run();
    expect(first).to.deep.include({ processed: MARKED_A_RUN, cursor: { org: O1, after: id(MARKED_A_RUN) } });
    check.resetHistory();
    const second = await run(first.cursor);
    expect(checked()).to.deep.equal([[O1, id(MARKED_A_RUN + 1)], [O1, id(MARKED_A_RUN + 2)], [O2, id(900)]]);
    expect(second.cursor).to.deep.equal({});
  });

  it('one failure holds up nothing, three in a row end the run, and the next one goes on after them', async () => {
    for (let i = 1; i <= 6; i++) projects[O1]!.set(id(i), '1:x');
    const works = check;
    check = sinon.stub().callsFake((...args: unknown[]) => works(...args));
    check.onCall(0).rejects(new Error('refused'));
    expect(await run()).to.deep.include({ processed: 6, failed: 1 });
    check = sinon.stub().rejects(new Error('down'));
    const down = await run();
    expect(down).to.deep.include({ processed: 3, failed: 3, more: false, cursor: { org: O1, after: id(3) } });
  });

  it('changes nothing in a dry run', async () => {
    projects[O1]!.set(id(1), '1:x');
    await run({}, true);
    expect(check.called).to.equal(false);
  });
});
