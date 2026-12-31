/**
 * A sub-agent's wait for a connection draws the run's own connect card on the parent's stream, live and after a
 * reload, and the card closes however the wait ends. Every kind of question the journal can hold is decided for
 * sub-agents (`CHILD_QUESTIONS`).
 */
import fs from 'fs';
import path from 'path';
import { expect } from 'chai';
import { JournalEvent } from '../../../../src/modules/agent-harness/domain/journal';
import {
  CHILD_QUESTIONS,
  ChildInteractions,
  ChildRef,
  StateFrame,
} from '../../../../src/modules/agent-harness/projection/child-interactions';
import { readJournal } from '../../../contracts/support/durable';

const CHILD = 'child-1';
const PARENT = 'run-parent';
const IX = 'ix.connect.t2.0';
const base = readJournal('agent_quick_tool_call').events[0] as JournalEvent;
const live: ChildRef = { childRunId: CHILD, role: 'researcher', spawnSeq: 7, live: true };
const ended: ChildRef = { ...live, live: false };

const event = (seq: number, type: string, writer: 'worker' | 'node', data: Record<string, unknown>): JournalEvent => ({
  ...base, seq, type, writer, data, runId: CHILD, critical: true, ts: '2026-11-09T12:00:00.000Z',
});
const asked = event(1, 'interaction.requested', 'worker', {
  interactionId: IX,
  kind: 'connect',
  bindingDigest: `sha256:${'1'.repeat(64)}`,
  connect: { item: 'Jira', itemKind: 'toolset', instanceId: 'inst-1' },
});
const suspended = event(2, 'run.suspended', 'worker', { reason: 'approval' });
const resolved = (decision: string): JournalEvent =>
  event(3, 'interaction.resolved', 'node', { interactionId: IX, decision, by: 'p_owner', channel: 'web' });

function follow(journal: JournalEvent[]): ChildInteractions {
  return new ChildInteractions(async (_child, afterSeq) => journal.filter((e) => e.seq > afterSeq), PARENT);
}
const named = (frames: StateFrame[], name: string): Record<string, unknown>[] =>
  frames.filter((f) => f.frame['name'] === name).map((f) => f.frame['value'] as Record<string, unknown>);

describe("agent-harness projection: a sub-agent's wait for a connection", () => {
  it('CC-1: asked while followed, it is the run connect card, attributed to the sub-agent, and the run waits', async () => {
    const journal: JournalEvent[] = [];
    const children = follow(journal);
    children.track([live]);
    expect(await children.pull(CHILD)).to.deep.equal([]);
    journal.push(asked, suspended);

    const frames = await children.pull(CHILD);

    const [card] = named(frames, 'connect_requested');
    expect(card).to.include({
      interactionId: IX, item: 'Jira', itemKind: 'toolset', childRunId: CHILD, childRole: 'researcher',
      connectPath: '/workspace/actions',
    });
    expect(frames.find((f) => f.frame['name'] === 'connect_requested')?.frame['runId']).to.equal(PARENT);
    expect(named(frames, 'interaction_waiting')).to.deep.equal([{ count: 1, paused: true, childRunId: CHILD }]);
    expect(children.held()).to.deep.equal([{ spawnSeq: 7, requestSeq: 1 }]);
  });

  it('CC-2: a reader that joins later is shown the open card, and one that holds it is not told twice', async () => {
    const fresh = follow([asked, suspended]);
    fresh.track([live]);
    expect(named(await fresh.pull(CHILD), 'connect_requested')).to.have.length(1);

    const holding = new ChildInteractions(async (_c, after) => [asked, suspended].filter((e) => e.seq > after), PARENT, [
      { spawnSeq: 7, requestSeq: 1 },
    ]);
    holding.track([live]);
    expect(named(await holding.pull(CHILD), 'connect_requested')).to.deep.equal([]);
  });

  for (const [decision, status] of [['approved', 'connected'], ['denied', 'declined'], ['expired', 'expired']] as const) {
    it(`CC-3: answered ${decision}, the card ends as ${status}`, async () => {
      const journal = [asked, suspended];
      const children = follow(journal);
      children.track([live]);
      await children.pull(CHILD);
      journal.push(resolved(decision));

      const frames = await children.pull(CHILD);

      expect(named(frames, 'connect_resolved')).to.deep.equal([{ interactionId: IX, status, childRunId: CHILD }]);
      expect(children.held()).to.deep.equal([]);
      expect(named(frames, 'interaction_waiting')).to.deep.equal([{ count: 0, paused: false, childRunId: CHILD }]);
    });
  }

  it('CC-4: a sub-agent that ended with the wait open closes its card', async () => {
    const children = follow([asked, suspended]);
    children.track([live]);
    await children.pull(CHILD);
    children.track([ended]);

    const frames = await children.pull(CHILD);

    expect(named(frames, 'connect_resolved')).to.deep.equal([{ interactionId: IX, status: 'expired', childRunId: CHILD }]);
  });

  it('CC-5: every kind of question the journal can hold is decided for sub-agents', () => {
    const schema = JSON.parse(
      fs.readFileSync(
        path.resolve(__dirname, '../../../../../../../contracts/harness/core/events/interaction.requested.schema.json'),
        'utf8',
      ),
    ) as unknown;
    const kinds = new Set<string>();
    const walk = (node: unknown, key: string): void => {
      if (node === null || typeof node !== 'object') return;
      const found = node as { enum?: unknown; const?: unknown };
      if (key === 'kind') {
        for (const value of Array.isArray(found.enum) ? found.enum : [found.const]) {
          if (typeof value === 'string') kinds.add(value);
        }
      }
      for (const [name, child] of Object.entries(node)) walk(child, name);
    };
    walk(schema, '');

    expect([...kinds].sort()).to.deep.equal(Object.keys(CHILD_QUESTIONS).sort());
  });
});
