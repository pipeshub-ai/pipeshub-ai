/**
 * A group chat made with "New group chat" exists, empty, before its first question. Its record decided every turn
 * (ASSIST1), so the asker's harness switch never counted and Agent mode stayed on today's loop. Until something is
 * answered, a turn's request chooses, as a new conversation's does.
 */
import { expect } from 'chai';
import { HarnessRollout } from '../../../src/modules/agent-harness/application/harness-rollout';
import { RolloutRoutingDecider } from '../../../src/modules/agent-harness/application/rollout-routing';
import type { SessionPlacement } from '../../../src/modules/agent-harness/ports/chat-session-repository';
import { assistantModesWith } from '../../../src/modules/agent-harness/domain/rollout';

const decider = (placement: SessionPlacement) =>
  new RolloutRoutingDecider({
    rollout: new HarnessRollout(
      {
        read: async () => ({
          infrastructureReady: true,
          killSwitch: false,
          orgEnabled: true,
          modelFamilies: null,
          assistantModes: assistantModesWith(true),
        }),
      },
      { resolve: async () => 'gpt' },
    ),
    sessions: { placement: async () => placement },
  });

const turn = (asks: { durableRequested?: boolean; legacyRequested?: boolean }) => ({
  orgId: 'org-1',
  actorId: 'user-1',
  sessionId: 'session-1',
  model: { chatMode: 'agent' },
  ...asks,
});

describe('a group chat with nothing answered yet follows its first turn', () => {
  const unanswered: SessionPlacement = { inProject: false, durable: false, unanswered: true };

  it('runs on the harness when its asker turned it on', async () => {
    const decision = await decider(unanswered).decide(turn({ durableRequested: true }));
    expect(decision.routing.useHarness).to.equal(true);
  });

  it("stays on today's loop when the asker did not ask", async () => {
    expect((await decider(unanswered).decide(turn({}))).routing.reason).to.equal('chat_mode_not_supported');
  });

  it("a conversation already answered on today's loop keeps it, whatever the turn asks", async () => {
    const answered: SessionPlacement = { inProject: false, durable: false };
    const decision = await decider(answered).decide(turn({ durableRequested: true }));
    expect(decision.routing.reason).to.equal('chat_mode_not_supported');
  });
});
