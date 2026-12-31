import 'reflect-metadata';
import { expect } from 'chai';
import {
  coerceAskUserQuestionEvent,
  formatAskUserQuestionMrkdwn,
  isDirectMessageChannel,
  type AskUserQuestionPayload,
} from '../../../src/integrations/slack-bot/src/utils/ask-user-format';
import {
  cardReplyRequestFields,
  clearOpenCardsForTest,
  closeOpenCard,
  openCardKey,
  readOpenCard,
  reopenCardAfterFailedReply,
  resolveCardReply,
  saveOpenCard,
  showThenSaveCard,
} from '../../../src/integrations/slack-bot/src/utils/ask-user-reply';
import { AxiosError } from 'axios';

const DM = { options: true };

const single = (
  options: Array<{ id: string; label: string; isUserInput?: boolean }>,
  multiSelect = false,
): AskUserQuestionPayload => ({
  questions: [{ uuid: 'q-region', question: 'Which region?', options, multiSelect }],
});

const REGIONS = [
  { id: 'opt-eu', label: 'Europe' },
  { id: 'opt-us', label: 'United States' },
  { id: 'opt-ap', label: 'Asia Pacific' },
];

describe('Slack question cards: options shown as a numbered list', () => {
  it('lists each option under its question by number', () => {
    const out = formatAskUserQuestionMrkdwn({ toolData: single(REGIONS) }, DM) ?? '';
    expect(out).to.contain('1. Which region?');
    expect(out).to.match(/\n\s+1\) Europe\n\s+2\) United States\n\s+3\) Asia Pacific/);
  });

  it('posts only the questions outside a direct message: the numbered options never reach a channel thread', () => {
    const out = formatAskUserQuestionMrkdwn({ toolData: single(REGIONS, true) }) ?? '';
    expect(out).to.contain('1. Which region?');
    for (const label of ['Europe', 'United States', 'Asia Pacific', 'Choose one or more', 'number of your choice']) {
      expect(out).not.to.contain(label);
    }
    expect(out).to.contain('Reply in this thread with your answers.');
    expect(formatAskUserQuestionMrkdwn({ toolData: single(REGIONS) }, { options: false })).to.equal(out);
  });

  it('knows a direct message by its channel id', () => {
    expect(isDirectMessageChannel('D0123')).to.equal(true);
    for (const channel of ['C0123', 'G0123', '', undefined]) expect(isDirectMessageChannel(channel)).to.equal(false);
  });

  it('numbers options per question, starting again at 1', () => {
    const out =
      formatAskUserQuestionMrkdwn({
        toolData: {
          questions: [
            { uuid: 'a', question: 'First?', options: [{ id: 'x', label: 'Ex' }] },
            { uuid: 'b', question: 'Second?', options: [{ id: 'y', label: 'Why' }, { id: 'z', label: 'Zed' }] },
          ],
        },
      }, DM) ?? '';
    expect(out).to.match(/First\?\n\s+1\) Ex\n\n2\. Second\?\n\s+1\) Why\n\s+2\) Zed/);
  });

  it('tells a multi-select question that several numbers are allowed', () => {
    const out = formatAskUserQuestionMrkdwn({ toolData: single(REGIONS, true) }, DM) ?? '';
    expect(out).to.contain('Choose one or more');
    const one = formatAskUserQuestionMrkdwn({ toolData: single(REGIONS) }, DM) ?? '';
    expect(one).not.to.contain('Choose one or more');
  });

  it('escapes option labels like the question text', () => {
    const out =
      formatAskUserQuestionMrkdwn({
        toolData: single([{ id: 'a', label: '<!channel> now' }]),
      }, DM) ?? '';
    expect(out).to.contain('&lt;!channel&gt; now');
    expect(out).not.to.contain('<!channel>');
  });

  it('leaves out an option without an id or a label, so a number always names an id', () => {
    const out =
      formatAskUserQuestionMrkdwn({
        toolData: single([
          { id: '', label: 'No id' },
          { id: 'b', label: '  ' },
          { id: 'c', label: 'Kept' },
        ]),
      }, DM) ?? '';
    expect(out).not.to.contain('No id');
    expect(out).to.contain('1) Kept');
  });

  it('shows a card without options exactly as before', () => {
    const out = formatAskUserQuestionMrkdwn({
      toolData: {
        userIntent: 'Booking',
        questions: [
          { uuid: 'a', question: 'Which day?', options: [] },
          { uuid: 'b', question: 'How many?', options: [] },
        ],
      },
    });
    expect(out).to.equal(
      [
        '*I need a bit more information:*',
        '_Booking_',
        '',
        '1. Which day?',
        '',
        '2. How many?',
        '',
        '_Reply in this thread with your answers._',
      ].join('\n'),
    );
  });
});

