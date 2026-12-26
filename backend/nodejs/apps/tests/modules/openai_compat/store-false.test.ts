/// <reference types="mocha" />
import { expect } from 'chai';
import express from 'express';
import { AddressInfo } from 'net';
import { Server } from 'http';

import {
  createChatCompletion,
  createResponse,
} from '../../../src/modules/openai_compat/controller/openai_compat.controller';
import { conversationIdFromResponseId } from '../../../src/modules/openai_compat/utils/openai-format';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import {
  setConversationRepository,
  type ConversationRepository,
} from '../../../src/libs/repositories/conversation';

const CONV = '0123456789abcdef01234567';
const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const USER = 'bbbbbbbbbbbbbbbbbbbbbbbb';

const frame = (type: string, fields: Record<string, unknown> = {}) =>
  `event: ${type}\ndata: ${JSON.stringify({ type, ...fields })}\n\n`;

const finished = frame('RUN_FINISHED', {
  result: {
    conversation: {
      _id: CONV,
      messages: [
        { messageType: 'user_query', content: 'q' },
        { messageType: 'bot_response', content: 'Hello', citations: [] },
      ],
    },
  },
});

describe('openai_compat store:false', () => {
  let upstream: Server;
  let api: Server;
  let base = '';
  let marked: Array<[string, string, string]> = [];
  let markFails = 0;
  let upstreamCalls = 0;

  before(async () => {
    const fake = express();
    fake.use(express.json());
    fake.post(/\/api\/v1\/conversations(\/.*)?\/stream$/, (req, res) => {
      upstreamCalls += 1;
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.write(frame('CUSTOM', { name: 'conversation_created', value: { conversationId: CONV } }));
      if (req.body.query === 'hang') return;
      res.end(finished);
    });
    upstream = await new Promise<Server>((r) => {
      const s = fake.listen(0, '127.0.0.1', () => r(s));
    });
    const deps = {
      appConfig: {
        esBackend: `http://127.0.0.1:${(upstream.address() as AddressInfo).port}`,
        frontendUrl: 'https://app.test',
      } as any,
      readModels: async () => ({
        llm: [{ modelKey: 'key-gpt', provider: 'openAI', configuration: { model: 'gpt-5' }, isDefault: true }],
      }),
    };
    const app = express();
    app.use(express.json());
    app.use((req, _res, next) => {
      (req as any).user = { orgId: ORG, userId: USER };
      next();
    });
    app.post('/chat/completions', createChatCompletion(deps));
    app.post('/responses', createResponse(deps));
    api = await new Promise<Server>((r) => {
      const s = app.listen(0, '127.0.0.1', () => r(s));
    });
    base = `http://127.0.0.1:${(api.address() as AddressInfo).port}`;
  });

  after(() => {
    api.close();
    upstream.close();
    setConversationRepository();
  });

  beforeEach(() => {
    registerUpstreams({ nodejs: [`http://127.0.0.1:${(upstream.address() as AddressInfo).port}`] });
    marked = [];
    markFails = 0;
    upstreamCalls = 0;
    setConversationRepository({
      markEphemeral: async (orgId: string, id: string, userId: string) => {
        if (markFails > 0) {
          markFails -= 1;
          throw new Error('store down');
        }
        marked.push([orgId, id, userId]);
        return true;
      },
    } as unknown as ConversationRepository);
  });
  afterEach(() => registerUpstreams({}));

  const post = (path: string, body: unknown, signal?: AbortSignal) =>
    fetch(`${base}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer t' },
      body: JSON.stringify(body),
      signal,
    });

  const until = async (cond: () => boolean) => {
    for (let i = 0; i < 100 && !cond(); i += 1) await new Promise((r) => setTimeout(r, 20));
  };

  it('store false marks the conversation ephemeral after a completion', async () => {
    const res = await post('/chat/completions', {
      model: 'gpt-5',
      store: false,
      messages: [{ role: 'user', content: 'hi' }],
    });
    expect(res.status).to.equal(200);
    await until(() => marked.length > 0);
    expect(marked).to.deep.equal([[ORG, CONV, USER]]);
  });

  it('store absent persists as before', async () => {
    await (await post('/chat/completions', { model: 'gpt-5', messages: [{ role: 'user', content: 'hi' }] })).json();
    const first = await (await post('/responses', { model: 'gpt-5', input: 'hi' })).json();
    expect(conversationIdFromResponseId(first.id)).to.equal(CONV);
    expect(marked).to.deep.equal([]);
  });

  it('store false response id does not resolve to the conversation', async () => {
    const body = await (await post('/responses', { model: 'gpt-5', input: 'hi', store: false })).json();
    expect(body.status).to.equal('completed');
    expect(body.id).to.match(/^resp_/);
    expect(conversationIdFromResponseId(body.id)).to.equal(null);
    await until(() => marked.length > 0);
    expect(marked).to.deep.equal([[ORG, CONV, USER]]);
  });

  it('store false with previous_response_id returns 400 before any run', async () => {
    const res = await post('/responses', {
      model: 'gpt-5',
      input: 'hi',
      store: false,
      previous_response_id: `resp_${CONV}_abcd`,
    });
    expect(res.status).to.equal(400);
    expect((await res.json()).error).to.include({ param: 'previous_response_id' });
    expect(upstreamCalls).to.equal(0);
    expect(marked).to.deep.equal([]);
  });

  it('client abort still marks ephemeral', async () => {
    const controller = new AbortController();
    const pending = post(
      '/chat/completions',
      { model: 'gpt-5', store: false, stream: true, messages: [{ role: 'user', content: 'hang' }] },
      controller.signal,
    ).then(async (res) => {
      await until(() => upstreamCalls > 0);
      controller.abort();
      await res.text().catch(() => '');
    }, () => undefined);
    await pending;
    await until(() => marked.length > 0);
    expect(marked).to.deep.equal([[ORG, CONV, USER]]);
  });

  it('retries a failed mark once and never fails the answer', async () => {
    markFails = 1;
    const res = await post('/chat/completions', {
      model: 'gpt-5',
      store: false,
      messages: [{ role: 'user', content: 'hi' }],
    });
    expect(res.status).to.equal(200);
    await until(() => marked.length > 0);
    expect(marked).to.have.length(1);
  });
});
