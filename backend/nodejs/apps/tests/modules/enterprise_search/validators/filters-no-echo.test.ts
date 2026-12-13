/**
 * A value sent in `filters` (as a value or a key name) or in `appliedFilters` never comes back in the 400 the
 * validation middleware builds, on every route that takes `filters`. Each route's control body with valid
 * people passes, so every refusal is the attack's.
 */
import { expect } from 'chai';
import { ValidationMiddleware } from '../../../../src/libs/middlewares/validation.middleware';
import {
  addMessageParamsSchema,
  addMessageStreamParamsSchema,
  agentAddMessageParamsSchema,
  agentAddMessageSchema,
  agentCreateConversationSchema,
  agentStreamCreateSchema,
  enterpriseSearchCreateSchema,
  enterpriseSearchSearchSchema,
  enterpriseSearchStreamCreateSchema,
  regenerateAgentAnswersParamsSchema,
  regenerateAnswersParamsSchema,
} from '../../../../src/modules/enterprise_search/validators/es_validators';
import { createSessionRunSchema } from '../../../../src/modules/agent-harness/transport/schemas';

const SECRET = 'SECRETpriyaVALUE';
const EMAIL_SECRET = 'secret.priya@example.com';
const OID = '6650f47a0000000000000001';
const params = { conversationId: OID, messageId: OID, agentKey: 'agent-1' };

const routes: Array<[string, any, Record<string, unknown>]> = [
  ['POST /search', enterpriseSearchSearchSchema, { query: 'q' }],
  ['POST /conversations/create', enterpriseSearchCreateSchema, { query: 'q' }],
  ['POST /conversations/stream', enterpriseSearchStreamCreateSchema, { query: 'q', chatMode: 'internal_search' }],
  ['POST /conversations/:id/messages', addMessageParamsSchema, { query: 'q' }],
  ['POST /conversations/:id/messages/stream', addMessageStreamParamsSchema, { query: 'q', chatMode: 'internal_search' }],
  ['POST /agents/:key/conversations', agentCreateConversationSchema, { query: 'q' }],
  ['POST /agents/:key/conversations/stream', agentStreamCreateSchema, { query: 'q', chatMode: 'quick' }],
  ['POST /agents/:key/conversations/:id/messages/stream', agentAddMessageParamsSchema, { query: 'q', chatMode: 'quick' }],
  ['POST /agents/:key/conversations/:id/messages', agentAddMessageSchema, { query: 'q' }],
  ['POST /conversations/:id/message/:mid/regenerate', regenerateAnswersParamsSchema, {}],
  ['POST /agents/:key/.../regenerate', regenerateAgentAnswersParamsSchema, { chatMode: 'quick' }],
  ['POST /sessions/:agentKey/runs (harness)', createSessionRunSchema, { query: 'q', idempotencyKey: 'k-1' }],
];

const filterAttacks: Array<[string, Record<string, unknown>]> = [
  ['secret role', { people: [{ roles: [SECRET], self: true }] }],
  ['email-shaped role', { people: [{ roles: [EMAIL_SECRET], self: true }] }],
  ['secret clause key', { people: [{ roles: ['author'], self: true, [SECRET]: true }] }],
  ['email clause key', { people: [{ roles: ['author'], self: true, [EMAIL_SECRET]: 1 }] }],
  ['userId in a clause', { people: [{ roles: ['author'], self: true, userId: SECRET }] }],
  ['bad email', { people: [{ roles: ['author'], emails: [`${SECRET} not an email`] }] }],
  ['id too long', { people: [{ roles: ['author'], ids: [SECRET.repeat(30)] }] }],
  ['email too long', { people: [{ roles: ['author'], emails: [`${SECRET}${'a'.repeat(320)}@example.com`] }] }],
  ['self is a string', { people: [{ roles: ['author'], self: SECRET }] }],
  ['self is an object', { people: [{ roles: ['author'], self: { id: SECRET } }] }],
  ['people is a string', { people: SECRET }],
  ['over the cap', { people: [{ roles: ['author'], ids: Array.from({ length: 21 }, (_, i) => `${SECRET}${i}`) }] }],
];

async function refusal(schema: any, body: Record<string, unknown>): Promise<string> {
  const req: any = { body, query: {}, params, headers: {} };
  let err: any;
  await ValidationMiddleware.validate(schema)(req, {} as any, (e?: unknown) => {
    err = e;
  });
  expect(err, 'the request should be refused').to.not.equal(undefined);
  return `${err.message} ${JSON.stringify(err)} ${JSON.stringify(err.details ?? err.errors ?? '')}`;
}

describe('filters: no refused value is echoed on any route that takes them', () => {
  // Control: each base body with valid people passes, so every refusal below is the attack's.
  for (const [route, schema, base] of routes) {
    it(`${route}: control body with valid filters passes`, async () => {
      const req: any = {
        body: { ...base, filters: { people: [{ roles: ['author'], self: true }] } },
        query: {}, params, headers: {},
      };
      let err: any;
      await ValidationMiddleware.validate(schema)(req, {} as any, (e?: unknown) => { err = e; });
      expect(err, err && JSON.stringify(err)).to.equal(undefined);
      expect(req.body.filters.people).to.deep.equal([{ roles: ['author'], self: true }]);
    });
  }
  for (const [route, schema, base] of routes) {
    for (const [name, filters] of filterAttacks) {
      it(`${route}: ${name}`, async () => {
        const text = await refusal(schema, { ...base, filters });
        expect(text).to.not.include(SECRET);
        expect(text.toLowerCase()).to.not.include('priya');
      });
    }
  }
  const appliedRoutes = routes.filter(([r]) => !r.includes('regenerate') && !r.includes('search') && !r.includes('harness'));
  for (const [route, schema, base] of appliedRoutes) {
    it(`${route}: a secret in appliedFilters people`, async () => {
      const text = await refusal(schema, {
        ...base,
        appliedFilters: {
          people: [{ roles: [SECRET], ids: ['p1', SECRET.repeat(20)], labels: [SECRET.repeat(20)] }],
        },
      });
      expect(text).to.not.include(SECRET);
    });
  }
});
