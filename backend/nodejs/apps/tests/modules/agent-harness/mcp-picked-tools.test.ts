/**
 * A turn of the assistant that picks MCP tools runs with exactly those (ADR-OWD-07 D-LAZY-2): the authority names what
 * each server granted whole is known to offer, and the pick is matched to those full names, never to a prefix.
 */
import 'reflect-metadata';
import { createHash } from 'node:crypto';
import { expect } from 'chai';
import sinon from 'sinon';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { HarnessAgentAccessPolicy } from '../../../src/modules/enterprise_search/adapters/harness-agent-access';
import { AgentAuthorizer } from '../../../src/modules/agent-harness/application/admission/policy-steps';
import { policyContext, SubmitDurableRun } from '../../../src/modules/agent-harness/application/admission/context';
import { AgentRunDefinition } from '../../../src/modules/agent-harness/domain/agent-definition';
import { capabilitySnapshot, LEAST_CAPABILITIES } from '../../../src/modules/agent-harness/domain/capabilities';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { ASSISTANT_AGENT_DEFINITION_KEY } from '../../../src/modules/agent-harness/domain/rollout';
import { MCP_FIRST_USE_FEATURE, resolveRunSpec } from '../../../src/modules/agent-harness/domain/run-spec';
import { agentDefinition } from './support/agent-definition';

const DURABLE = capabilitySnapshot({ ...LEAST_CAPABILITIES, 'journal.durable': true }, 1);

const server = (
  instanceId: string,
  namespace: string,
  tools: string[],
  atFirstUse = true,
): AgentRunDefinition['mcpServers'][number] => ({
  instanceId,
  name: instanceId,
  typeId: null,
  tools: tools.map((name) => ({ name, fullName: `mcp_${namespace}_${name}` })),
  ...(atFirstUse ? { atFirstUse } : {}),
});

const assistant = (...mcpServers: AgentRunDefinition['mcpServers']): AgentRunDefinition =>
  agentDefinition({
    agentKey: ASSISTANT_AGENT_DEFINITION_KEY,
    definitionVersion: 1,
    models: [],
    defaultReasoningEffort: null,
    skills: [],
    webSearch: null,
    mcpServers,
  });

const input = (tools?: string[]) => ({
  query: 'q', recordIds: [], filters: {}, attachments: [], model: { chatMode: 'agent' },
  ...(tools !== undefined ? { tools } : {}),
});

const granted = (definition: AgentRunDefinition, tools?: string[]) => {
  const run = {
    runId: 'run-1', orgId: 'org-1', sessionId: 'ses-1', actorId: 'user-1', userMessageKey: 'm-1',
    idempotencyKey: 'k-1', payloadHash: 'h', harnessMajor: 2, profile: 'dispatched', status: 'queued',
    outcome: null, revision: 0, fence: 0, attemptId: null, workerId: null, leaseExpiresAt: null,
    absoluteDeadlineAt: Date.UTC(2026, 10, 11, 12), checkpoint: null, input: input(tools),
    createdAt: Date.UTC(2026, 10, 11, 11), updatedAt: Date.UTC(2026, 10, 11, 11),
    requires: { foldVersion: 1, features: [MCP_FIRST_USE_FEATURE] },
  } as unknown as HarnessRun;
  const spec = resolveRunSpec({ run, agentDefinition: definition, via: 'session' }, DURABLE);
  const ext = spec.extensions?.['x.pipeshub'] as { mcp: Array<{ instanceId: string; tools?: string }> };
  return {
    servers: ext.mcp.map(({ instanceId, tools: whole }) => [instanceId, whole ?? 'named']),
    tools: spec.grants.tools.map((grant) => grant.toolId).filter((id) => id.startsWith('mcp@')),
  };
};

