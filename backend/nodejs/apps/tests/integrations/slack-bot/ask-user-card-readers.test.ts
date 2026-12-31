import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  coerceAskUserQuestionEvent,
  formatAskUserQuestionMrkdwn,
} from '../../../src/integrations/slack-bot/src/utils/ask-user-format';
import {
  slackCard,
  withoutRecordNames,
} from '../../../src/integrations/slack-bot/src/utils/ask-user-card-source';
import { resolveCardReply } from '../../../src/integrations/slack-bot/src/utils/ask-user-reply';
import { storedCardForm } from '../../../src/libs/utils/card-options-access';
import {
  historyForModel,
  newReadable,
  redactConversationFor,
} from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';

/**
 * Slack shows a card of records from the end-of-turn conversation, as the web does, for each reader.
 * The access service is stateful and per viewer; the end-of-turn conversation is the real `redactConversationFor`.
 */
const appConfig: any = {
  aiBackend: 'http://ai.invalid',
  jwtSecret: 'test-jwt',
  scopedJwtSecret: 'test-scoped',
};
const ALICE = 'a1a1a1a1a1a1a1a1a1a1a1a1';
const ORG = 'c3c3c3c3c3c3c3c3c3c3c3c3';
const NAMES: Record<string, string> = {
  'rec-a': 'Budget memo, draft',
  'rec-b': 'Budget memo, final',
  'rec-c': 'Budget memo, v0',
};
const DM = { options: true };
let acl = new Set<string>();

const install = () => {
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok');
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (
    this: any,
  ) {
    const body =
      typeof this.body === 'string' ? JSON.parse(this.body) : this.body;
    const accessible = (body.recordIds as string[]).filter((r) => acl.has(r));
    const names: Record<string, string> = {};
    for (const id of body.recordIds ?? [])
      if (acl.has(id)) names[id] = NAMES[id]!;
    return {
      statusCode: 200,
      data: { accessible, accessibleUrls: [], unmatchedUrls: [], names },
      msg: '',
    } as any;
  });
};
const card = (uuid: string, ids: string[]) =>
  storedCardForm({
    name: 'ask_user_question',
    questions: [
      {
        uuid,
        question: 'Several documents match. Which one should I use?',
        options: ids.map((r, i) => ({
          id: `${uuid}-o${i + 1}`,
          label: `Option ${i + 1}`,
          recordId: r,
        })),
      },
    ],
  }) as Record<string, unknown>;
const row = (id: string, c: unknown) => ({
  _id: id,
  messageType: 'tool_call',
  content: '',
  senderId: ALICE,
  tools: [{ toolName: 'ask_user_question', toolResult: c }],
});
const ask = (id: string) => ({
  _id: id,
  messageType: 'user_query',
  content: 'Find the memo',
  senderId: ALICE,
});
const endOfTurn = (messages: any[], known?: any) =>
  redactConversationFor(
    appConfig,
    { userId: ALICE, orgId: ORG },
    { _id: 'c1', initiator: ALICE, messages },
    known ? { known } : {},
  );
/** What Slack posts for the card: nothing when it shows no card. */
const slackText = (
  live: Parameters<typeof slackCard>[0],
  conv: unknown,
): string => {
  const shown = slackCard(live, conv);
  return shown === null ? '' : (formatAskUserQuestionMrkdwn(shown, DM) ?? '');
};
const optionLines = (text: string): string[] =>
  text
    .split('\n')
    .filter((l) => /^\s+\d+\) /.test(l))
    .map((l) => l.trim());

