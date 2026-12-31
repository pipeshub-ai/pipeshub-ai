import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { readFileSync } from 'fs';
import { join } from 'path';
import {
  coerceAskUserQuestionEvent,
  formatAskUserQuestionMrkdwn,
} from '../../../src/integrations/slack-bot/src/utils/ask-user-format';
import {
  holdsRecordOptions,
  slackCard,
  withoutRecordNames,
} from '../../../src/integrations/slack-bot/src/utils/ask-user-card-source';
import { createSlackAGUIEventHandler } from '../../../src/integrations/slack-bot/src/utils/agui-stream';
import { storedCardForm } from '../../../src/libs/utils/card-options-access';
import { redactConversationFor } from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';

/**
 * Slack shows a card of records the way the web does: from the conversation the turn ends with, which the server
 * renders for its reader (names only for records that reader can read now). The live frame never holds a name, and
 * without that conversation the card shows its neutral names.
 */
const appConfig: any = {
  aiBackend: 'http://localhost:8000',
  jwtSecret: 'test-jwt-secret',
  scopedJwtSecret: 'test-scoped-secret',
};
const USER = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const ORG = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const NAME_A = 'Plan for the north site';
const NAME_B = 'Plan for the south site';
const DM = { options: true };

const stored = storedCardForm({
  name: 'ask_user_question',
  questions: [
    {
      uuid: 'q-1',
      question: 'Several documents match. Which one should I use?',
      options: [
        { id: 'o1', label: 'Option 1', recordId: 'rec-a' },
        { id: 'o2', label: 'Option 2', recordId: 'rec-b' },
      ],
    },
  ],
}) as Record<string, unknown>;
/** The frame the stream sends: the stored, neutral card. */
const liveFrame = { status: 'success', toolData: stored };
const conversation = () => ({
  _id: 'c1',
  initiator: USER,
  messages: [
    {
      _id: 'm1',
      messageType: 'user_query',
      content: 'Find the plan',
      senderId: USER,
    },
    {
      _id: 'm2',
      messageType: 'tool_call',
      content: '',
      senderId: USER,
      tools: [{ toolName: 'ask_user_question', toolResult: stored }],
    },
  ],
});
const stubCheck = (accessible: string[], names: Record<string, string>) => {
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok');
  sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
    statusCode: 200,
    data: { accessible, accessibleUrls: [], names },
    msg: '',
  } as any);
};
/** The conversation the turn ends with, as the server sends it to this reader (web and Slack alike). */
const endOfTurn = () =>
  redactConversationFor(
    appConfig,
    { userId: USER, orgId: ORG },
    conversation(),
  );
const webLabels = (conv: any): string[] => {
  const tool = conv.messages.find((m: any) => m.messageType === 'tool_call')
    .tools[0];
  const card =
    typeof tool.toolResult === 'string'
      ? JSON.parse(tool.toolResult)
      : tool.toolResult;
  return card.questions[0].options.map((o: any) => o.label);
};
const slackLabels = (event: any): string[] =>
  event.toolData.questions[0].options.map((o: any) => o.label);

