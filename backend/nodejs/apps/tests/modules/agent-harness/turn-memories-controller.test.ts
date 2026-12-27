/** ADR-MEM-03 D2: `GET …/runs/:runId/memories` answers what the turn kept, to the run's own person only. */
import { expect } from 'chai';
import { TurnMemoriesController } from '../../../src/modules/agent-harness/transport/turn-memories-controller';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { HarnessNotFoundError } from '../../../src/modules/agent-harness/domain/errors';

const RUN = { orgId: 'o1', runId: 'run-1', sessionId: 'ses-1', actorId: 'alice' } as HarnessRun;

const call = async (audience: 'owner' | 'shared', found = true) => {
  const asked: string[] = [];
  const controller = new TurnMemoriesController(
    {
      streamAccess: async (scope, runId) => {
        asked.push(`${scope.orgId}/${scope.actorId}/${scope.sessionId}/${runId}`);
        if (!found) throw new HarnessNotFoundError();
        return { run: RUN, access: { audience } } as never;
      },
    },
    { savedInTurn: async () => ({ saved: 2, waiting: 1, settling: 0 }) },
    'chat',
  );
  const answer: { status?: number; body?: unknown; headers: Record<string, string> } = { headers: {} };
  let passed: unknown;
  const res = {
    setHeader: (name: string, value: string) => { answer.headers[name] = value; },
    status: (code: number) => { answer.status = code; return res; },
    json: (body: unknown) => { answer.body = body; return res; },
  };
  await controller.read(
    { user: { orgId: 'o1', userId: 'alice' }, params: { sessionId: 'ses-1', runId: 'run-1' } } as never,
    res as never,
    (error?: unknown) => { passed = error; },
  );
  return { answer, passed, asked };
};

describe('ADR-MEM-03 D2: a turn\'s memories, read by its own person', () => {
  it('the run\'s owner reads the counts, never cached', async () => {
    const { answer, passed, asked } = await call('owner');
    expect(passed).to.equal(undefined);
    expect(asked).to.deep.equal(['o1/alice/ses-1/run-1']);
    expect(answer).to.deep.include({ status: 200, body: { saved: 2, waiting: 1, settling: 0 } });
    expect(answer.headers['Cache-Control']).to.equal('no-store');
  });

  it('anyone else in the conversation, or a run that is not there, is a not-found', async () => {
    for (const [audience, found] of [['shared', true], ['owner', false]] as const) {
      const { answer, passed } = await call(audience, found);
      expect(answer.status).to.equal(undefined);
      expect((passed as { statusCode?: number }).statusCode).to.equal(404);
    }
  });
});