describe('Slack question cards: a reply is read against the saved card', () => {
  it('a number picks that option\'s id', () => {
    const reply = resolveCardReply(single(REGIONS), '2');
    expect(reply?.answers).to.deep.equal([{ questionUuid: 'q-region', optionIds: ['opt-us'] }]);
    expect(reply?.text).to.equal('User selections:\n1. "Which region?" → United States');
  });

  it('a label picks that option\'s id, ignoring case and spacing', () => {
    const reply = resolveCardReply(single(REGIONS), '  asia   PACIFIC ');
    expect(reply?.answers).to.deep.equal([{ questionUuid: 'q-region', optionIds: ['opt-ap'] }]);
    expect(reply?.text).to.equal('User selections:\n1. "Which region?" → Asia Pacific');
  });

  it('several numbers pick several options on a multi-select question', () => {
    const reply = resolveCardReply(single(REGIONS, true), '1, 3');
    expect(reply?.answers).to.deep.equal([{ questionUuid: 'q-region', optionIds: ['opt-eu', 'opt-ap'] }]);
    expect(reply?.text).to.equal('User selections:\n1. "Which region?" → Europe, Asia Pacific');
  });

  it('several labels pick several options on a multi-select question', () => {
    const reply = resolveCardReply(single(REGIONS, true), 'europe; asia pacific');
    expect(reply?.answers[0]?.optionIds).to.deep.equal(['opt-eu', 'opt-ap']);
  });

  it('a repeated number picks the option once', () => {
    const reply = resolveCardReply(single(REGIONS, true), '2 2');
    expect(reply?.answers[0]?.optionIds).to.deep.equal(['opt-us']);
  });

  it('several numbers on a single-choice question are the person\'s words, not a pick', () => {
    expect(resolveCardReply(single(REGIONS), '1, 3')).to.equal(null);
  });

  it('a number outside the list is the person\'s words, never an id', () => {
    expect(resolveCardReply(single(REGIONS), '4')).to.equal(null);
    expect(resolveCardReply(single(REGIONS), '0')).to.equal(null);
    expect(resolveCardReply(single(REGIONS, true), '1, 9')).to.equal(null);
  });

  it('an id typed in the reply is never read as an id', () => {
    expect(resolveCardReply(single(REGIONS), 'opt-us')).to.equal(null);
  });

  it('options that share a label never collide: a number is exact, the label is ambiguous', () => {
    const twins = single([
      { id: 'twin-a', label: 'Same' },
      { id: 'twin-b', label: 'Same' },
      { id: 'other', label: 'Other' },
    ]);
    expect(resolveCardReply(twins, '1')?.answers[0]?.optionIds).to.deep.equal(['twin-a']);
    expect(resolveCardReply(twins, '2')?.answers[0]?.optionIds).to.deep.equal(['twin-b']);
    // Ambiguous label, and the card offers no "something else": nothing is sent by id.
    expect(resolveCardReply(twins, 'same')).to.equal(null);
    expect(resolveCardReply(twins, 'other')?.answers[0]?.optionIds).to.deep.equal(['other']);
  });

  it('an ambiguous label is typed text with the card\'s something-else id when the card offers one', () => {
    const twins = single([
      { id: 'twin-a', label: 'Same' },
      { id: 'twin-b', label: 'Same' },
      { id: '__something_else__', label: 'Something else', isUserInput: true },
    ]);
    const reply = resolveCardReply(twins, 'Same');
    expect(reply?.answers).to.deep.equal([
      { questionUuid: 'q-region', optionIds: ['__something_else__'], text: 'Same' },
    ]);
  });

  it('own words go as the something-else id with the text when the card offers it', () => {
    const card = single([...REGIONS, { id: '__something_else__', label: 'Something else', isUserInput: true }]);
    const reply = resolveCardReply(card, 'Somewhere warm');
    expect(reply?.answers).to.deep.equal([
      { questionUuid: 'q-region', optionIds: ['__something_else__'], text: 'Somewhere warm' },
    ]);
    expect(reply?.text).to.equal('User selections:\n1. "Which region?" → Somewhere warm');
  });

  it('the something-else option is not numbered, so a number never lands on it', () => {
    const card = single([...REGIONS, { id: '__something_else__', label: 'Something else', isUserInput: true }]);
    const out = formatAskUserQuestionMrkdwn({ toolData: card }, DM) ?? '';
    expect(out).not.to.contain('Something else');
    expect(resolveCardReply(card, '4')?.answers[0]?.optionIds).to.deep.equal(['__something_else__']);
  });

  it('own words with no something-else on the card send nothing by id', () => {
    expect(resolveCardReply(single(REGIONS), 'Somewhere warm')).to.equal(null);
  });

  it('answers a card of several questions one line per question, in order', () => {
    const card: AskUserQuestionPayload = {
      questions: [
        { uuid: 'q1', question: 'Which region?', options: REGIONS },
        {
          uuid: 'q2',
          question: 'Which plan?',
          options: [{ id: 'p1', label: 'Basic' }, { id: 'p2', label: 'Pro' }],
        },
      ],
    };
    const reply = resolveCardReply(card, '3\npro');
    expect(reply?.answers).to.deep.equal([
      { questionUuid: 'q1', optionIds: ['opt-ap'] },
      { questionUuid: 'q2', optionIds: ['p2'] },
    ]);
    expect(reply?.text).to.equal(
      'User selections:\n1. "Which region?" → Asia Pacific\n2. "Which plan?" → Pro',
    );
    // Each line may start with its own number.
    expect(resolveCardReply(card, '1. 1\n2. 2')?.answers.map((a) => a.optionIds)).to.deep.equal([
      ['opt-eu'],
      ['p2'],
    ]);
  });

  it('a typed answer beside a picked one goes with the ids, so the run reads both', () => {
    const card: AskUserQuestionPayload = {
      questions: [
        { uuid: 'q1', question: 'Which region?', options: REGIONS },
        { uuid: 'q2', question: 'Which ticket?', options: [] },
      ],
    };
    const reply = resolveCardReply(card, '1\nABC-123');
    expect(reply?.answers).to.deep.equal([
      { questionUuid: 'q1', optionIds: ['opt-eu'] },
      { questionUuid: 'q2', optionIds: [], text: 'ABC-123' },
    ]);
    expect(reply?.text).to.equal('User selections:\n1. "Which region?" → Europe\n2. "Which ticket?" → ABC-123');
  });

  it('a reply with another number of lines than questions fits no question, so it is sent as it came', () => {
    const card: AskUserQuestionPayload = {
      questions: [
        { uuid: 'q1', question: 'A?', options: REGIONS },
        { uuid: 'q2', question: 'B?', options: REGIONS },
      ],
    };
    expect(resolveCardReply(card, '1')).to.equal(null);
    expect(resolveCardReply(card, '1\n2\n3')).to.equal(null);
  });

  it('never sends a value past a limit of the request', () => {
    const card = single([...REGIONS, { id: '__something_else__', label: 'x', isUserInput: true }]);
    expect(resolveCardReply(card, 'w'.repeat(2001))).to.equal(null);
    const longUuid: AskUserQuestionPayload = {
      questions: [{ uuid: 'u'.repeat(65), question: 'Q?', options: REGIONS }],
    };
    expect(resolveCardReply(longUuid, '1')).to.equal(null);
    const tooMany = single(
      Array.from({ length: 9 }, (_, i) => ({ id: `o${i}`, label: `L${i}` })),
      true,
    );
    expect(resolveCardReply(tooMany, '1 2 3 4 5 6 7 8 9')).to.equal(null);
    expect(resolveCardReply(tooMany, '1 2 3 4 5 6 7 8')?.answers[0]?.optionIds).to.have.length(8);
  });

  it('a card without options sends nothing by id', () => {
    expect(resolveCardReply(single([]), 'Tuesday')).to.equal(null);
  });

  it('keeps the person\'s newline out of the User selections line but not out of the text', () => {
    const card = single([{ id: '__something_else__', label: 'x', isUserInput: true }]);
    const reply = resolveCardReply(card, 'line one\nline two');
    expect(reply?.text).to.equal('User selections:\n1. "Which region?" → line one line two');
    expect(reply?.answers[0]?.text).to.equal('line one\nline two');
  });
});

