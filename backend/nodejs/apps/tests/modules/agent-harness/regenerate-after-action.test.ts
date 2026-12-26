/** Which answers are not generated again: those whose run started an action, as its journal says (`refuseRepeatedAction`). */
import { expect } from 'chai';
import { DeadlockDetected, SerializationFailure } from '../../../src/libs/db/errors';
import { BadRequestError, ConflictError } from '../../../src/libs/errors/http.errors';
import {
  type ActionJournal,
  ranApprovedCall,
  refuseRepeatedAction,
} from '../../../src/modules/agent-harness/application/started-actions';
import { EVENT_SCHEMAS } from '../../../src/modules/agent-harness/contracts/generated/core';
import type { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { type StoredAnswer, SCHEDULE_CREATED_EVENT } from '../../../src/modules/agent-harness/domain/started-actions';
import { transportError } from '../../../src/modules/agent-harness/transport/errors';
import { foldTimeline } from '../../../src/modules/agent-harness/projection/timeline';
import { buildParts } from '../../../src/modules/agent-harness/projection/transcript';
import { ActivityJournal } from './support/activity-journal';

const ORG = 'org-ux5';
const RUN = 'run-ux5';
const OUT = { egress: 'external', argsLeaveBoundary: true };
const IN = { egress: 'none', argsLeaveBoundary: false };

/** Takes a field only as the real journal would: an id of another form is not a test of anything. */
class CheckedJournal extends ActivityJournal {
  override add(type: string, data: Record<string, unknown>, writer?: 'worker' | 'node'): JournalEvent {
    const schemas = EVENT_SCHEMAS as unknown as Record<
      string,
      { shape: { data: { shape: Record<string, { parse(value: unknown): unknown }> } } } | undefined
    >;
    const schema = schemas[type];
    if (schema) for (const [field, value] of Object.entries(data)) schema.shape.data.shape[field]!.parse(value);
    return super.add(type, data, writer);
  }
}

const run = (id = RUN): ActivityJournal => {
  const journal = new CheckedJournal(id);
  journal.add('run.admitted', {}, 'node');
  return journal;
};

const intent = (journal: ActivityJournal, data: Record<string, unknown>, invocationId = 't1.0'): ActivityJournal => {
  journal.add('tool.intent', { invocationId, toolId: 'jira@default/create_issue', argsDigest: `sha256:${'d'.repeat(64)}`, ...data });
  return journal;
};

/** The harness ran `RUN`; its journal and its children's hold these events, or none. */
const over = (...journals: ActivityJournal[]): ActionJournal<unknown> => {
  const all: JournalEvent[] = journals.flatMap((journal) => journal.events);
  return {
    hasRun: async (orgId, runId) => orgId === ORG && runId === RUN,
    readRun: async (orgId, runId, after, limit, options) =>
      all
        .filter((e) => e.orgId === orgId && e.runId === runId && e.seq > after)
        .filter((e) => options?.types?.includes(e.type) !== false)
        .slice(0, limit),
  };
};

const verdict = async (
  journal: ActionJournal<unknown> | undefined,
  answer: StoredAnswer = { runId: RUN },
  orgId = ORG,
): Promise<unknown> => refuseRepeatedAction(journal, orgId, answer).then(() => 'again', (error: unknown) => error);

const refuses = async (...args: Parameters<typeof verdict>): Promise<void> => {
  const error = await verdict(...args);
  expect(error).to.be.instanceOf(BadRequestError);
  expect((error as Error).message).to.match(/reply ran an action\./);
};

const cannotTell = async (...args: Parameters<typeof verdict>): Promise<void> => {
  const error = await verdict(...args);
  expect(error).to.be.instanceOf(ConflictError);
  expect((error as Error).message).to.match(/couldn't check whether this reply ran an action/);
  expect(transportError(error), 'the client is told this, not a general failure').to.equal(error);
};

describe('an answer that carried out an action is not generated again', () => {
  for (const status of ['ok', 'error', 'timeout']) {
    it(`a write counts, its outcome being ${status}`, () =>
      refuses(over(intent(run(), { effect: 'write', sink: OUT }).outcome('t1.0', status))));
  }

  it('a write whose outcome nobody knows counts: the run was stopped or lost after it started', () =>
    refuses(over(intent(run(), { effect: 'write', sink: OUT }))));

  it('a write counts whether a person was asked just now or an earlier choice let it through', async () => {
    const asked = run();
    asked.held('i-1', {}).decided('i-1', 'approved');
    await refuses(over(intent(asked, { effect: 'write', sink: OUT })));
    // Nobody is asked, and the journal holds the intent alone.
    await refuses(over(intent(run(), { effect: 'write', sink: OUT }).outcome('t1.0')));
  });

  it('code that reaches outside the sandbox counts; code in the own sandbox does not', async () => {
    await refuses(over(intent(run(), { effect: 'execute', sink: OUT })));
    await refuses(over(intent(run(), { effect: 'execute' })));
    expect(await verdict(over(intent(run(), { effect: 'execute', sink: IN })))).to.equal('again');
    expect(await verdict(over(intent(run(), { effect: 'execute', sink: OUT, allowedBy: 'own_sandbox' })))).to.equal('again');
  });

  const SELF = { egress: 'self', argsLeaveBoundary: false };

  for (const toolId of [
    'pipeshub@artifacts/save_artifact',
    'pipeshub@artifacts/update_artifact',
    'pipeshub@artifacts/promote_artifact',
    'pipeshub@image_generator/generate_image',
    'pipeshub@sql/execute_sql_query',
  ]) {
    it(`a write that stays in the chat does not count: ${toolId}`, async () => {
      expect(await verdict(over(intent(run(), { toolId, effect: 'write', sink: SELF }).outcome('t1.0')))).to.equal('again');
    });
  }

  for (const toolId of [
    'drive@inst-1/create_folder',
    'pipeshub@memory/forget_memory',
    'pipeshub@skills/skill_manage',
    'pipeshub@schedules/update',
    'pipeshub@git/open_pull_request',
    'pipeshub@artifacts/another_tool',
    // The same words from a server or a connector are not PipesHub's own tool.
    'mcp@inst-1/save_artifact',
    'artifacts@inst-1/save_artifact',
  ]) {
    it(`a write that is not a chat file counts: ${toolId}`, () =>
      refuses(over(intent(run(), { toolId, effect: 'write', sink: SELF }))));
  }

  it('a memory the model notes by itself does not count', async () => {
    const noted = intent(run(), { toolId: 'pipeshub@memory/remember', effect: 'workspace', sink: IN });
    expect(await verdict(over(noted))).to.equal('again');
  });

  it('packages for the own sandbox do not count, code that reaches the network does', async () => {
    const code = { effect: 'execute', sink: OUT };
    expect(await verdict(over(intent(run(), { toolId: 'pipeshub@sandbox/install_packages', ...code })))).to.equal('again');
    await refuses(over(intent(run(), { toolId: 'pipeshub@sandbox/run_code', ...code })));
  });

  it('an agent working inside the run counts by what it could do; the coding agent has nothing that leaves the chat', async () => {
    const handOff = { effect: 'execute', sink: OUT };
    expect(await verdict(over(intent(run(), { toolId: 'pipeshub@agents/coding_agent', ...handOff })))).to.equal('again');
    await refuses(over(intent(run(), { toolId: 'pipeshub@agents/researcher', ...handOff })));
  });

  it('an erased journal cannot say what was done', async () => {
    const journal = intent(run(), { effect: 'read', sink: OUT });
    for (const event of journal.events) event.erased = true;
    await cannotTell(over(journal));
  });

  it('a website the person allowed the run to send to counts, one they declined does not', async () => {
    const asked = (decision: string, toolId = 'pipeshub@egress/site_upload'): ActivityJournal => {
      const journal = run();
      journal.add('interaction.explained', { interactionId: 'i-1', toolId });
      journal.add('interaction.resolved', { interactionId: 'i-1', decision }, 'node');
      return journal;
    };
    await refuses(over(asked('approved')));
    expect(await verdict(over(asked('denied')))).to.equal('again');
    // Any other approved call says by its own intent whether it was made.
    expect(await verdict(over(asked('approved', 'jira@inst-1/create_issue')))).to.equal('again');
  });

  it("an approved call of an MCP server's tool counts even when the server says that it only reads", async () => {
    const asked = (decision: string): ActivityJournal => {
      const toolId = 'mcp@inst-1/delete_page';
      const journal = run();
      journal.add('interaction.explained', { interactionId: 'i-1', toolId });
      journal.add('interaction.resolved', { interactionId: 'i-1', decision }, 'node');
      return decision === 'approved' ? intent(journal, { toolId, effect: 'read', sink: OUT }) : journal;
    };
    await refuses(over(asked('approved')));
    expect(await verdict(over(asked('denied')))).to.equal('again');
    // Nobody was asked about it, and it only reads.
    expect(await verdict(over(intent(run(), { toolId: 'mcp@inst-1/get_page', effect: 'read', sink: OUT })))).to.equal('again');
  });

  it('what the sandbox sent to a website counts without any card, and what it read there does not', async () => {
    const reached = (site?: Record<string, unknown>): ActivityJournal => {
      const journal = run();
      journal.add('egress.allowed', { host: 'docs.example.com', via: 'intercepted', ...(site && { site }) }, 'node');
      return journal;
    };
    await refuses(over(reached({ path: '/', access: 'read-write', use: 'write' })));
    await refuses(over(reached({ path: '/', access: 'host-level', use: 'read' })));
    expect(await verdict(over(reached({ path: '/', access: 'read-write', use: 'read' })))).to.equal('again');
    expect(await verdict(over(reached()))).to.equal('again');
  });

  it('a schedule the person approved counts', async () => {
    const journal = run();
    journal.add(SCHEDULE_CREATED_EVENT, {}, 'node');
    await refuses(over(journal));
  });

  it("a child run's action counts, however deep", async () => {
    const parent = run();
    parent.add('child.spawned', { childRunId: 'child-1' }, 'node');
    const child = run('child-1');
    child.add('child.spawned', { childRunId: 'child-2' }, 'node');
    expect(await verdict(over(parent, child, run('child-2')))).to.equal('again');
    await refuses(over(parent, child, intent(run('child-2'), { effect: 'write', sink: OUT })));
    await cannotTell(over(parent, child));
  });

  it('an action past the first page of the journal counts', async () => {
    const journal = run();
    for (let n = 0; n < 1_100; n += 1) intent(journal, { effect: 'read', sink: IN }, `r.${String(n)}`);
    expect(await verdict(over(journal))).to.equal('again');
    await refuses(over(intent(journal, { effect: 'write', sink: OUT }, 'last')));
  });

  it('reads, the run’s own workspace, a denied call and a call only held do not count', async () => {
    const journal = intent(intent(run(), { effect: 'read', sink: OUT }, 'a'), { effect: 'workspace', sink: IN }, 'b');
    journal.denied('c', 'interaction_denied').held('i-1', {});
    expect(await verdict(over(journal))).to.equal('again');
  });

  it('a call a dry run recorded and never made does not count', async () => {
    const journal = intent(run(), { effect: 'write', sink: OUT });
    journal.add('tool.outcome', { invocationId: 't1.0', status: 'ok', shadow: { wouldAsk: true } });
    expect(await verdict(over(journal))).to.equal('again');
    await refuses(over(intent(journal, { effect: 'write', sink: OUT }, 't1.1')));
  });

  it('a journal that is missing, fails to open or was never bound refuses', async () => {
    await cannotTell(over());
    await cannotTell(over(new ActivityJournal(RUN).turn(1, [])));
    await cannotTell(undefined);
    const sealed = async (): Promise<never> => {
      throw new Error('sealed');
    };
    await cannotTell({ ...over(run()), readRun: sealed });
    await cannotTell({ ...over(run()), hasRun: sealed });
    await cannotTell({ hasRun: over().hasRun });
  });

  // Another organisation is never told of the run: to it the id is one that nobody ran, so its own answer decides.
  it("another organisation's run is not this one's", async () => {
    const acted = over(intent(run(), { effect: 'write', sink: OUT }));
    expect(await verdict(acted, { runId: RUN }, 'org-other')).to.equal('again');
    await refuses(acted, { runId: RUN, parts: [{ type: 'tool_call', approved: true }] as never }, 'org-other');
  });

  it("an answer of the chat loop goes by its own steps, though it names the loop's run, harness set up or not", async () => {
    const ran = over(run());
    for (const journal of [ran, { hasRun: ran.hasRun }]) {
      expect(await verdict(journal, { runId: 'loop-run', parts: [{ type: 'tool_call' }] as never })).to.equal('again');
      await refuses(journal, { runId: 'loop-run', parts: [{ type: 'tool_call', approved: true }] as never });
    }
  });

  it("an error the store's own transaction is run again for passes as it is", async () => {
    const labelled = Object.assign(new Error('write conflict'), {
      hasErrorLabel: (label: string) => label === 'TransientTransactionError',
    });
    for (const error of [new SerializationFailure(new Error('40001')), new DeadlockDetected(new Error('40P01')), labelled]) {
      const fails = async (): Promise<never> => {
        throw error;
      };
      expect(await verdict({ ...over(run()), readRun: fails })).to.equal(error);
      expect(await verdict({ ...over(run()), hasRun: fails })).to.equal(error);
    }
  });

  it('an answer of no run goes by its own steps', async () => {
    const parts = [{ type: 'sub_agent', parts: [{ type: 'tool_call', approved: true }] }] as never;
    await refuses(undefined, { parts });
    expect(await verdict(undefined, { parts: [{ type: 'tool_call' }] as never })).to.equal('again');
    expect(await verdict(undefined, {})).to.equal('again');
  });
});

it('ranApprovedCall finds the mark at any depth, and only that', () => {
  expect(ranApprovedCall([{ type: 'tool_call', approved: true } as never])).to.equal(true);
  expect(ranApprovedCall([{ type: 'text', parts: [{ type: 'tool_call', approved: true }] } as never])).to.equal(true);
  expect(ranApprovedCall([{ type: 'tool_call' } as never])).to.equal(false);
  expect(ranApprovedCall(undefined)).to.equal(false);
});

it("another model's answer to the same question counts as the answer itself does", async () => {
  const acted = over(intent(run(), { effect: 'write', sink: OUT }));
  await refuses(acted, { compared: [{ runId: 'loop-run' }, { runId: RUN }] });
  await cannotTell(over(), { compared: [{ runId: RUN }] });
  expect(await verdict(over(run()), { compared: [{ runId: RUN }] })).to.equal('again');
});

it('nothing is generated again while another model still answers the same question', async () => {
  const error = await verdict(over(run()), { runId: RUN, comparing: true });
  expect(error).to.be.instanceOf(ConflictError);
  expect((error as Error).message).to.match(/still being answered/);
});

describe('the saved step of an action says so', () => {
  const part = (journal: ActivityJournal): Record<string, unknown> => {
    const found = buildParts(foldTimeline(journal.events, RUN)).find((saved) => saved['type'] === 'tool_call');
    if (found === undefined) expect.fail('no tool call in the answer');
    return found;
  };
  const called = (data: Record<string, unknown>): ActivityJournal =>
    intent(run().turn(1, [{ callId: 'c1', name: 'jira_create_issue', args: {} }]), data);

  it('a write is marked approved, also when an earlier choice let it through and nobody was asked', () => {
    expect(part(called({ effect: 'write', sink: OUT }))['approved']).to.equal(true);
  });

  it('a read, a file made for the chat, code in the own sandbox and a dry run’s call are not', () => {
    expect(part(called({ toolId: 'pipeshub@artifacts/save_artifact', effect: 'write', sink: IN }))).to.not.have.property('approved');
    expect(part(called({ effect: 'read', sink: OUT }))).to.not.have.property('approved');
    expect(part(called({ effect: 'execute', sink: IN }))).to.not.have.property('approved');
    const dry = called({ effect: 'write', sink: OUT });
    dry.add('tool.outcome', { invocationId: 't1.0', status: 'ok', shadow: { wouldAsk: true } });
    expect(part(dry)).to.not.have.property('approved');
  });
});
