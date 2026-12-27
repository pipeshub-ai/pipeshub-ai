/**
 * A durable turn with Actions switched off (`agentCapabilities.actions: false`) asks the agent authority for a
 * definition built without the default chat's toolsets, API toolsets and MCP servers (`actionsOff`), so none of
 * their configuration is read at admission. A turn with Actions on or not given asks as before.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { HarnessAgentAccessPolicy } from '../../../src/modules/enterprise_search/adapters/harness-agent-access';
import { AgentAuthorizer } from '../../../src/modules/agent-harness/application/admission/policy-steps';
import {
  policyContext,
  SubmitDurableRun,
} from '../../../src/modules/agent-harness/application/admission/context';
import { ASSISTANT_AGENT_DEFINITION_KEY } from '../../../src/modules/agent-harness/domain/rollout';
import { agentDefinition } from './support/agent-definition';

const assistant = agentDefinition({
  agentKey: ASSISTANT_AGENT_DEFINITION_KEY,
  definitionVersion: 1,
  models: [],
  defaultReasoningEffort: null,
  skills: [],
  webSearch: null,
});

const request = (agentCapabilities?: {
  actions?: boolean;
}): SubmitDurableRun => ({
  orgId: 'org-1',
  actorId: 'user-1',
  idempotencyKey: 'k',
  deadlineMs: 60_000,
  authorization: 'Bearer caller',
  input: {
    query: 'q',
    recordIds: [],
    filters: {},
    attachments: [],
    model: { chatMode: 'agent' },
    ...(agentCapabilities !== undefined ? { agentCapabilities } : {}),
  },
});

describe('admission with the Actions switch off', () => {
  afterEach(() => sinon.restore());

  const cases: Array<
    [string, { actions?: boolean } | undefined, true | undefined]
  > = [
    ['off', { actions: false }, true],
    ['on', { actions: true }, undefined],
    ['not given', undefined, undefined],
  ];
  for (const [label, caps, expected] of cases) {
    it(`asks the authority with actionsOff only when the turn switched Actions off (${label})`, async () => {
      const asked: Array<Record<string, unknown>> = [];
      const authorizer = new AgentAuthorizer(
        {
          authorizeRun: async (r: Record<string, unknown>) => (
            asked.push(r),
            assistant
          ),
        } as never,
        { info: () => undefined } as never,
      );
      await authorizer.run(policyContext(request(caps), {}));
      expect(asked).to.have.length(1);
      expect(asked[0]!['actionsOff']).to.equal(expected);
    });
  }

  it('the authority is asked with actionsOff=true only when admission sets it', async () => {
    const execute = sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .resolves({
        statusCode: 200,
        data: { definition: agentDefinition({ agentKey: 'agent-1' }) },
        msg: '',
      } as never);
    const policy = new HarnessAgentAccessPolicy(() => 'http://q');
    const base = {
      orgId: 'org-1',
      actorId: 'user-1',
      agentKey: 'agent-1',
      authorization: 'Bearer t',
    };
    await policy.authorizeRun(base);
    await policy.authorizeRun({ ...base, mcpFirstUse: true, actionsOff: true });
    const uris = execute
      .getCalls()
      .map((call) => (call.thisValue as unknown as { uri: string }).uri);
    expect(uris).to.deep.equal([
      'http://q/api/v1/agent/agent-1/run-definition',
      'http://q/api/v1/agent/agent-1/run-definition?mcpFirstUse=true&actionsOff=true',
    ]);
  });
});
