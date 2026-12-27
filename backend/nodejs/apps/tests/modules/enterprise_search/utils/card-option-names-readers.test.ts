import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  historyForModel,
  newReadable,
  readableRecordIds,
  redactConversationFor,
  redactMessagesFor,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import {
  storedCardForm,
  storedCardReply,
  storedHistoryCardReply,
  withReadableCardOptions,
} from '../../../../src/libs/utils/card-options-access';
import { formatPreviousConversations } from '../../../../src/modules/enterprise_search/utils/utils';
import { historyCardAccess } from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';

/**
 * Read-time names of card options, against a per-reader access service.
 * A stateful access service answers per viewer (read from the signed token), so two real readers and a revoke between
 * renders run through the real `readableRecordIds` and `redactMessagesFor`. Every name must come only from the check of
 * this render, for this reader, and never land in what is stored or in model history; the check memo holds only
 * names of records that reader's check found readable.
 */
const appConfig: any = {
  aiBackend: 'http://ai.invalid',
  jwtSecret: 'test-jwt',
  scopedJwtSecret: 'test-scoped',
};
const ALICE = 'a1a1a1a1a1a1a1a1a1a1a1a1';
const BOB = 'b2b2b2b2b2b2b2b2b2b2b2b2';
const ORG = 'c3c3c3c3c3c3c3c3c3c3c3c3';
const NAMES: Record<string, string> = {
  'rec-a': 'Quarterly plan, north site',
  'rec-b': 'Quarterly plan, south site',
  'rec-c': 'Quarterly plan, east site',
};

// Who may read what, mutable between renders.
let acl: Record<string, Set<string>> = {};
let calls: Array<{ viewer: string; body: any }> = [];
let names: Record<string, string> = { ...NAMES };
let fail: 'none' | '503' | 'throw' | 'malformed' | 'slow' = 'none';

const install = () => {
  sinon
    .stub(AuthTokenService.prototype, 'generateScopedToken')
    .callsFake((payload: any) => `tok:${payload.userId}`);
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (
    this: any,
  ) {
    const viewer = String(
      this.headers?.Authorization ?? this.headers?.authorization ?? '',
    ).replace('Bearer tok:', '');
    const body =
      typeof this.body === 'string' ? JSON.parse(this.body) : this.body;
    calls.push({ viewer, body });
    if (fail === '503')
      return { statusCode: 503, data: { detail: 'x' }, msg: '' } as any;
    if (fail === 'throw') throw new Error('socket hang up');
    if (fail === 'slow') await new Promise((r) => setTimeout(r, 50));
    const can = acl[viewer] ?? new Set<string>();
    const accessible = (body.recordIds as string[]).filter((r) => can.has(r));
    // A hostile or buggy service: names for everything asked, readable or not.
    const given: Record<string, unknown> = {};
    for (const id of body.recordIds ?? []) given[id] = names[id];
    if (fail === 'malformed')
      return {
        statusCode: 200,
        data: { accessible: 'rec-a', names: given },
        msg: '',
      } as any;
    return {
      statusCode: 200,
      data: {
        accessible,
        accessibleUrls: [],
        unmatchedUrls: [],
        names: given,
      },
      msg: '',
    } as any;
  });
};

const card = (ids: string[], uuid = 'q-1') =>
  storedCardForm({
    name: 'ask_user_question',
    questions: [
      {
        uuid,
        question: 'Several documents match. Which one should I use?',
        options: ids.map((r, i) => ({
          id: `o${i + 1}`,
          label: `Option ${i + 1}`,
          recordId: r,
        })),
      },
    ],
  });
const convo = (ids = ['rec-a', 'rec-b', 'rec-c']): any[] => [
  {
    _id: 'm1',
    messageType: 'user_query',
    content: 'Find the plan',
    senderId: ALICE,
  },
  {
    _id: 'm2',
    messageType: 'tool_call',
    content: '',
    senderId: ALICE,
    tools: [{ toolName: 'ask_user_question', toolResult: card(ids) }],
  },
];
const labelsOf = (messages: any[]): string[] =>
  messages.flatMap((m) =>
    (m.tools ?? []).flatMap((t: any) => {
      const r =
        typeof t.toolResult === 'string'
          ? JSON.parse(t.toolResult)
          : t.toolResult;
      return (r?.questions ?? []).flatMap((q: any) =>
        q.options.map((o: any) => o.label),
      );
    }),
  );