describe('Slack question cards: the saved card', () => {
  beforeEach(() => clearOpenCardsForTest());
  const key = openCardKey({ orgId: 'o', botId: 'b', threadId: 't', slackUserId: 'U1' });

  it('is read back for the same person in the same thread, and closed after', () => {
    saveOpenCard(key, single(REGIONS));
    expect(readOpenCard(key)?.questions[0]?.uuid).to.equal('q-region');
    closeOpenCard(key);
    expect(readOpenCard(key)).to.equal(null);
  });

  it('is not read for another person, thread, bot or organisation', () => {
    saveOpenCard(key, single(REGIONS));
    for (const other of [
      { orgId: 'o2', botId: 'b', threadId: 't', slackUserId: 'U1' },
      { orgId: 'o', botId: 'b2', threadId: 't', slackUserId: 'U1' },
      { orgId: 'o', botId: 'b', threadId: 't2', slackUserId: 'U1' },
      { orgId: 'o', botId: 'b', threadId: 't', slackUserId: 'U2' },
    ]) {
      expect(readOpenCard(openCardKey(other))).to.equal(null);
    }
  });

  it('expires a card nobody answered', () => {
    saveOpenCard(key, single(REGIONS), 1_000);
    expect(readOpenCard(key, 1_000 + 60 * 60 * 1000)).not.to.equal(null);
    expect(readOpenCard(key, 1_000 + 7 * 60 * 60 * 1000)).to.equal(null);
  });

  it('stops reading a card at the time the server said it is answerable until', () => {
    const until = Date.parse('2026-01-01T12:00:00Z');
    saveOpenCard(key, { ...single(REGIONS), expiresAt: '2026-01-01T12:00:00Z' }, until - 3_600_000);
    expect(readOpenCard(key, until - 1)).not.to.equal(null);
    expect(readOpenCard(key, until)).to.equal(null);
    expect(readOpenCard(key, until - 1)).to.equal(null);
  });

  it('reads a card that has no expiry as before, and treats an unreadable expiry as expired', () => {
    saveOpenCard(key, single(REGIONS), 1_000);
    expect(readOpenCard(key, 2_000)).not.to.equal(null);
    saveOpenCard(key, { ...single(REGIONS), expiresAt: 'tomorrow-ish' }, 1_000);
    expect(readOpenCard(key, 2_000)).to.equal(null);
  });

  it('keeps the expiry of a card as the server sent it', () => {
    const event = coerceAskUserQuestionEvent({ status: 'success', toolData: { ...single(REGIONS), expiresAt: '2026-01-01T12:00:00Z' } });
    expect(event?.toolData?.expiresAt).to.equal('2026-01-01T12:00:00Z');
    expect(coerceAskUserQuestionEvent({ toolData: single(REGIONS) })?.toolData).not.to.have.property('expiresAt');
  });

  // The bot closes the card when it reads the reply, before the chat request is sent.
  const failedReply = (error: unknown) => {
    saveOpenCard(key, single(REGIONS));
    const card = readOpenCard(key)!;
    closeOpenCard(key);
    reopenCardAfterFailedReply(key, card, error);
    return readOpenCard(key);
  };
  const answered = (status: number) =>
    new AxiosError('failed', status >= 500 ? 'ERR_BAD_RESPONSE' : 'ERR_BAD_REQUEST', undefined, undefined, {
      status,
    } as any);

  it('is open again when the server did not take the reply, so a retry is read against it', () => {
    for (const error of [
      new AxiosError('connect ECONNREFUSED', 'ECONNREFUSED'),
      new AxiosError('getaddrinfo ENOTFOUND', 'ENOTFOUND'),
      new AxiosError('getaddrinfo EAI_AGAIN', 'EAI_AGAIN'),
      answered(400),
      answered(409),
      answered(429),
    ]) {
      expect(failedReply(error)?.questions[0]?.uuid, String(error.code ?? error.response?.status)).to.equal('q-region');
    }
  });

  it('stays closed when the server may have taken the reply, so nothing is sent against it again', () => {
    for (const error of [
      new AxiosError('socket hang up', 'ECONNRESET'),
      new AxiosError('timeout of 1ms exceeded', 'ECONNABORTED'),
      new AxiosError('connect ETIMEDOUT', 'ETIMEDOUT'),
      answered(500),
      answered(502),
      new Error('stream failed'),
      null,
      undefined,
    ]) {
      expect(failedReply(error), String(error)).to.equal(null);
    }
  });

  it('does not replace a card saved since the reply was read', () => {
    saveOpenCard(key, { questions: [{ uuid: 'q-new', question: 'New?', options: [] }] });
    reopenCardAfterFailedReply(key, single(REGIONS), new AxiosError('refused', 'ECONNREFUSED'));
    expect(readOpenCard(key)?.questions[0]?.uuid).to.equal('q-new');
  });

  it('a newer card in the thread replaces the older one', () => {
    saveOpenCard(key, single(REGIONS));
    saveOpenCard(key, { questions: [{ uuid: 'q-new', question: 'New?', options: [] }] });
    expect(readOpenCard(key)?.questions[0]?.uuid).to.equal('q-new');
  });
});

