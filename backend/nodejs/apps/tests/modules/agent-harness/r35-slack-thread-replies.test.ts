/**
 * R35-SLACK D-SLACK-ASK (R34FIX-FU-2): a Slack turn whose stream ended before its run (it handed off at an approval
 * card, or the bot went away) gets the run's end posted in its thread, once, by the bot that answers the thread; a run
 * the bot still reads is the bot's to post. The thread is the run's own (`input.reply`), pinned by the Slack route
 * from the verified bot and never sent to a worker.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { registerUpstreams } from '../../../src/libs/http/upstream-call';
import { setConversationRepository } from '../../../src/libs/repositories/conversation';
import { InMemoryInboxStore } from '../../../src/modules/agent-harness/adapters/in-memory-inbox-store';
import { RunWatchRegistry, slackThreadViewer } from '../../../src/modules/agent-harness/application/run-end-notices';
import {
  type SlackThreadPoster,
  ThreadReplyService,
} from '../../../src/modules/agent-harness/application/thread-replies';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { workerInput } from '../../../src/modules/agent-harness/domain/worker-input';
import {
  chatTurnFieldRole,
  SLACK_THREAD_FIELD,
  slackReply,
} from '../../../src/modules/agent-harness/transport/chat-turn-route';
import { SlackBotThreadReplies } from '../../../src/modules/enterprise_search/adapters/slack-thread-replies';
import { configureVisibility, resetVisibility } from '../../../src/modules/enterprise_search/services/conversation/privacy/visibility';
import { accessCheckBreakers } from '../../../src/modules/enterprise_search/utils/access-check-breaker';
import { redactRunConversationFor } from '../../../src/modules/enterprise_search/utils/utils';
import { registerAppUpstreams } from '../../../src/modules/tokens_manager/config/config';
import { FakeAIBackend } from '../enterprise_search/controller/chat-test-harness';
import { answersWithoutLabels } from '../enterprise_search/helpers/unlabelled-store';

const NOW = 1_700_000_000_000;
const THREAD = { botId: 'bot-1', channel: 'C0E2E', threadTs: '1794543996.000004' };
const ANSWER = {
  _id: 'c1',
  messages: [
    { messageType: 'user_query', content: 'make a ticket' },
    { messageType: 'bot_response', content: 'Created the ticket **ACME-1**.', citations: [] },
  ],
};

const run = (over: Partial<HarnessRun> = {}): HarnessRun =>
  ({
    runId: 'r1',
    orgId: 'o1',
    sessionId: 'c1',
    actorId: 'ana',
    status: 'completed',
    outcome: 'answer',
    idempotencyKey: 'turn-1',
    input: { query: 'make a ticket', reply: { slack: THREAD } },
    ...over,
  }) as HarnessRun;

function world() {
  const store = new InMemoryInboxStore();
  const posted: Array<Parameters<SlackThreadPoster['post']>[0]> = [];
  const service = new ThreadReplyService({
    leases: store,
    claims: store,
    conversations: { finishedConversation: async () => ANSWER },
    view: async (_viewer, conversation) => conversation,
    poster: {
      post: async (reply) => {
        posted.push(reply);
        return 'posted';
      },
    },
    now: () => NOW,
  });
  return { store, posted, service };
}

describe('R35-SLACK D-SLACK-ASK: a Slack run that ends after its stream gets its end in the thread', () => {
  it('SLACKREPLY-1: an unwatched end is posted once, with the finished conversation and its link', async () => {
    const { service, posted } = world();
    expect(await service.runEnded(run({ agentKey: 'agent-1' }))).to.equal('posted');
    expect(await service.runEnded(run({ agentKey: 'agent-1' }))).to.equal('claimed_elsewhere');
    expect(posted).to.deep.equal([
      {
        orgId: 'o1',
        ...THREAD,
        end: 'answered',
        conversation: ANSWER,
        link: '/chat/?agentId=agent-1&conversationId=c1',
      },
    ]);
  });

  it("SLACKREPLY-2: while the bot's stream reads the run it is the bot's to post; the web app watching is not", async () => {
    const { service, store, posted } = world();
    const watchers = new RunWatchRegistry(store, { now: () => NOW });
    const web = watchers.watch({ orgId: 'o1', userId: 'ana', sessionId: 'c1' });
    expect(await service.runEnded(run({ runId: 'r-web' }))).to.equal('posted');
    web();
    const slack = watchers.watch({ orgId: 'o1', userId: slackThreadViewer('ana'), sessionId: 'c1' });
    await new Promise((resolve) => setImmediate(resolve));
    expect(await service.runEnded(run({ runId: 'r-slack' }))).to.equal('watched');
    slack();
    expect(posted.map((p) => p.end)).to.deep.equal(['answered']);
  });

  it('SLACKREPLY-3: a failed or stopped run is said so without a conversation; a running one, a job and a web run are not posted', async () => {
    const { service, posted } = world();
    expect(await service.runEnded(run({ runId: 'f', status: 'failed' }))).to.equal('posted');
    expect(await service.runEnded(run({ runId: 'x', status: 'cancelled' }))).to.equal('posted');
    expect(posted.map((p) => [p.end, p.conversation])).to.deep.equal([
      ['failed', null],
      ['cancelled', null],
    ]);
    expect(await service.runEnded(run({ runId: 'w', status: 'running' }))).to.equal('not_ended');
    expect(
      await service.runEnded(run({ runId: 'c', parent: { runId: 'r1', invocationId: 'inv-1', depth: 1 } } as Partial<HarnessRun>)),
    ).to.equal('no_thread');
    expect(await service.runEnded(run({ runId: 'web', input: { query: 'q' } } as Partial<HarnessRun>))).to.equal(
      'no_thread',
    );
  });

  it('SLACKREPLY-4: the thread is Node\'s alone: a worker never reads it', () => {
    const input = workerInput({ input: run().input, requires: { foldVersion: 0, features: [] } } as Pick<HarnessRun, 'input' | 'requires'>);
    expect(input).to.not.have.property('reply');
    expect(input).to.have.property('query', 'make a ticket');
  });
});

describe('R35-SLACK D-SLACK-ASK: the Slack route pins the thread from the verified bot', () => {
  const req = (configId?: string) =>
    ({ tokenPayload: configId === undefined ? { email: 'ana@x.test' } : { email: 'ana@x.test', configId } }) as never;

  it('SLACKROUTE-1: the body names the thread, the token names the bot', () => {
    const body = { [SLACK_THREAD_FIELD]: { channel: 'C0E2E', threadTs: '1794543996.000004' } };
    expect(slackReply(req('bot-1'), body)).to.deep.equal({ slack: THREAD });
    expect(chatTurnFieldRole(SLACK_THREAD_FIELD)).to.equal('served');
  });

  it('SLACKROUTE-2: no bot in the token, or a thread that is not one, pins nothing', () => {
    const good = { channel: 'C0E2E', threadTs: '1794543996.000004' };
    expect(slackReply(req(), { slackThread: good })).to.equal(undefined);
    expect(slackReply(req('bot-1'), { slackThread: { ...good, channel: '<!channel>' } })).to.equal(undefined);
    expect(slackReply(req('bot-1'), { slackThread: { ...good, threadTs: 'now' } })).to.equal(undefined);
    expect(slackReply(req('bot-1'), {})).to.equal(undefined);
  });
});

describe('R35-SLACK D-SLACK-ASK: the bot that answers the thread posts the end there', () => {
  function poster(bots: Array<{ botId?: string; botToken: string }>) {
    const sent: Array<{ token: string; args: Record<string, unknown> }> = [];
    const replies = new SlackBotThreadReplies(
      async () => bots,
      (token) => ({
        chat: {
          postMessage: async (args) => {
            sent.push({ token, args: args as Record<string, unknown> });
            return { ok: true };
          },
        },
      }),
      () => 'https://pipeshub.example/',
    );
    return { replies, sent };
  }
  const reply = (over: Partial<Parameters<SlackThreadPoster['post']>[0]> = {}) => ({
    orgId: 'o1',
    ...THREAD,
    end: 'answered' as const,
    conversation: ANSWER,
    link: '/chat/?conversationId=c1',
    ...over,
  });

  it("SLACKPOST-1: the answer is posted in the thread as the bot composes its own answer, with that bot's token", async () => {
    const { replies, sent } = poster([{ botId: 'other', botToken: 'xoxb-other' }, { botId: 'bot-1', botToken: 'xoxb-1' }]);
    expect(await replies.post(reply())).to.equal('posted');
    expect(sent).to.have.length(1);
    expect(sent[0]!.token).to.equal('xoxb-1');
    expect(sent[0]!.args).to.include({ channel: 'C0E2E', thread_ts: THREAD.threadTs, unfurl_links: false });
    expect(JSON.stringify(sent[0]!.args['blocks'])).to.contain('Created the ticket *ACME-1*');
    expect(sent[0]!.args['text']).to.contain('Created the ticket *ACME-1*');
  });

  it('SLACKPOST-2: a failed run says so and links the conversation; a removed bot posts nothing', async () => {
    const { replies, sent } = poster([{ botId: 'bot-1', botToken: 'xoxb-1' }]);
    await replies.post(reply({ end: 'failed', conversation: null }));
    expect(sent[0]!.args['text']).to.equal(
      "I couldn't finish this. <https://pipeshub.example/chat/?conversationId=c1|Open the conversation in PipesHub> to see what happened.",
    );
    expect(await poster([]).replies.post(reply())).to.equal('skipped');
  });
});

describe("a Slack run's answer is posted as the person who asked may read it when it is posted", () => {
  const ORG = 'aaaaaaaaaaaaaaaaaaaaaaaa';
  const CHAT = 'bbbbbbbbbbbbbbbbbbbbbbbb';
  const DANA = 'd00000000000000000000001';
  const LINK = `<https://pipeshub.example/chat/?conversationId=${CHAT}|Open the conversation in PipesHub>`;
  const HIDDEN = "This answer is hidden because it used a source you don't have access to, for example a connector or file whose sharing was changed. Ask your admin if you need it.";
  const UNCHECKED = "We couldn't check your access to the sources this answer used, so it's hidden for now. Try again in a moment.";
  const appConfig = { aiBackend: 'http://ai.test', iamBackend: 'http://iam.test', jwtSecret: 'test-jwt-secret', scopedJwtSecret: 'test-scoped-secret' } as never;
  const cite = (recordId: string, n: number) => ({
    citationId: `c-${recordId}`,
    citationData: { _id: `c-${recordId}`, chunkIndex: n, content: `SNIPPET-${recordId}`, metadata: { recordId, recordName: `NAME-${recordId}`, webUrl: `/record/${recordId}` } },
  });
  /** An answer from two files that made a third; anything of it in a post is one of these. */
  const ANSWER_WORDS = /FACT-|NAME-rec|SNIPPET-|report\.csv|rec-made/;
  let readable: string[];
  let deleted: string[];
  let status: number;

  beforeEach(() => {
    readable = ['rec-a', 'rec-b', 'rec-made'];
    deleted = [];
    status = 200;
    accessCheckBreakers.reset();
    registerAppUpstreams(appConfig);
    setConversationRepository({ listLabelledAnswers: answersWithoutLabels, listRedactedRecordIds: async () => [] } as never);
    configureVisibility({ rowsUpTo: async () => [] });
    const backend = new FakeAIBackend();
    backend.install();
    backend.replyWith(/\/api\/v1\/chat\/records\/access$/, ({ body }) => {
      const { recordIds } = body as { recordIds: string[] };
      return {
        status,
        body: {
          accessible: recordIds.filter((id) => readable.includes(id)),
          deleted: recordIds.filter((id) => deleted.includes(id)),
          published: [],
          accessibleUrls: [],
          unmatchedUrls: [],
        },
      };
    });
  });
  afterEach(() => {
    setConversationRepository();
    resetVisibility();
    registerUpstreams({});
    sinon.restore();
  });

  /** The run read both files, waited on a card in its thread, and ended after the bot's stream did. */
  function ended(over: { stored?: () => Promise<Record<string, unknown> | null>; view?: () => Promise<never> } = {}) {
    const store = new InMemoryInboxStore();
    const sent: Array<Record<string, unknown>> = [];
    const stored = async () => ({
      _id: CHAT,
      initiator: DANA,
      messages: [
        { _id: '000000000000000000000001', messageType: 'user_query', content: 'compare them', createdAt: new Date(1) },
        {
          _id: '000000000000000000000002',
          messageType: 'bot_response',
          runId: 'r1',
          content: 'FACT-a [1] and FACT-b [2].\n\n::artifact[report.csv](record:rec-made){text/csv|10|rec-made|v1}',
          citations: [cite('rec-a', 1), cite('rec-b', 2)],
          sourcesRead: { recordIds: ['rec-a', 'rec-b'], complete: true, callsCounted: true },
          sourcesGiven: { recordIds: [], complete: true },
          createdAt: new Date(2),
        },
      ],
    });
    const service = new ThreadReplyService({
      leases: store,
      claims: store,
      conversations: { finishedConversation: over.stored ?? stored },
      view: over.view ?? ((viewer, conversation, opts) => redactRunConversationFor(appConfig, viewer, conversation, opts)),
      poster: new SlackBotThreadReplies(
        async () => [{ botId: 'bot-1', botToken: 'xoxb-1' }],
        () => ({ chat: { postMessage: async (args) => void sent.push(args) } }),
        () => 'https://pipeshub.example/',
      ),
      now: () => NOW,
    });
    const end = () => service.runEnded(run({ orgId: ORG, sessionId: CHAT, actorId: DANA }));
    return { sent, end };
  }
  const onlySaid = (sent: Array<Record<string, unknown>>, text: string) => {
    expect(JSON.stringify(sent)).to.not.match(ANSWER_WORDS);
    expect(sent.map((m) => m['text'])).to.deep.equal([text]);
  };

  it('nothing closed: the whole answer, its sources and its file, once, also when the end is told again', async () => {
    const { sent, end } = ended();
    expect(await end()).to.equal('posted');
    const posts = sent.length;
    const body = JSON.stringify(sent);
    for (const part of ['FACT-a', 'FACT-b', 'NAME-rec-a', 'NAME-rec-b', 'report.csv']) expect(body, part).to.include(part);
    expect(body).to.not.include('Open the conversation in PipesHub');
    expect(await end()).to.equal('claimed_elsewhere');
    expect(sent).to.have.length(posts);
  });

  it('both files closed before the run ended: the words the chat has for it and its link, once', async () => {
    readable = [];
    const { sent, end } = ended();
    expect(await end()).to.equal('posted');
    onlySaid(sent, `${HIDDEN} ${LINK}`);
    expect(await end()).to.equal('claimed_elsewhere');
    expect(sent).to.have.length(1);
  });

  it('one closed between the end and the post, the other still open: none of the answer, not half of it', async () => {
    const world = ended();
    readable = ['rec-b', 'rec-made'];
    expect(await world.end()).to.equal('posted');
    onlySaid(world.sent, `${HIDDEN} ${LINK}`);
  });

  it('a file it read was deleted: none of it, and its link', async () => {
    readable = ['rec-b', 'rec-made'];
    deleted = ['rec-a'];
    const { sent, end } = ended();
    expect(await end()).to.equal('posted');
    expect(JSON.stringify(sent)).to.not.match(ANSWER_WORDS);
    expect(sent).to.have.length(1);
    expect(String(sent[0]!['text']).endsWith(` ${LINK}`)).to.equal(true);
  });

  for (const [what, code] of [["the person who asked was removed", 403], ['the check is down', 503]] as const) {
    it(`${what}: none of it, and the thread is told that it couldn't be checked`, async () => {
      status = code;
      const { sent, end } = ended();
      expect(await end()).to.equal('posted');
      onlySaid(sent, `${UNCHECKED} ${LINK}`);
    });
  }

  it('the chat, or its check, cannot be read at all: the same words, once, and no silence', async () => {
    const down = () => Promise.reject(new Error('down'));
    for (const over of [{ stored: down }, { view: down }]) {
      const { sent, end } = ended(over);
      expect(await end()).to.equal('posted');
      onlySaid(sent, `${UNCHECKED} ${LINK}`);
      expect(await end()).to.equal('claimed_elsewhere');
    }
  });
});