describe('Slack shows a card of records from the conversation the turn ends with', () => {
  afterEach(() => sinon.restore());

  it('Slack and the web render the same card through the same path', async () => {
    stubCheck(['rec-a', 'rec-b'], { 'rec-a': NAME_A, 'rec-b': NAME_B });
    const conv = await endOfTurn();
    const shown = slackCard(coerceAskUserQuestionEvent(liveFrame)!, conv)!;
    expect(webLabels(conv)).to.deep.equal([NAME_A, NAME_B]);
    expect(slackLabels(shown)).to.deep.equal(webLabels(conv));
    expect(formatAskUserQuestionMrkdwn(shown, DM))
      .to.contain(NAME_A)
      .and.to.contain(NAME_B);
  });

  it('a Slack reader without access sees "Option N", never a name', async () => {
    stubCheck(['rec-b'], {});
    const conv = await endOfTurn();
    const text = formatAskUserQuestionMrkdwn(
      slackCard(coerceAskUserQuestionEvent(liveFrame)!, conv)!,
      DM,
    )!;
    expect(text).to.not.match(/Plan for the/);
    expect(text).to.contain('Option 2');
  });

  it('a reader who can read no option of the card gets no card at all', async () => {
    stubCheck([], {});
    const conv = await endOfTurn();
    expect(slackCard(coerceAskUserQuestionEvent(liveFrame)!, conv)).to.equal(
      null,
    );
  });

  it('no conversation (the deadline passed) gives "Option N"', () => {
    const text = formatAskUserQuestionMrkdwn(
      slackCard(coerceAskUserQuestionEvent(liveFrame)!, null)!,
      DM,
    )!;
    expect(text).to.not.match(/Plan for the/);
    expect(text).to.contain('Option 1').and.to.contain('Option 2');
  });

  for (const [what, conv] of [
    ['a conversation with no messages', { _id: 'c1' }],
    [
      'a conversation whose card is another one',
      {
        messages: [
          {
            messageType: 'tool_call',
            tools: [
              {
                toolName: 'ask_user_question',
                toolResult: {
                  questions: [
                    {
                      uuid: 'q-other',
                      question: 'Q',
                      options: [{ id: 'x', label: NAME_A, recordId: 'rec-a' }],
                    },
                  ],
                },
              },
            ],
          },
        ],
      },
    ],
  ] as const) {
    it(`${what} gives no card`, () => {
      expect(slackCard(coerceAskUserQuestionEvent(liveFrame)!, conv)).to.equal(
        null,
      );
    });
  }

  it('no name is in the live frame Slack receives, and a card of records waits for the end of the turn', () => {
    const seen: unknown[] = [];
    const handler = createSlackAGUIEventHandler({
      onAskUserQuestion: (e) => seen.push(e),
    });
    handler({
      event: 'CUSTOM',
      data: { type: 'CUSTOM', name: 'ask_user_question', value: liveFrame },
    } as any);
    expect(seen).to.have.length(1);
    expect(JSON.stringify(seen)).to.not.match(/Plan for the/);
    expect(holdsRecordOptions(seen[0] as any)).to.equal(true);
    // A card that names no record is shown as it arrives.
    expect(
      holdsRecordOptions(
        coerceAskUserQuestionEvent({
          questions: [
            {
              uuid: 'q',
              question: 'Which report?',
              options: [{ id: 'a', label: 'Sales' }],
            },
          ],
        })!,
      ),
    ).to.equal(false);
  });

  it('the card kept for reading the reply holds no name and numbers the options as shown', async () => {
    stubCheck(['rec-a', 'rec-b'], { 'rec-a': NAME_A, 'rec-b': NAME_B });
    const live = coerceAskUserQuestionEvent(liveFrame)!;
    const shown = slackCard(live, await endOfTurn())!;
    const kept = withoutRecordNames(shown.toolData!, live.toolData!);
    expect(JSON.stringify(kept)).to.not.match(/Plan for the/);
    expect(
      kept.questions[0]!.options.map((o) => [o.id, o.label]),
    ).to.deep.equal([
      ['o1', 'Option 1'],
      ['o2', 'Option 2'],
    ]);
  });

  it('the bot passes every card frame, its stream callbacks and the end of the turn through the card turn', () => {
    // The bot's turn cannot be loaded in a unit test (the module starts the app); `ask-user-card-turn.test.ts`
    // drives the card turn itself. This holds the bot's wiring to it: each line a whole statement, made once.
    const source = readFileSync(
      join(__dirname, '../../../src/integrations/slack-bot/src/index.ts'),
      'utf8',
    );
    const count = (re: RegExp): number => source.match(re)?.length ?? 0;
    const handler = source.slice(
      source.indexOf('const handleAskUserQuestion'),
      source.indexOf('const handleArtifact'),
    );
    expect(
      handler.match(/^ *askUserCards\.frame\(payload, fromToolCall\);$/gm),
      'every card frame goes to the card turn, unconditionally',
    ).to.have.length(1);
    expect(count(/askUserCards\.frame\(/g), 'frame is called once').to.equal(1);
    expect(handler, 'no card is posted from the frame').to.not.match(
      /postAskUserCard\(/,
    );
    expect(
      count(
        /^ {4}const aguiHandler = createSlackAGUIEventHandler\(\s*askUserCards\.wrap\(streamCallbacks\),?\s*\);$/gm,
      ),
      'the one stream handler is built from the wrapped callbacks',
    ).to.equal(1);
    expect(
      count(/createSlackAGUIEventHandler\(/g),
      'no other stream handler',
    ).to.equal(1);
    expect(source, 'the held card is shown at the end').to.match(
      /const showHeldRecordCard = async \(\): Promise<void> => \{\s*if \(askUserCards\.end\(\) === 'withheld'\) await settleActivityMessage\(\);\s*await queuedStreamAppend;\s*\};/,
    );
    expect(
      count(/^ *await showHeldRecordCard\(\);$/gm),
      'shown when the stream ends and when it fails, unconditionally',
    ).to.equal(2);
    expect(count(/showHeldRecordCard\(\)/g), 'and nowhere else').to.equal(2);
    expect(
      count(/^ *await settleActivityMessage\(\);$/gm),
      'a turn with no card settles its placeholder the same way',
    ).to.equal(1);
    // A withheld card is settled after the card was asked, so the timeline update must be let through then.
    expect(source, 'the timeline is settled after a card too').to.match(
      /const settleActivityMessage = async \(\): Promise<void> => \{\s*if \(activityBuilder\.hasTimeline\(\)\) \{\s*activityBuilder\.setStatus\(''\);\s*await updateActivityMessage\(activityBuilder\.format\(\), \{\s*allowAfterAskUser: true,?\s*\}\);\s*\} else if \(waitingMessageTs\) \{/,
    );
  });
});
