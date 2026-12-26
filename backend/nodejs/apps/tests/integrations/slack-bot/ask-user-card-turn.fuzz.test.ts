import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { createCardTurn } from '../../../src/integrations/slack-bot/src/utils/ask-user-card-source';
import { createSlackAGUIEventHandler } from '../../../src/integrations/slack-bot/src/utils/agui-stream';
import type { AskUserQuestionPayload } from '../../../src/integrations/slack-bot/src/utils/ask-user-format';
import { storedCardForm } from '../../../src/libs/utils/card-options-access';
import { redactConversationFor } from '../../../src/modules/enterprise_search/utils/viewer-redaction';
import { AIServiceCommand } from '../../../src/libs/commands/ai_service/ai.service.command';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';

/**
 * A whole Slack bot card turn (the real AG-UI handler and `createCardTurn`), over seeded random turns and every way a
 * turn can end. The end-of-turn conversation is the real `redactConversationFor` against a stateful access stub.
 * Seeded: FUZZ_SEED, FUZZ_N.
 */
const appConfig: any = {
  aiBackend: 'http://ai.invalid',
  jwtSecret: 'test-jwt',
  scopedJwtSecret: 'test-scoped',
};
const USER = 'a1a1a1a1a1a1a1a1a1a1a1a1';
const ORG = 'c3c3c3c3c3c3c3c3c3c3c3c3';
const POOL = ['rec-0', 'rec-1', 'rec-2', 'rec-3', 'rec-4', 'rec-5'];
const NAME = (r: string) => `Zq title ${r} final`;
const SEED = Number(process.env.FUZZ_SEED ?? 2542719074);
const N = Number(process.env.FUZZ_N ?? 200);
const rng = (() => {
  let s = SEED >>> 0 || 1;
  return () => {
    s ^= s << 13;
    s >>>= 0;
    s ^= s >> 17;
    s ^= s << 5;
    s >>>= 0;
    return s / 2 ** 32;
  };
})();
const pick = <T>(xs: T[]): T => xs[Math.floor(rng() * xs.length)]!;
const subset = (xs: string[]) => xs.filter(() => rng() < 0.5);

type End =
  | 'conv'
  | 'conv503'
  | 'none'
  | 'noid'
  | 'notArray'
  | 'otherCard'
  | 'empty'
  | 'nonObject';
const ENDS: End[] = [
  'conv',
  'conv',
  'conv',
  'conv503',
  'none',
  'noid',
  'notArray',
  'otherCard',
  'empty',
  'nonObject',
];