describe('a turn that picks MCP tools runs with exactly those', () => {
  afterEach(() => sinon.restore());

  const both = assistant(server('srv-notes', 'notes', ['find', 'write']), server('srv-docs', 'docs', ['find']));

  it('a picked server is in the run with the picked tool only, and a server nothing was picked of stays out', () => {
    expect(granted(both, ['mcp_notes_find'])).to.deep.equal({
      servers: [['srv-notes', 'named']],
      tools: ['mcp@srv-notes/find'],
    });
  });

  it('nothing ticked grants every server whole, as before', () => {
    expect(granted(both)).to.deep.equal({
      servers: [['srv-docs', 'at_first_use'], ['srv-notes', 'at_first_use']],
      tools: [],
    });
  });

  it('a list that picks no MCP tool, or one no server is known to offer, grants no server', () => {
    for (const tools of [[], ['jira.search'], ['mcp_notes_delete'], ['mcp_notes_'], ['mcp_notes']]) {
      expect(granted(both, tools), JSON.stringify(tools)).to.deep.equal({ servers: [], tools: [] });
    }
    expect(granted(assistant(server('srv-notes', 'notes', [])), ['mcp_notes_find'])).to.deep.equal({
      servers: [],
      tools: [],
    });
  });

  it('servers whose names start alike are told apart', () => {
    const alike = assistant(server('srv-a', 'a', ['find', 'b_find']), server('srv-ab', 'a_b', ['write', 'read']));
    expect(granted(alike, ['mcp_a_b_write']).tools).to.deep.equal(['mcp@srv-ab/write']);
    expect(granted(alike, ['mcp_a_b_find']).tools).to.deep.equal(['mcp@srv-a/b_find']);
  });

  it('a full name two servers share grants neither: the pick does not say which was meant', () => {
    const shared = assistant(server('srv-a', 'a', ['b_find', 'read']), server('srv-ab', 'a_b', ['find']));
    expect(granted(shared, ['mcp_a_b_find', 'mcp_a_read'])).to.deep.equal({
      servers: [['srv-a', 'named']],
      tools: ['mcp@srv-a/read'],
    });
  });

  const authorize = async (
    tools: string[] | undefined,
    { live = true, agentKey, definition = both }: { live?: boolean; agentKey?: string; definition?: AgentRunDefinition } = {},
  ) => {
    const asked: Array<Record<string, unknown>> = [];
    const context = policyContext(
      {
        orgId: 'org-1', actorId: 'user-1', idempotencyKey: 'k', deadlineMs: 60_000, authorization: 'Bearer caller',
        input: input(tools), ...(agentKey !== undefined ? { agentKey } : {}),
      } as SubmitDurableRun,
      {},
    );
    await new AgentAuthorizer(
      { authorizeRun: async (r: Record<string, unknown>) => (asked.push(r), definition) } as never,
      { info: () => undefined } as never,
      { live: async () => live } as never,
    ).run(context);
    return { asked: asked[0]!, notices: context.notices ?? [] };
  };

  it('the authority names the tools only for an assistant turn that picks one, on a worker that lists at first use', async () => {
    expect((await authorize(['mcp_notes_find', 'jira.search'])).asked['mcpNames']).to.deep.equal(['mcp_notes_find']);
    expect((await authorize(undefined)).asked).to.not.have.property('mcpNames');
    expect((await authorize(['jira.search'])).asked).to.not.have.property('mcpNames');
    expect((await authorize(['mcp_notes_find'], { live: false })).asked).to.not.have.property('mcpNames');
    expect((await authorize(['mcp_notes_find'], { agentKey: 'agent-1' })).asked).to.not.have.property('mcpNames');
  });

  it('the adapter sends the picked names, or that they are too many to send', async () => {
    const execute = sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .resolves({ statusCode: 200, data: { definition: agentDefinition({ agentKey: 'agent-1' }) }, msg: '' } as never);
    const query = async (mcpNames: string[]) => {
      await new HarnessAgentAccessPolicy(() => 'http://q').authorizeRun({
        orgId: 'org-1', actorId: 'user-1', agentKey: 'agent-1', authorization: 'Bearer t', mcpFirstUse: true, mcpNames,
      });
      const { uri } = execute.lastCall.thisValue as unknown as { uri: string };
      expect(uri).to.match(/^http:\/\/q\/api\/v1\/agent\/agent-1\/run-definition\?mcpFirstUse=true&mcpNames=/u);
      expect(uri.length).to.be.below(7_000);
      return new URL(uri).searchParams.get('mcpNames');
    };
    expect(await query(['mcp_notes_find', 'mcp_docs_find', 'mcp_notes_find'])).to.equal('mcp_notes_find,mcp_docs_find');
    expect(await query(Array.from({ length: 1000 }, (_, i) => `mcp_notes_tool_${String(i)}`))).to.equal('true');
  });

  it('a server that could not be named is told only when a picked tool is named after it', async () => {
    const silent = (instanceId: string, name: string, typeId: string | null = null) => ({
      ...server(instanceId, name, [], false),
      name,
      typeId,
      unavailable: { reason: 'sign_in' as const, signInHere: true },
    });
    const long = 'Customer Relations Tracker 2';
    const definition = assistant(
      server('srv-notes', 'notes', ['find']),
      silent('srv-docs', 'Team Docs'),
      silent('srv-code', 'My code host', 'github'),
      silent('srv-long', long),
    );
    const told = async (tools: string[]) =>
      (await authorize(tools, { definition })).notices.map((n) => (typeof n === 'string' ? n : (n as { instance?: string }).instance));
    expect(await told(['mcp_notes_find'])).to.deep.equal([]);
    expect(await told(['mcp_team_docs_find'])).to.deep.equal(['srv-docs']);
    expect(await told(['mcp_github_find', 'mcp_notes_find'])).to.deep.equal(['srv-code']);
    expect(await told(['mcp_customer_relations_track_find_abc123'])).to.deep.equal(['srv-long']);
  });

  describe('a server that could not name its tools', () => {
    type Server = AgentRunDefinition['mcpServers'][number];
    type Reason = NonNullable<Server['unavailable']>['reason'];
    const silent = (instanceId: string, namespace: string | undefined, name: string, reason: Reason = 'unreachable'): Server => ({
      ...server(instanceId, '', [], false),
      name,
      unavailable: { reason },
      ...(namespace !== undefined ? { namespace } : {}),
    });
    const outcome = async (definition: AgentRunDefinition, pick: string) => ({
      tools: granted(definition, [pick]).tools,
      told: (await authorize([pick], { definition })).notices.map((n) => (n as { item: string }).item),
    });

    it('may be the one a pick means: the pick grants nothing, and the notice names that server', async () => {
      const owner = server('srv-a', 'a', ['b_find', 'read']);
      for (const reason of ['unreachable', 'sign_in', 'not_approved', 'flagged'] as const) {
        const definition = assistant(owner, silent('srv-ab', 'a_b', 'A b', reason));
        expect(await outcome(definition, 'mcp_a_b_find'), reason).to.deep.equal({ tools: [], told: ['A b'] });
        expect(await outcome(definition, 'mcp_a_read'), reason).to.deep.equal({ tools: ['mcp@srv-a/read'], told: [] });
      }
      // An older authority does not send the namespace: the name the server goes by stands in for it.
      expect(await outcome(assistant(owner, silent('srv-ab', undefined, 'A b')), 'mcp_a_b_find')).to.deep.equal({
        tools: [],
        told: ['A b'],
      });
    });

    it('or a server that names some tools and holds back one of that name may be the one', async () => {
      const holding = (held: string[]): Server => ({ ...server('srv-ab', 'a_b', ['read']), name: 'A b', held });
      const owner = server('srv-a', 'a', ['b_find']);
      expect(granted(assistant(owner, holding(['find'])), ['mcp_a_b_find']).tools).to.deep.equal([]);
      expect(granted(assistant(owner, holding(['find'])), ['mcp_a_b_read']).tools).to.deep.equal(['mcp@srv-ab/read']);
      expect(granted(assistant(owner, holding(['other'])), ['mcp_a_b_find']).tools).to.deep.equal(['mcp@srv-a/b_find']);
    });

    it('that answered with no tool cannot be the one', async () => {
      const definition = assistant(server('srv-a', 'a', ['b_find']), silent('srv-ab', 'a_b', 'A b', 'no_tools'));
      expect(await outcome(definition, 'mcp_a_b_find')).to.deep.equal({ tools: ['mcp@srv-a/b_find'], told: [] });
    });

    it('does not take the picks of another server of its type', async () => {
      const tag = createHash('sha1').update('srv-two').digest('hex').slice(0, 4);
      const [one, two] = ['notes', `notes_${tag}`];
      const secondUp = assistant(silent('srv-one', one, 'Notes'), server('srv-two', two, ['find']));
      expect(await outcome(secondUp, `mcp_${two}_find`)).to.deep.equal({ tools: ['mcp@srv-two/find'], told: [] });
      const firstUp = assistant(server('srv-one', one, ['find']), silent('srv-two', two, 'Notes'));
      expect(await outcome(firstUp, 'mcp_notes_find')).to.deep.equal({ tools: ['mcp@srv-one/find'], told: [] });
    });
  });

  it('a picked tool the run does not get is told by its name when no server explains it', async () => {
    const told = async (tools: string[] | undefined, definition: AgentRunDefinition) =>
      (await authorize(tools, { definition })).notices;
    const missing = (item: string) => ({ code: 'mcp_unavailable', item });
    expect(await told(['mcp_notes_delete', 'mcp_notes_find', 'mcp_notes_delete'], both), 'a tool its server no longer has')
      .to.deep.equal([missing('mcp_notes_delete')]);
    expect(await told(['mcp_gone_find'], both), 'a server that is gone').to.deep.equal([missing('mcp_gone_find')]);
    const shared = assistant(server('srv-a', 'a', ['b_find', 'read']), server('srv-ab', 'a_b', ['find']));
    expect(await told(['mcp_a_b_find', 'mcp_a_read'], shared), 'a name two servers share')
      .to.deep.equal([missing('mcp_a_b_find')]);
    // An older authority names no tool of a server granted whole: the run has none of the picks, and says so.
    expect(await told(['mcp_notes_find'], assistant(server('srv-notes', 'notes', [])))).to.deep.equal([missing('mcp_notes_find')]);
    expect(await told(undefined, both)).to.deep.equal([]);
    expect(await told(['jira.search'], both)).to.deep.equal([]);
  });
});
