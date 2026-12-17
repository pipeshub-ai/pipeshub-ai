/**
 * Memory v2 CHAT-3: memory's chat nodes are kept through the connectors service, with a service token scoped
 * `memory:graph` for the reconciled org; the body names record ids and dates only. Anything but 200 throws, so the
 * pass stops before it removes anything and runs again.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import { readFileSync } from 'fs';
import { join } from 'path';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import {
  ChatNodesUnavailableError,
  ConnectorChatNodes,
} from '../../../src/modules/agent-harness/adapters/connector-chat-nodes';

const config = { connectorBackend: 'http://connectors:8088', jwtSecret: 'user-secret', scopedJwtSecret: 'scoped-secret' };
const GOLDEN = join(__dirname, '../../../../../python/tests/fixtures/memory/chat_nodes_sync_request.json');
type Call = { uri: string; method: string; body?: string; headers: Record<string, string> };

describe('CHAT-3 ConnectorChatNodes', () => {
  afterEach(() => sinon.restore());

  const capture = (answer: { statusCode: number; data: unknown }): Call[] => {
    const calls: Call[] = [];
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(function (this: AIServiceCommand<unknown>) {
      calls.push(this as unknown as Call);
      return Promise.resolve(answer as never);
    });
    return calls;
  };
  const claimsOf = (call: Call): Record<string, unknown> => {
    const authorization = Object.entries(call.headers).find(([name]) => name.toLowerCase() === 'authorization')![1];
    return jwt.verify(authorization.replace('Bearer ', ''), 'scoped-secret') as Record<string, unknown>;
  };

  it('lists the org\'s node ids a page after a key, with a memory:graph token for that org', async () => {
    const calls = capture({ statusCode: 200, data: { ids: ['chat:a'] } });
    expect(await new ConnectorChatNodes(() => config).idsAfter('org-1', 'chat:0', 50)).to.deep.equal(['chat:a']);
    expect(calls[0]!.uri).to.equal('http://connectors:8088/api/v1/entity/internal/memory/chat-nodes?limit=50&after=chat%3A0');
    expect([claimsOf(calls[0]!)['orgId'], claimsOf(calls[0]!)['scopes']]).to.deep.equal(['org-1', ['memory:graph']]);
  });

  it('writes and removes with the body the connectors route is tested with (whole-ms dates or null); nothing to do sends nothing', async () => {
    const calls = capture({ statusCode: 200, data: { put: 3, removed: 1 } });
    const nodes = new ConnectorChatNodes(() => config);
    await nodes.sync('org-1', [
      { recordId: 'chat:aaa', createdAt: 1, lastActivityAt: 2 },
      { recordId: 'chat:bbb', createdAt: null, lastActivityAt: null },
      { recordId: 'chat:ccc', createdAt: 1700000000000.9, lastActivityAt: Number.NaN },
    ], ['chat:ddd']);
    await nodes.sync('org-1', [], []);
    expect(calls).to.have.length(1);
    // The same file is sent through the real route, auth and graph in
    // backend/python/tests/integration/graph_db/postgres/test_memory_chat_nodes_route_pg.py.
    expect(JSON.parse(calls[0]!.body!)).to.deep.equal(JSON.parse(readFileSync(GOLDEN, 'utf8')));
  });

  for (const answer of [{ statusCode: 503, data: {} }, { statusCode: 200, data: { nodes: [] } }]) {
    it(`throws on ${String(answer.statusCode)} ${JSON.stringify(answer.data)}: an unreadable graph is never "no node"`, async () => {
      capture(answer);
      let error: unknown;
      await new ConnectorChatNodes(() => config).idsAfter('org-1', null, 10).catch((e: unknown) => { error = e; });
      expect(error).to.be.instanceOf(ChatNodesUnavailableError);
    });
  }
});