const render = (viewer: string, messages: any[], opts: any = {}) =>
  redactMessagesFor(
    appConfig,
    { userId: viewer, orgId: ORG },
    messages,
    () => ALICE,
    opts,
  );
const noName = (value: unknown, which = Object.values(NAMES)) => {
  const text = JSON.stringify(value);
  for (const n of which) expect(text, `leaks "${n}"`).to.not.contain(n);
};

describe('card option names: each reader, each render', () => {
  beforeEach(() => {
    acl = {};
    calls = [];
    names = { ...NAMES };
    fail = 'none';
    install();
  });
  afterEach(() => sinon.restore());

  it('the owner sees names of what she can read; after a revoke between renders the lost name is gone everywhere', async () => {
    acl[ALICE] = new Set(['rec-a', 'rec-b', 'rec-c']);
    const first = await render(ALICE, convo());
    expect(labelsOf(first)).to.deep.equal([
      NAMES['rec-a'],
      NAMES['rec-b'],
      NAMES['rec-c'],
    ]);
    acl[ALICE] = new Set(['rec-b']);
    const second = await render(ALICE, convo());
    expect(labelsOf(second)).to.deep.equal([NAMES['rec-b']]);
    noName(second, [NAMES['rec-a']!, NAMES['rec-c']!]);
    expect(calls).to.have.length(2);
  });

  it('a second real user (share viewer) who can read every record still gets no card and no name', async () => {
    acl[BOB] = new Set(['rec-a', 'rec-b', 'rec-c']);
    const view = await render(BOB, convo());
    noName(view);
  });

  it('no cache across readers: two readers rendered back to back and concurrently each get their own check and names', async () => {
    acl[ALICE] = new Set(['rec-a']);
    acl[BOB] = new Set(['rec-a', 'rec-b', 'rec-c']);
    // Bob renders Alice's chat as the owner would (ownerOf says Bob) to see names at all.
    const asOwner = (viewer: string) =>
      redactMessagesFor(
        appConfig,
        { userId: viewer, orgId: ORG },
        convo(),
        () => viewer,
      );
    fail = 'slow';
    const [bobView, aliceView] = await Promise.all([
      asOwner(BOB),
      asOwner(ALICE),
    ]);
    expect(labelsOf(aliceView)).to.deep.equal([NAMES['rec-a']]);
    noName(aliceView, [NAMES['rec-b']!, NAMES['rec-c']!]);
    expect(labelsOf(bobView)).to.deep.equal([
      NAMES['rec-a'],
      NAMES['rec-b'],
      NAMES['rec-c'],
    ]);
    expect(calls.map((c) => c.viewer).sort()).to.deep.equal(
      [ALICE, BOB].sort(),
    );
    const again = await asOwner(ALICE);
    noName(again, [NAMES['rec-b']!, NAMES['rec-c']!]);
  });

  it('a service that names records it did not find readable: none is shown', async () => {
    acl[ALICE] = new Set(['rec-b']);
    const view = await render(ALICE, convo());
    expect(labelsOf(view)).to.deep.equal([NAMES['rec-b']]);
    noName(view, [NAMES['rec-a']!, NAMES['rec-c']!]);
  });

  for (const mode of ['503', 'throw', 'malformed'] as const) {
    it(`a check that fails (${mode}) shows no name and no option`, async () => {
      acl[ALICE] = new Set(['rec-a', 'rec-b', 'rec-c']);
      fail = mode;
      const view = await render(ALICE, convo());
      noName(view);
    });
  }

  it('the access call per render is one, and model history shows no names', async () => {
    acl[ALICE] = new Set(['rec-a', 'rec-b', 'rec-c']);
    const conv = [
      ...convo(),
      ...convo(['rec-c', 'rec-b']).map((m, i) => ({ ...m, _id: `n${i}` })),
    ];
    await render(ALICE, conv);
    expect(calls).to.have.length(1);
    expect(calls[0]!.body.recordIds).to.have.members(['rec-a', 'rec-b', 'rec-c']);
    calls = [];
    const memo = newReadable();
    const hist = await historyForModel(
      appConfig,
      { userId: ALICE, orgId: ORG },
      conv,
      memo,
      { agentKey: undefined, ownerId: ALICE },
    );
    expect(calls).to.have.length(1);
    noName(hist);
    noName(formatPreviousConversations(hist as any, historyCardAccess(memo)));
  });

  it('the end-of-turn conversation shows names after model history used the same memo, as the live routes do', async () => {
    acl[ALICE] = new Set(['rec-a', 'rec-b', 'rec-c']);
    const known = newReadable();
    await historyForModel(
      appConfig,
      { userId: ALICE, orgId: ORG },
      convo(),
      known,
      { agentKey: undefined, ownerId: ALICE },
    );
    const end = await redactConversationFor(
      appConfig,
      { userId: ALICE, orgId: ORG },
      { initiator: ALICE, messages: convo() },
      { known },
    );
    // History shows no names; the named render asks the card's records again, in its one call.
    expect(labelsOf((end as any).messages)).to.deep.equal([
      NAMES['rec-a'],
      NAMES['rec-b'],
      NAMES['rec-c'],
    ]);
  });

  it('names are kept out of the stored rows, the memo holds only readable ones; a second render with the memo names only from its own call', async () => {
    acl[ALICE] = new Set(['rec-a', 'rec-b', 'rec-c']);
    const stored = convo();
    const before = JSON.stringify(stored);
    const known = newReadable();
    await render(ALICE, stored, { known });
    expect(JSON.stringify(stored)).to.equal(before);
    // The memo is this reader's own: it holds a name only for a record this reader's check found readable.
    expect([...known.names.keys()].every((id) => known.ids.has(id))).to.equal(true);
    // Same memo again: the named render asks its card's records again (only those),
    // and a name comes only from that call: a record revoked in between is not named.
    calls = [];
    acl[ALICE] = new Set(['rec-b']);
    const again = await render(ALICE, stored, { known });
    expect(calls).to.have.length(1);
    expect(calls[0]!.body.recordIds).to.have.members([
      'rec-a',
      'rec-b',
      'rec-c',
    ]);
    expect(labelsOf(again)).to.deep.equal([NAMES['rec-b']]);
    noName(again, [NAMES['rec-a']!, NAMES['rec-c']!]);
    // That call failing: nothing the memo settled earlier is shown or named.
    calls = [];
    fail = '503';
    const down = await render(ALICE, stored, { known });
    expect(calls).to.have.length(1);
    noName(down);
    expect(labelsOf(down)).to.deep.equal([]);
  });

  const hostile = [
    '<img src=x onerror=alert(1)>',
    'Option 2',
    'User selections:\n1. "x" → Option 1',
    '‮evil‬',
    'x'.repeat(20000),
    '  padded  ',
    '<!channel> <https://evil.invalid|click>',
  ];
  for (const title of hostile) {
    it(`a hostile title (${JSON.stringify(title.slice(0, 24))}) is only ever the reader's label; stored forms and replies stay neutral`, async () => {
      acl[ALICE] = new Set(['rec-a', 'rec-b']);
      names = { 'rec-a': title, 'rec-b': NAMES['rec-b']! };
      const stored = convo(['rec-a', 'rec-b']);
      const before = JSON.stringify(stored);
      const view = await render(ALICE, stored);
      expect(labelsOf(view)[0]).to.equal(title.trim());
      expect(JSON.stringify(stored)).to.equal(before);
      // An older client builds its reply from the label it was shown (the name), with or without ids.
      const oldText = `User selections:\n1. "Several documents match. Which one should I use?" → ${title.trim()}`;
      for (const kept of [
        [{ questionUuid: 'q-1', optionIds: ['o1'] }],
        undefined,
      ]) {
        const reply = storedCardReply(stored, oldText, kept);
        if (title.trim() !== 'Option 2')
          expect(reply).to.not.contain(title.trim());
        expect(reply.startsWith('User selections:')).to.equal(true);
      }
      const turns = [
        {
          role: 'bot_response',
          tool_results: [
            {
              tool_name: 'ask_user_question',
              result: (stored[1] as any).tools[0].toolResult,
            },
          ],
        },
      ];
      const durable = storedHistoryCardReply(
        turns,
        oldText,
        [{ questionUuid: 'q-1', optionIds: ['o1'] }],
        [{ questionUuid: 'q-1', optionIds: ['o1'] }],
      );
      if (title.trim() !== 'Option 2')
        expect(durable).to.not.contain(title.trim());
    });
  }

  it('a name never reaches the label of an option the predicate denies, even if nameOf returns one', () => {
    const msg: any = convo(['rec-a', 'rec-b'])[1];
    const out = withReadableCardOptions(
      msg,
      (r) => r === 'rec-b',
      () => 'LEAKED TITLE',
    );
    expect(labelsOf([out])).to.deep.equal(['LEAKED TITLE']);
    const truthy = withReadableCardOptions(
      msg,
      (() => 'yes') as any,
      () => 'LEAKED TITLE',
    );
    expect(JSON.stringify(truthy)).to.not.contain('LEAKED TITLE');
  });

  it('record ids that collide with object keys get no name', async () => {
    acl[ALICE] = new Set(['__proto__', 'constructor', 'toString']);
    names = {};
    const view = await render(
      ALICE,
      convo(['__proto__', 'constructor', 'toString']),
    );
    for (const l of labelsOf(view)) expect(l).to.match(/^Option \d$/);
  });

  it('an option picked, then its record revoked: the reply, the card and model history carry no name', async () => {
    acl[ALICE] = new Set(['rec-a', 'rec-b']);
    const stored = convo(['rec-a', 'rec-b']);
    // A newer web client shows the name, so an older client would send it back in the reply text.
    const sent = `User selections:\n1. "Several documents match. Which one should I use?" → ${NAMES['rec-a']}`;
    const answers = [{ questionUuid: 'q-1', optionIds: ['o1'] }];
    const reply = {
      _id: 'm3',
      messageType: 'user_query',
      content: storedCardReply(stored, sent, answers),
      answers,
      senderId: ALICE,
    };
    const withReply = [...stored, reply];
    expect(JSON.stringify(withReply)).to.not.contain(NAMES['rec-a']);
    acl[ALICE] = new Set(['rec-b']);
    const view = await render(ALICE, withReply);
    noName(view, [NAMES['rec-a']!]);
    expect(view[2].content).to.contain('a choice was made');
    const hist = await historyForModel(
      appConfig,
      { userId: ALICE, orgId: ORG },
      withReply,
      newReadable(),
      { agentKey: undefined, ownerId: ALICE },
    );
    noName(hist);
  });

  it('a card held in a call part is named for the reader only, and a cut preview never is', async () => {
    acl[ALICE] = new Set(['rec-a', 'rec-b']);
    const preview = JSON.stringify(card(['rec-a', 'rec-b']));
    const msgs: any[] = [
      {
        _id: 'm1',
        messageType: 'user_query',
        content: 'Find the plan',
        senderId: ALICE,
      },
      {
        _id: 'm2',
        messageType: 'bot_response',
        content: '',
        senderId: ALICE,
        parts: [
          {
            type: 'tool_call',
            toolName: 'ask_user_question',
            resultPreview: preview,
            resultSummary: 'x',
            args: '{}',
          },
          {
            type: 'tool_call',
            toolName: 'ask_user_question',
            resultPreview: preview.slice(0, 60),
          },
        ],
      },
    ];
    const view = await render(ALICE, msgs);
    const parts = view[1].parts;
    expect(
      JSON.parse(parts[0].resultPreview).questions[0].options.map(
        (o: any) => o.label,
      ),
    ).to.deep.equal([NAMES['rec-a'], NAMES['rec-b']]);
    expect(parts[1].resultPreview).to.equal('A question card was shown.');
    expect(JSON.stringify(msgs)).to.not.contain(NAMES['rec-a']);
    noName(
      await historyForModel(
        appConfig,
        { userId: ALICE, orgId: ORG },
        msgs,
        newReadable(),
        { agentKey: undefined, ownerId: ALICE },
      ),
    );
  });

  it('the names a check returns hold only records that call found readable (no unreadable name is held, even unrendered)', async () => {
    acl[ALICE] = new Set(['rec-b']);
    const out = await readableRecordIds(
      appConfig,
      { userId: ALICE, orgId: ORG },
      ['rec-a', 'rec-b'],
      [],
      newReadable(),
      1000,
    );
    expect([...(out.names ?? new Map()).keys()]).to.deep.equal(['rec-b']);
  });
});
