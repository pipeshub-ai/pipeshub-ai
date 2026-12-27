/**
 * A client's message id (`clientMessageId`, which the web app and the Slack bot send with every message) no longer
 * keeps a turn on today's loop: it names the turn, so a message sent again is still one run. A turn a guard in front of
 * the harness keeps on today's loop (a chat other people read or write in) stays there, whatever its body says.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import type express from 'express';
import { keepTurnOnClassicLoop } from '../../../src/modules/agent-harness/transport/classic-turn-mark';
import { chatTurnFieldRole, chatTurnInput } from '../../../src/modules/agent-harness/transport/chat-turn-route';
import { persistedRun } from '../../contracts/support/surfaces';
import { ChatTurnHarness, logged, ORG, sseFrames, startChatTurnHarness, USER } from './support/chat-turn-harness';

describe('agent-harness: a client message id on a chat turn', () => {
  let conversation: Record<string, unknown>;
  let http: ChatTurnHarness | undefined;
  const clientMessageId = '3f2a9c1e-7b4d-4e8a-9c0f-1d2e3f4a5b6c';
  const ask = { query: 'What is the refund policy?', chatMode: 'internal_search', protocol: 'agui', clientMessageId };

  before(async () => {
    conversation = (await persistedRun('chat_answer_with_citations')).conversation;
    sinon.restore();
  });

  afterEach(async () => {
    await http?.close();
    http = undefined;
    sinon.restore();
  });

  it('is a field the durable route serves: the run input is the same without it', () => {
    expect(chatTurnFieldRole('clientMessageId')).to.equal('served');
    const without: Record<string, unknown> = { ...ask };
    delete without.clientMessageId;
    expect(chatTurnInput(ask, 'chat')).to.deep.equal(chatTurnInput(without, 'chat'));
  });

  it('a one-person turn that carries it is admitted and streamed by the harness, keyed by the message id', async () => {
    http = await startChatTurnHarness({ conversation, publicSurface: 'web' });
    const reply = await http.post('/conversations/stream', 'session', { ...ask, runId: '0b7c2a1e-4d5f-4a6b-9c8d-7e6f5a4b3c2d' });
    expect(reply.status).to.equal(200);
    const frames = sseFrames(await reply.text());
    expect(frames[0]?.id, 'a durable frame').to.be.a('string');
    expect(http.legacy.called, "today's loop never ran").to.equal(false);
    expect(http.submit.firstCall.args[0]).to.include({ idempotencyKey: `message:${clientMessageId}`, firstSubmission: false });
    expect(logged(http.lines, 'admission.legacy')).to.deep.equal([]);
  });

  it('the same message sent again with a new run id is the same run, never a second answer', async () => {
    http = await startChatTurnHarness({ conversation, publicSurface: 'web' });
    const send = (runId: string) => http!.post('/conversations/stream', 'session', { ...ask, runId });
    const first = sseFrames(await (await send('0b7c2a1e-4d5f-4a6b-9c8d-7e6f5a4b3c2d')).text());
    const again = sseFrames(await (await send('9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f')).text());
    const handle = first[0]?.data['value'] as { runId?: string };
    expect(handle?.runId).to.be.a('string');
    expect(again[0]?.data['value'], 'the resend streams the first run').to.deep.equal(handle);
    expect(logged(http.lines, 'admission.accepted').map((line) => line['replayed'])).to.deep.equal([false, true]);
    const runs = await http.store.activeRunsOfActor(ORG, USER);
    expect(runs.map((run) => run.runId), 'one run for both sends').to.deep.equal([handle.runId]);
  });

  it("a Slack resend (same message id, the message's own time, a new run id) replays the turn; a new time would be a changed question", async () => {
    http = await startChatTurnHarness({ conversation, publicSurface: 'web' });
    const slack = { ...ask, clientMessageId: 'slack:C1:1792183630.868055' };
    const send = (runId: string, currentTime: string) =>
      http!.post('/conversations/stream', 'session', { ...slack, runId, currentTime });
    const sentAt = new Date(1792183630868).toISOString();
    const first = sseFrames(await (await send('0b7c2a1e-4d5f-4a6b-9c8d-7e6f5a4b3c2d', sentAt)).text());
    const again = sseFrames(await (await send('9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f', sentAt)).text());
    expect(again[0]?.data['value'], 'the resend streams the first run').to.deep.equal(first[0]?.data['value']);
    expect(logged(http.lines, 'admission.accepted').map((line) => line['replayed'])).to.deep.equal([false, true]);
    const clock = await send('1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d', new Date(1792183930868).toISOString());
    expect(clock.status, 'a different time is a different question under the same key').to.not.equal(200);
  });

  it('a message id that cannot name the turn keeps it on today\'s loop, which checks the resend', async () => {
    http = await startChatTurnHarness({ conversation, publicSurface: 'web' });
    const reply = await http.post('/conversations/stream', 'session', { ...ask, clientMessageId: 'has a space' });
    expect(await reply.text()).to.equal('legacy');
    expect(http.submit.called).to.equal(false);
    expect(chatTurnInput({ ...ask, clientMessageId: 'has a space' }, 'chat')).to.equal(null);
    expect(chatTurnInput({ ...ask, clientMessageId: 42 }, 'chat')).to.equal(null);
  });

  it('fields that name, add or reply to people still keep the turn on today\'s loop, with the message id or without it', () => {
    for (const extra of [
      { mentions: [{ type: 'user', id: USER }] },
      { addPrincipals: [{ type: 'user', id: USER }] },
      { addAs: 'write' },
      { share: { collaborators: [] } },
      { replyTo: { messageId: 'm-1' } },
      { resume: { toolCallMessageId: 'm-2' } },
    ]) {
      expect(chatTurnInput({ ...ask, ...extra }, 'chat'), JSON.stringify(extra)).to.equal(null);
    }
  });

  it('a turn a guard in front of the harness kept on today\'s loop stays there, and nothing is admitted', async () => {
    const keep: express.RequestHandler = (req, _res, next) => {
      keepTurnOnClassicLoop(req);
      next();
    };
    http = await startChatTurnHarness({
      conversation,
      publicSurface: 'web',
      placement: { inProject: false, durable: true },
      commands: { send: keep, regenerate: keep },
    });
    const reply = await http.post('/conversations/6b1869f5afa229a213983390/messages/stream', 'session', ask);
    expect(await reply.text()).to.equal('legacy');
    expect(http.submit.called, 'admission never ran').to.equal(false);
    expect(logged(http.lines, 'admission.legacy')[0]).to.include({ reason: 'surface_request_not_supported' });
    // The same turn with no guard in front of it goes to admission.
    await http.close();
    http = await startChatTurnHarness({ conversation, publicSurface: 'web', placement: { inProject: false, durable: true } });
    await (await http.post('/conversations/6b1869f5afa229a213983390/messages/stream', 'session', ask)).text();
    expect(http.submit.called).to.equal(true);
  });
});
