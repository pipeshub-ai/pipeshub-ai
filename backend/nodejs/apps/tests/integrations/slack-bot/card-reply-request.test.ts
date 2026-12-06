import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';

/**
 * The bot's turn cannot be loaded in a unit test (the module starts the app), so these hold its lines that send a
 * reply to a question card: `ask-user-reply.test.ts` tests the functions they call. Each pattern is one whole line or
 * statement of `index.ts`.
 */
const source = readFileSync(
  join(__dirname, '../../../src/integrations/slack-bot/src/index.ts'),
  'utf8',
);
const count = (re: RegExp): number => source.match(re)?.length ?? 0;
const between = (from: string, to: string): string => {
  const start = source.indexOf(from);
  const end = source.indexOf(to, start);
  expect(start, from).to.be.greaterThan(-1);
  expect(end, to).to.be.greaterThan(start);
  return source.slice(start, end);
};

describe('Slack bot: the chat request for a reply to a question card', () => {
  const request = () =>
    between('const url = buildChatStreamUrl(', 'const responseStream =');

  it('sends the reply as the card reads it (query and answers), with its Slack message id', () => {
    expect(
      count(
        /^ {4}let cardFields: \{ query: string; answers\?: CardAnswer\[\] \} = \{ query \};$/gm,
      ),
      'with no open card, the reply as it came',
    ).to.equal(1);
    expect(
      count(
        /^ {6}cardFields = cardReplyRequestFields\(\s*openCard,\s*resolvedLines\.join\('\\n'\),\s*query,?\s*\);$/gm,
      ),
      'read against the open card',
    ).to.equal(1);
    expect(request(), 'the card fields are the request body').to.match(
      /^ {8}\.\.\.cardFields,$/m,
    );
    expect(request(), 'no bare query beside them').to.not.match(/^ {8}query,$/m);
    expect(request(), 'the message id').to.match(
      /^ {8}clientMessageId: slackClientMessageId\(typedMessage\),$/m,
    );
  });

  it('reads the open card only in a direct message, and closes it once read', () => {
    expect(
      count(
        /^ {4}const openCard =\s*conversation && isDirectMessageChannel\(typedMessage\.channel\)\s*\? readOpenCard\(cardKey\)\s*: null;$/gm,
      ),
    ).to.equal(1);
    expect(count(/readOpenCard\(/g), 'read nowhere else').to.equal(1);
    expect(source).to.match(/^ {4}if \(openCard\) \{\s*closeOpenCard\(cardKey\);$/m);
  });

  it('opens the card again when the request fails, as far as the failure says the server did not take it', () => {
    expect(request()).to.match(
      /^ {4}request\.catch\(\(error: unknown\) => \{\s*if \(openCard\) reopenCardAfterFailedReply\(cardKey, openCard, error\);\s*\}\);\s*const response = await request;$/m,
    );
  });

  it("shows a failed turn's error row once, before the newest answer is read", () => {
    const branch = between(
      "if (finalRow?.messageType === 'error') {",
      'const botResponse = newestBotResponse(conversationData.messages);',
    );
    expect(branch).to.match(
      /^if \(finalRow\?\.messageType === 'error'\) \{\s*\/\/[^\n]*\n\s*await deleteStreamMessages\(\);\s*await sendOrUpdateNonStreamMessage\(\s*resolveSlackErrorMessage\(finalRow\.content\),?\s*\);\s*return;\s*\}/,
    );
    expect(
      count(/^ {4}const finalRow = finalTurnRow\(conversationData\.messages\);$/gm),
    ).to.equal(1);
  });
});
