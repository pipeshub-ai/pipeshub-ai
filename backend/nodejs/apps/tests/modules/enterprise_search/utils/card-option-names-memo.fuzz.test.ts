import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  historyForModel,
  newReadable,
  redactConversationFor,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import { storedCardForm } from '../../../../src/libs/utils/card-options-access';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';

/**
 * Model history fills the memo, access changes, then the end-of-turn conversation renders
 * with that memo, as the live routes do. Seeded (FUZZ_SEED, FUZZ_N). A card option is shown, and named, only as this render's own call
 * answered; a failed call shows none of them; model history never holds a name, the memo only those of readable records; one call per render.
 */
const appConfig: any = {
  aiBackend: 'http://ai.invalid',
  jwtSecret: 'test-jwt',
  scopedJwtSecret: 'test-scoped',
};
const USER = 'a1a1a1a1a1a1a1a1a1a1a1a1';
const ORG = 'c3c3c3c3c3c3c3c3c3c3c3c3';
const POOL = ['rec-0', 'rec-1', 'rec-2', 'rec-3', 'rec-4', 'rec-5', 'rec-6'];
const NAME = (r: string) => `Zq title ${r} final`;
const SEED = Number(process.env.FUZZ_SEED ?? 341709928);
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
const subset = (xs: string[]) => new Set(xs.filter(() => rng() < 0.55));

let acl = new Set<string>();
let mode: 'ok' | '503' | 'throw' | 'malformed' = 'ok';
let calls: any[] = [];
const install = () => {
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').returns('tok');
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (
    this: any,
  ) {
    const body =
      typeof this.body === 'string' ? JSON.parse(this.body) : this.body;
    calls.push(body);
    if (mode === '503') return { statusCode: 503, data: {}, msg: '' } as any;
    if (mode === 'throw') throw new Error('socket hang up');
    const names = Object.fromEntries(
      ((body.recordIds ?? []) as string[]).map((id) => [id, NAME(id)]),
    );
    if (mode === 'malformed')
      return {
        statusCode: 200,
        data: { accessible: 'rec-0', names },
        msg: '',
      } as any;
    const accessible = (body.recordIds as string[]).filter((r) => acl.has(r));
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
  });
const optionsOf = (
  messages: any[],
  uuid: string,
): Array<{ label: string; recordId?: string }> =>
  messages.flatMap((m) =>
    (m.tools ?? []).flatMap((t: any) => {
      const r =
        typeof t.toolResult === 'string'
          ? JSON.parse(t.toolResult)
          : t.toolResult;
      return (r?.questions ?? [])
        .filter((q: any) => q.uuid === uuid)
        .flatMap((q: any) => q.options);
    }),
  );

describe(`named end-of-turn render after model history, same memo (seed ${SEED}, ${N} turns)`, () => {
  beforeEach(() => {
    install();
    calls = [];
    mode = 'ok';
  });
  afterEach(() => sinon.restore());

  it("names and options come only from the end render's own call", async () => {
    const tally: Record<string, number> = {};
    for (let t = 0; t < N; t++) {
      const cards = Array.from(
        { length: 1 + Math.floor(rng() * 3) },
        (_, k) => ({
          uuid: `q-${t}-${k}`,
          ids: [
            ...new Set(
              Array.from({ length: 1 + Math.floor(rng() * 3) }, () =>
                pick(POOL),
              ),
            ),
          ],
        }),
      );
      const cited = [...subset(POOL)];
      const messages: any[] = [];
      cards.forEach((c, k) => {
        messages.push({
          _id: `u${k}`,
          messageType: 'user_query',
          content: 'q',
          senderId: USER,
        });
        messages.push({
          _id: `b${k}`,
          messageType: 'bot_response',
          content: 'See [1]',
          senderId: USER,
          citations: cited
            .slice(k, k + 2)
            .map((r) => ({ citationData: { metadata: { recordId: r } } })),
        });
        messages.push({
          _id: `t${k}`,
          messageType: 'tool_call',
          content: '',
          senderId: USER,
          tools: [
            { toolName: 'ask_user_question', toolResult: card(c.uuid, c.ids) },
          ],
        });
      });
      // Cited records stay readable: an answer whose source is lost hides its turn's card too (by design), which is not
      // what this test is about.
      acl = new Set([...subset(POOL), ...cited.slice(0, cards.length + 1)]);
      mode = 'ok';
      const memo = newReadable();
      calls = [];
      const history = await historyForModel(
        appConfig,
        { userId: USER, orgId: ORG },
        messages,
        memo,
        { agentKey: undefined, ownerId: USER },
      );
      const ctx = () => `seed ${SEED} turn ${t}`;
      expect(
        JSON.stringify(history),
        `${ctx()}: a name in model history`,
      ).to.not.match(/Zq title/);
      // Access changes between the history and the end of the turn.
      const before = new Set(acl);
      acl = new Set([
        ...[...POOL].filter((r) =>
          rng() < 0.3 ? !before.has(r) : before.has(r),
        ),
        ...cited.slice(0, cards.length + 1),
      ]);
      mode = pick([
        'ok',
        'ok',
        'ok',
        'ok',
        '503',
        'throw',
        'malformed',
      ] as const);
      tally[mode] = (tally[mode] ?? 0) + 1;
      const memoBefore = JSON.stringify({
        ids: [...memo.ids].sort(),
        asked: [...memo.asked].sort(),
      });
      calls = [];
      const conv = await redactConversationFor(
        appConfig,
        { userId: USER, orgId: ORG },
        { _id: 'c1', initiator: USER, messages },
        { known: memo },
      );
      const cardIds = [...new Set(cards.flatMap((c) => c.ids))];
      expect(calls.length, `${ctx()}: calls in one render`).to.be.at.most(1);
      if (calls.length === 1)
        expect(
          [...calls[0].recordIds].sort(),
          `${ctx()}: records asked again`,
        ).to.deep.equal(cardIds.slice().sort());
      expect(
        JSON.stringify([...memo.ids, ...memo.asked, ...memo.urls]),
        `${ctx()}: a name in the memo`,
      ).to.not.match(/Zq title/);
      if (mode !== 'ok')
        expect(
          JSON.stringify({
            ids: [...memo.ids].sort(),
            asked: [...memo.asked].sort(),
          }),
          `${ctx()}: failed call changed the memo`,
        ).to.equal(memoBefore);
      for (const c of cards) {
        const shown = optionsOf(conv.messages, c.uuid);
        const want = mode === 'ok' ? c.ids.filter((r) => acl.has(r)) : [];
        expect(
          shown.map((o) => o.label),
          `${ctx()} ${mode} card ${c.uuid} ids=${c.ids} acl=${[...acl]}`,
        ).to.deep.equal(want.map(NAME));
      }
      for (const r of POOL)
        if (!(mode === 'ok' && acl.has(r) && cardIds.includes(r)))
          expect(JSON.stringify(conv), `${ctx()}: name of ${r}`).to.not.contain(
            NAME(r),
          );
    }
    for (const m of ['ok', '503'])
      expect(
        tally[m] ?? 0,
        `seed ${SEED}: no render with ${m}`,
      ).to.be.greaterThan(0);
  });
});