describe('Slack question cards: the chat request fields for a reply', () => {
  it('carry the chosen ids and the User selections text when the reply picks from the open card', () => {
    const fields = cardReplyRequestFields(single(REGIONS), '2', 'United States');
    expect(fields).to.deep.equal({
      query: 'User selections:\n1. "Which region?" → United States',
      answers: [{ questionUuid: 'q-region', optionIds: ['opt-us'] }],
    });
  });

  it('are the reply as it came, with no answers key, when no card is open', () => {
    const fields = cardReplyRequestFields(null, '2', '2');
    expect(fields).to.deep.equal({ query: '2' });
    expect(fields).not.to.have.property('answers');
  });

  it('are the reply as it came when the reply fits nothing on the card', () => {
    const fields = cardReplyRequestFields(single(REGIONS), 'Somewhere warm', 'Somewhere warm');
    expect(fields).to.deep.equal({ query: 'Somewhere warm' });
  });
});

describe('a card is saved for a numbered reply only once Slack showed it', () => {
  const run = async (update: (() => Promise<boolean>) | undefined, post: () => Promise<void>) => {
    const calls: string[] = [];
    let saved = false;
    const outcome = await showThenSaveCard(
      'card text',
      update && (async () => { calls.push('update'); return update(); }),
      async () => { calls.push('post'); await post(); },
      () => { saved = true; },
    ).then(() => 'shown', () => 'refused');
    return { calls, saved, outcome };
  };
  const ok = async (): Promise<void> => undefined;
  const refused = async (): Promise<void> => { throw new Error('channel_not_found'); };

  it('replaces the activity message, and saves the card', async () => {
    expect(await run(async () => true, ok)).to.deep.equal({ calls: ['update'], saved: true, outcome: 'shown' });
  });

  it('posts the card when the update did not land, and saves it once posted', async () => {
    expect(await run(async () => false, ok)).to.deep.equal({ calls: ['update', 'post'], saved: true, outcome: 'shown' });
    expect(await run(undefined, ok)).to.deep.equal({ calls: ['post'], saved: true, outcome: 'shown' });
  });

  it('saves nothing when Slack showed the card nowhere', async () => {
    expect(await run(async () => false, refused)).to.deep.equal({ calls: ['update', 'post'], saved: false, outcome: 'refused' });
    expect(await run(undefined, refused)).to.deep.equal({ calls: ['post'], saved: false, outcome: 'refused' });
  });
});