const stub = (acl: Set<string>, status: number) => {
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok');
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (
    this: any,
  ) {
    const body =
      typeof this.body === 'string' ? JSON.parse(this.body) : this.body;
    const accessible = (body.recordIds as string[]).filter((r) => acl.has(r));
    // Hostile service: names for every id asked, readable or not.
    const names = Object.fromEntries(
      ((body.recordIds ?? []) as string[]).map((id) => [id, NAME(id)]),
    );
    return {
      statusCode: status,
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
const frame = (toolData: unknown) => ({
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
const stored = (c: Record<string, unknown>) => ({
  _id: 'c1',
  initiator: USER,
  status: 'Complete',
  messages: [
    {
      _id: 'm1',
      messageType: 'user_query',
      content: 'Find it',
      senderId: USER,
    },
    {
      _id: 'm2',
      messageType: 'tool_call',
      content: '',
      senderId: USER,
      tools: [{ toolName: 'ask_user_question', toolResult: c }],
    },
  ],
});
const lines = (t: string) =>
  t
    .split('\n')
    .filter((l) => /^\s+\d+\) /.test(l))
    .map((l) => l.trim());

describe(`Slack card turn, seeded (seed ${SEED}, ${N} turns)`, () => {
  afterEach(() => sinon.restore());

  it('every turn posts only what this reader may see, and keeps no name', async () => {
    const tally: Record<string, number> = {};
    for (let t = 0; t < N; t++) {
      sinon.restore();
      const ids = [
        ...new Set(
          Array.from({ length: 1 + Math.floor(rng() * 4) }, () => pick(POOL)),
        ),
      ];
      const acl = new Set(subset(POOL));
      const end = pick(ENDS);
      const c = card(`q-${t}`, ids);
      stub(acl, end === 'conv503' ? 503 : 200);
      let conversation: unknown;
      if (end === 'conv' || end === 'conv503')
        conversation = await redactConversationFor(
          appConfig,
          { userId: USER, orgId: ORG },
          stored(c),
        );
      if (end === 'noid')
        conversation = {
          messages: (
            await redactConversationFor(
              appConfig,
              { userId: USER, orgId: ORG },
              stored(c),
            )
          ).messages,
        };
      if (end === 'notArray') conversation = { _id: 'c1', messages: 'x' };
      if (end === 'otherCard')
        conversation = {
          _id: 'c1',
          messages: [stored(card('q-other', ids)).messages[1]],
        };
      if (end === 'empty') conversation = { _id: 'c1', messages: [] };
      if (end === 'nonObject') conversation = 'conversation';
      const shown: Array<{
        text: string;
        kept: AskUserQuestionPayload | undefined;
        atEnd: boolean;
      }> = [];
      let ended = false;
      const completed = sinon.stub();
      const turn = createCardTurn(
        (text, kept) => shown.push({ text, kept, atEnd: ended }),
        true,
      );
      const handle = createSlackAGUIEventHandler(
        turn.wrap({ onAskUserQuestion: turn.frame, onComplete: completed }),
      );
      handle(frame(c) as any);
      if (end !== 'none') handle(finished(conversation) as any);
      ended = true;
      const result = turn.end();
      // A second end (the stream-end path after the failure path) never posts again.
      expect(turn.end()).to.equal('none');
      const ctx = `seed ${SEED} turn ${t} end=${end} ids=${ids} acl=${[...acl]}`;
      tally[end] = (tally[end] ?? 0) + 1;
      // Every card here names records, so it is held: shown at the end, or withheld (the turn then ends with no card).
      expect(result, `${ctx}: end result`).to.equal(
        shown.length === 1 ? 'shown' : 'withheld',
      );
      for (const s of shown) {
        expect(s.atEnd, `${ctx}: posted from the live frame`).to.equal(true);
        expect(
          JSON.stringify(s.kept ?? null),
          `${ctx}: a name kept for the reply`,
        ).to.not.match(/Zq title/);
        for (const r of POOL)
          if (!acl.has(r))
            expect(s.text, `${ctx}: unreadable name shown`).to.not.contain(
              NAME(r),
            );
      }
      expect(shown.length, `${ctx}: posted more than once`).to.be.at.most(1);
      const readable = ids.filter((r) => acl.has(r));
      if (end === 'conv') {
        if (readable.length === 0)
          expect(shown, `${ctx}: picker for a withheld card`).to.deep.equal([]);
        else {
          expect(lines(shown[0]!.text), ctx).to.deep.equal(
            readable.map((r, i) => `${i + 1}) ${NAME(r)}`),
          );
          expect(
            shown[0]!.kept!.questions[0]!.options.map((o) => o.label),
            ctx,
          ).to.deep.equal(readable.map((r) => `Option ${ids.indexOf(r) + 1}`));
        }
      } else if (end === 'none' || end === 'noid' || end === 'nonObject') {
        // No conversation the bot can use: the live card, neutral.
        expect(shown, ctx).to.have.length(1);
        expect(lines(shown[0]!.text), ctx).to.deep.equal(
          ids.map((_, i) => `${i + 1}) Option ${i + 1}`),
        );
      } else {
        expect(
          shown,
          `${ctx}: picker when the conversation came without the card`,
        ).to.deep.equal([]);
      }
      if (
        end === 'conv' ||
        end === 'conv503' ||
        end === 'notArray' ||
        end === 'otherCard' ||
        end === 'empty'
      )
        expect(completed.callCount, ctx).to.equal(1);
    }
    for (const e of ['conv', 'none'])
      expect(
        tally[e] ?? 0,
        `seed ${SEED}: no turn ended ${e}`,
      ).to.be.greaterThan(0);
  });
});
