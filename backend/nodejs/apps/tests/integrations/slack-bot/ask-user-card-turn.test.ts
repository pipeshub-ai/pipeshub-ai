import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { createCardTurn } from '../../../src/integrations/slack-bot/src/utils/ask-user-card-source';
import { createSlackAGUIEventHandler } from '../../../src/integrations/slack-bot/src/utils/agui-stream';
import type { AskUserQuestionPayload } from '../../../src/integrations/slack-bot/src/utils/ask-user-format';
import { storedCardForm } from '../../../src/libs/utils/card-options-access';

/**
 * A whole bot turn with a question card: the stream's frames go through the bot's real AG-UI handler, wrapped by the
 * card turn as the bot wraps it, and the turn then ends. What the bot posts and keeps is what `show` receives.
 */

const recordCard = storedCardForm({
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
const plainCard = {
  name: 'ask_user_question',
  questions: [
    {
      uuid: 'q-2',
      question: 'Which report?',
      options: [{ id: 'p1', label: 'Sales' }],
    },
  ],
};
const cardFrame = (toolData: unknown) => ({
  event: 'CUSTOM',
  data: {
    type: 'CUSTOM',
    name: 'ask_user_question',
    value: { status: 'success', toolData },
  },
});
const finished = (conversation: unknown) => ({
  event: 'RUN_FINISHED',
  data: { type: 'RUN_FINISHED', result: { conversation, meta: {} } },
});

/** Runs a turn: frames in order, then the end. Returns what was shown, and when. */
const turn = (frames: unknown[]) => {
  const shown: Array<{
    text: string;
    kept: AskUserQuestionPayload | undefined;
    atEnd: boolean;
  }> = [];
  let ended = false;
  const completed = sinon.stub();
  const cards = createCardTurn(
    (text, kept) => shown.push({ text, kept, atEnd: ended }),
    true,
  );
  const handle = createSlackAGUIEventHandler(
    cards.wrap({ onAskUserQuestion: cards.frame, onComplete: completed }),
  );
  for (const frame of frames) handle(frame as any);
  ended = true;
  const result = cards.end();
  // The stream-end path after a failure path: a second end never posts again.
  const again = cards.end();
  return { shown, completed, result, again };
};
const options = (text: string): string[] =>
  text
    .split('\n')
    .filter((l) => /^\s+\d+\) /.test(l))
    .map((l) => l.trim());

describe('a Slack bot turn with a question card', () => {
  afterEach(() => sinon.restore());

  it('no conversation by the end of the turn: the card is posted as "Option N"', () => {
    const { shown, result } = turn([cardFrame(recordCard)]);
    expect(shown).to.have.length(1);
    expect(result).to.equal('shown');
    expect(options(shown[0]!.text)).to.deep.equal([
      '1) Option 1',
      '2) Option 2',
    ]);
  });

  it('a card that names no record is posted when its frame comes', () => {
    const { shown, result } = turn([
      cardFrame(plainCard),
      finished({ _id: 'c1', messages: [] }),
    ]);
    expect(shown).to.have.length(1);
    expect(result).to.equal('none');
    expect(shown[0]!.atEnd).to.equal(false);
    expect(options(shown[0]!.text)).to.deep.equal(['1) Sales']);
  });

  // The model's call arguments come first and hold neither the question's uuid nor any option id.
  const askCall = [
    {
      event: 'TOOL_CALL_START',
      data: {
        type: 'TOOL_CALL_START',
        toolCallId: 'call-1',
        toolCallName: 'internaltools__ask_user_question',
      },
    },
    {
      event: 'TOOL_CALL_ARGS',
      data: {
        type: 'TOOL_CALL_ARGS',
        toolCallId: 'call-1',
        delta: JSON.stringify({
          user_intent: 'Pick the report',
          questions: [
            { question: 'Which report?', options: [{ label: 'Sales' }, { label: 'Ops' }] },
          ],
        }),
      },
    },
    {
      event: 'TOOL_CALL_RESULT',
      data: { type: 'TOOL_CALL_RESULT', toolCallId: 'call-1', content: '{"name": "ask_us' },
    },
  ];
  const serverCard = {
    name: 'ask_user_question',
    questions: [
      {
        uuid: 'q-saved',
        question: 'Which report?',
        options: [
          { id: 'opt_sales', label: 'Sales' },
          { id: 'opt_ops', label: 'Ops' },
        ],
      },
    ],
  };

  it("a model's question is posted from the server's card, with its saved ids, not from the call's arguments", () => {
    const { shown, result } = turn([
      ...askCall,
      cardFrame(serverCard),
      finished({ _id: 'c1', messages: [] }),
    ]);
    expect(shown).to.have.length(1);
    expect(shown[0]!.atEnd).to.equal(false);
    expect(options(shown[0]!.text)).to.deep.equal(['1) Sales', '2) Ops']);
    expect(shown[0]!.kept!.questions[0]!.uuid).to.equal('q-saved');
    expect(shown[0]!.kept!.questions[0]!.options.map((o) => o.id)).to.deep.equal(['opt_sales', 'opt_ops']);
    expect(result).to.equal('none');
  });

  it("when the server's card never comes, the question alone is posted at the end and nothing is kept to read a number by", () => {
    const { shown, result } = turn([...askCall, finished({ _id: 'c1', messages: [] })]);
    expect(shown).to.have.length(1);
    expect(shown[0]!.atEnd).to.equal(true);
    expect(shown[0]!.text).to.contain('Which report?');
    expect(options(shown[0]!.text)).to.deep.equal([]);
    expect(shown[0]!.kept).to.equal(undefined);
    expect(result).to.equal('shown');
  });

  it('a malformed option does not stop a card of records from being posted', () => {
    const withNull = {
      ...recordCard,
      questions: [
        {
          ...(recordCard.questions as any[])[0],
          options: [null, ...(recordCard.questions as any[])[0].options],
        },
      ],
    };
    const { shown, result } = turn([cardFrame(withNull)]);
    expect(result).to.equal('shown');
    expect(options(shown[0]!.text)).to.deep.equal(['1) Option 1', '2) Option 2']);
    expect(
      shown[0]!.kept!.questions[0]!.options.filter(Boolean).map((o) => o.id),
    ).to.deep.equal(['o1', 'o2']);
  });
});