describe('Slack card of records, per reader, from the end-of-turn conversation', () => {
  beforeEach(() => {
    acl = new Set();
    install();
  });
  afterEach(() => sinon.restore());

  it('a reader who can read none of the options sees no option at all, as the web does (no count of lost records)', async () => {
    acl = new Set();
    const live = coerceAskUserQuestionEvent({
      status: 'success',
      toolData: card('q-now', ['rec-a', 'rec-b', 'rec-c']),
    })!;
    const conv = await endOfTurn([
      ask('m1'),
      row('m2', card('q-now', ['rec-a', 'rec-b', 'rec-c'])),
    ]);
    // The web's copy holds no card for this reader.
    expect(JSON.stringify(conv)).to.not.contain('q-now');
    const text = slackText(live, conv);
    expect(
      optionLines(text),
      "Slack lists options the reader's own conversation dropped",
    ).to.deep.equal([]);
  });

  it('an older card of records in the conversation is never shown in place of the current one', async () => {
    acl = new Set(['rec-c']);
    const live = coerceAskUserQuestionEvent({
      status: 'success',
      toolData: card('q-now', ['rec-a', 'rec-b']),
    })!;
    const conv = await endOfTurn([
      ask('m0'),
      row('m1', card('q-old', ['rec-c'])),
      ask('m2'),
      row('m3', card('q-now', ['rec-a', 'rec-b'])),
    ]);
    const text = slackText(live, conv);
    expect(text).to.not.contain(NAMES['rec-c']);
  });

  it('partial access: Slack lists only the readable options by name, and "1" picks the option shown first', async () => {
    acl = new Set(['rec-b', 'rec-c']);
    const live = coerceAskUserQuestionEvent({
      status: 'success',
      toolData: card('q-now', ['rec-a', 'rec-b', 'rec-c']),
    })!;
    const conv = await endOfTurn([
      ask('m1'),
      row('m2', card('q-now', ['rec-a', 'rec-b', 'rec-c'])),
    ]);
    const shown = slackCard(live, conv)!;
    const text = formatAskUserQuestionMrkdwn(shown, DM)!;
    expect(optionLines(text)).to.deep.equal([
      `1) ${NAMES['rec-b']}`,
      `2) ${NAMES['rec-c']}`,
    ]);
    expect(text).to.not.contain(NAMES['rec-a']);
    const kept = withoutRecordNames(shown.toolData!, live.toolData!);
    expect(JSON.stringify(kept)).to.not.contain('Budget memo');
    const reply = resolveCardReply(kept, '1')!;
    expect(reply.answers).to.deep.equal([
      { questionUuid: 'q-now', optionIds: ['q-now-o2'] },
    ]);
    expect(reply.text).to.not.contain('Budget memo');
  });

  it('a record cited earlier in the conversation is named on the card, though model history checked it first without names', async () => {
    acl = new Set(['rec-a', 'rec-b']);
    const earlier = [
      ask('m0'),
      {
        _id: 'm1',
        messageType: 'bot_response',
        content: 'See [1]',
        senderId: ALICE,
        citations: [{ citationData: { metadata: { recordId: 'rec-a' } } }],
      },
    ];
    const known = newReadable();
    await historyForModel(
      appConfig,
      { userId: ALICE, orgId: ORG },
      earlier as any,
      known,
      { agentKey: undefined, ownerId: ALICE },
    );
    const live = coerceAskUserQuestionEvent({
      status: 'success',
      toolData: card('q-now', ['rec-a', 'rec-b']),
    })!;
    const conv = await endOfTurn(
      [...earlier, ask('m2'), row('m3', card('q-now', ['rec-a', 'rec-b']))],
      known,
    );
    const text = slackText(live, conv);
    expect(optionLines(text)).to.deep.equal([
      `1) ${NAMES['rec-a']}`,
      `2) ${NAMES['rec-b']}`,
    ]);
  });

  it('the end-of-turn check is down (503): the web copy holds no card, and Slack shows no picker', async () => {
    sinon.restore();
    sinon
      .stub(AuthTokenService.prototype, 'generateScopedToken')
      .returns('tok');
    sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .resolves({ statusCode: 503, data: {}, msg: '' } as any);
    const live = coerceAskUserQuestionEvent({
      status: 'success',
      toolData: card('q-now', ['rec-a', 'rec-b']),
    })!;
    const conv = await endOfTurn([
      ask('m1'),
      row('m2', card('q-now', ['rec-a', 'rec-b'])),
    ]);
    expect(JSON.stringify(conv)).to.not.contain('q-now');
    const text = slackText(live, conv);
    expect(
      optionLines(text),
      'Slack shows a picker the failed check did not confirm',
    ).to.deep.equal([]);
  });

  it('the kept card never takes a name, even for an option the live card does not hold', () => {
    const live = coerceAskUserQuestionEvent({
      status: 'success',
      toolData: card('q-now', ['rec-a']),
    })!;
    const shown = {
      ...live.toolData!,
      questions: [
        {
          ...live.toolData!.questions[0]!,
          options: [
            {
              id: 'stray',
              label: 'Budget memo, stray',
              recordId: 'rec-x',
            } as any,
          ],
        },
      ],
    };
    const kept = withoutRecordNames(shown as any, live.toolData!);
    expect(JSON.stringify(kept)).to.not.contain('Budget memo');
  });
});
