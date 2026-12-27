import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  historyForModel,
  newReadable,
  redactConversationFor,
  redactMessagesFor,
} from '../../../../src/modules/enterprise_search/utils/viewer-redaction';
import {
  storedCardForm,
  storedCardReply,
} from '../../../../src/libs/utils/card-options-access';
import * as searchUtils from '../../../../src/modules/enterprise_search/utils/utils';
import { plainFollowUpContext } from '../../../../src/modules/enterprise_search/utils/follow-up-turn';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';
import { accessCheckBreakers } from '../../../../src/modules/enterprise_search/utils/access-check-breaker';

/**
 * Two readers of one chat, generated worlds (FUZZ_SEED, FUZZ_N). Alice owns the chat, raises cards of record options
 * and replies to them (by ids, sometimes with an older reply text that carries a title). Bob reads the chat as a
 * share viewer (every render path) and sends in it (the real follow-up context). Oracle:
 *   Bob never gets a record title, a card, an option id, a record id, or Alice's reply text or `answers`, whatever
 *   he can read and however the access service fails;
 *   Alice sees a record title on a card only when her own check of this render found it readable;
 *   the follow-up context sent to the model names no title, and carries a card option, or names a reply's pick, only
 *   for a record the sender's own history check found readable.
 */
const SEED = Number(process.env.FUZZ_SEED ?? 1765000901);
const N = Number(process.env.FUZZ_N ?? 40);
const rng = (seed: number) => () => {
  seed = (seed + 0x6d2b79f5) | 0;
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
};
const appConfig: any = { aiBackend: 'http://ai.invalid', jwtSecret: 'j', scopedJwtSecret: 's' };
const ALICE = 'a1a1a1a1a1a1a1a1a1a1a1a1';
const BOB = 'b2b2b2b2b2b2b2b2b2b2b2b2';
const ORG = 'c3c3c3c3c3c3c3c3c3c3c3c3';
const RECS = Array.from({ length: 7 }, (_, i) => `rec${i}x${SEED.toString(36)}`);
const TITLE = (r: string) => `TITLE-${r}-secret`;
type Fail = 'none' | '503' | 'throw' | 'malformed' | 'names-list' | 'partial';

let acl: Record<string, Set<string>> = {};
let fail: Fail = 'none';
let dropOne = '';

const install = () => {
  sinon.stub(AuthTokenService.prototype, 'generateScopedToken').callsFake((p: any) => `tok:${p.userId}`);
  sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (this: any) {
    const viewer = String(this.headers?.Authorization ?? this.headers?.authorization ?? '').replace('Bearer tok:', '');
    const body = typeof this.body === 'string' ? JSON.parse(this.body) : this.body;
    if (fail === '503') return { statusCode: 503, data: {}, msg: '' } as any;
    if (fail === 'throw') throw new Error('socket hang up');
    const can = acl[viewer] ?? new Set<string>();
    let accessible = (body.recordIds as string[]).filter((r) => can.has(r));
    if (fail === 'partial') accessible = accessible.filter((r) => r !== dropOne);
    // A hostile service: names for every id asked, readable or not.
    const names: Record<string, string> = {};
    for (const id of body.recordIds ?? []) names[id] = TITLE(id);
    const data: any = { accessible, accessibleUrls: [], unmatchedUrls: [], names };
    if (fail === 'malformed') data.accessible = accessible.join(',');
    if (fail === 'names-list') data.names = Object.values(names);
    return { statusCode: 200, data, msg: '' } as any;
  });
};

// Whether the reader's check of this world found `rec` readable.
const readableFor = (reader: string, rec: string): boolean =>
  (fail === 'none' || (fail === 'partial' && rec !== dropOne)) && acl[reader]!.has(rec);

const pick = <T>(r: () => number, xs: readonly T[]): T => xs[Math.floor(r() * xs.length)]!;
const subset = <T>(r: () => number, xs: readonly T[], p = 0.5): T[] => xs.filter(() => r() < p);

// Each card reply's row id and the record its pick names.
let picks = new Map<string, string>();

const world = (r: () => number) => {
  const rows: any[] = [];
  picks = new Map();
  const turns = 1 + Math.floor(r() * 3);
  let n = 0;
  const id = () => `m${(n++).toString().padStart(3, '0')}`;
  for (let t = 0; t < turns; t++) {
    rows.push({ _id: id(), messageType: 'user_query', content: `question ${t}`, senderId: ALICE });
    const recs = subset(r, RECS, 0.45);
    if (recs.length === 0) recs.push(pick(r, RECS));
    const uuid = `q-${t}`;
    const payload = storedCardForm({
      name: 'ask_user_question',
      questions: [
        {
          uuid,
          question: 'Several documents match. Which one should I use?',
          options: recs.map((rec, i) => ({ id: `opt${i}-${t}`, label: TITLE(rec), recordId: rec })),
        },
      ],
    });
    if (r() < 0.5) {
      rows.push({ _id: id(), messageType: 'tool_call', content: '', senderId: ALICE, tools: [{ toolName: 'ask_user_question', toolResult: payload }] });
    } else {
      rows.push({
        _id: id(), messageType: 'bot_response', content: '', senderId: ALICE,
        parts: [{ type: 'tool_call', toolName: 'ask_user_question', toolCallId: `c${t}`, resultPreview: JSON.stringify(payload) }],
        tools: [{ toolName: 'ask_user_question', toolResult: payload }],
      });
    }
    const chosen = Math.floor(r() * recs.length);
    const answers = [{ questionUuid: uuid, optionIds: [`opt${chosen}-${t}`] }];
    const older = `User selections:\n1. "Several documents match. Which one should I use?" → ${TITLE(recs[chosen]!)}`;
    const content = r() < 0.3 ? older : storedCardReply(rows, older, answers);
    const replyId = id();
    picks.set(replyId, recs[chosen]!);
    rows.push({ _id: replyId, messageType: 'user_query', content, senderId: ALICE, ...(r() < 0.85 && { answers }) });
    rows.push({ _id: id(), messageType: 'bot_response', content: `answer ${t}`, senderId: ALICE });
  }
  return rows;
};

const cardsOf = (rows: any[]): any[] =>
  rows.flatMap((m) =>
    [...(m.tools ?? []).map((x: any) => x.toolResult), ...(m.parts ?? []).map((p: any) => p.resultPreview)].flatMap((res: any) => {
      let v = res;
      if (typeof v === 'string') { try { v = JSON.parse(v); } catch { return []; } }
      return (v?.questions ?? []).flatMap((q: any) => q.options ?? []);
    }),
  );

const bobLeaks = (out: unknown): string[] => {
  // The neutral marker for another person's card answer is the one allowed form.
  const text = JSON.stringify(out).split('User selections:\\nAnswered a question from the assistant.').join('');
  const bad: string[] = [];
  for (const rec of RECS) {
    if (text.includes(TITLE(rec))) bad.push(`title ${rec}`);
    else if (text.includes(rec)) bad.push(`record id ${rec}`);
  }
  if (text.includes('User selections')) bad.push('reply text');
  if (/"optionIds"/.test(text)) bad.push('answers');
  if (/opt\d+-\d+/.test(text)) bad.push('option id');
  if (/"questions"/.test(text)) bad.push('card');
  return bad;
};

// The follow-up context the model is sent when `sender` writes the next message.
const followUpContext = (rows: any[], sender: string, conversation: any) =>
  plainFollowUpContext(
    { conversation, userRow: { _id: 'next', seq: rows.length }, run: { requestedBy: sender } } as any,
    { appConfig, feed: { historyBefore: async () => rows } } as any,
  );

describe(`card options, two readers, generated chats (FUZZ_SEED=${SEED}, FUZZ_N=${N})`, () => {
  beforeEach(() => install());
  afterEach(() => sinon.restore());

  it("Bob never sees Alice's card, its names or her replies; Alice's names and her model's options follow her own check", async () => {
    const r = rng(SEED);
    const failures: string[] = [];
    let aliceNamed = 0;
    let aliceModelOptions = 0;
    let aliceNamedReplies = 0;
    let aliceReadableToHistory = 0;
    let bobHistoryTurns = 0;
    for (let k = 0; k < N; k++) {
      const rows = world(r);
      acl = { [ALICE]: new Set(subset(r, RECS, 0.6)), [BOB]: new Set(r() < 0.5 ? RECS : subset(r, RECS, 0.6)) };
      fail = pick(r, ['none', 'none', 'none', '503', 'throw', 'malformed', 'names-list', 'partial'] as const);
      dropOne = pick(r, RECS);
      // Each world starts with the breaker closed, so a fault in one world does not decide the next.
      accessCheckBreakers.reset();
      const tag = `world ${k} fail=${fail}`;
      const bob = { userId: BOB, orgId: ORG };
      const alice = { userId: ALICE, orgId: ORG };
      const shared: any = { _id: 'conv1', orgId: ORG, userId: ALICE, isShared: true, sharedWith: [{ userId: BOB, accessLevel: 'write' }] };
      const views: Array<[string, unknown]> = [];
      views.push(['view', await redactMessagesFor(appConfig, bob, rows, () => ALICE, {})]);
      views.push(['conversation', await redactConversationFor(appConfig, bob, { initiator: ALICE, userId: ALICE, orgId: ORG, sharedWith: [{ userId: BOB, accessLevel: 'read' }], messages: rows } as any)]);
      const at = 1 + Math.floor(r() * (rows.length - 1));
      views.push(['page', await redactMessagesFor(appConfig, bob, rows.slice(at), () => ALICE, { leadUnknown: true })]);
      const bobContext = await followUpContext(rows, BOB, shared);
      bobHistoryTurns += bobContext.previousConversations.length;
      views.push(['follow-up context', bobContext.previousConversations]);
      for (const [where, out] of views) {
        const bad = bobLeaks(out);
        if (bad.length > 0) failures.push(`${tag} Bob ${where}: ${[...new Set(bad)].join(', ')}`);
      }
      // Alice's render: an option, and its title, only for what her own check of this render found readable.
      const own = (await redactMessagesFor(appConfig, alice, rows, () => ALICE, {})) as any[];
      for (const o of cardsOf(own)) {
        if (String(o?.label).startsWith('TITLE-')) aliceNamed += 1;
        if (o?.recordId !== undefined && !readableFor(ALICE, o.recordId)) failures.push(`${tag} Alice shown option of ${o.recordId}`);
        const rec = RECS.find((x) => o?.label === TITLE(x));
        if (rec !== undefined && !readableFor(ALICE, rec)) failures.push(`${tag} Alice shown ${rec}`);
      }
      // Alice's next message in her own chat: her model is told an option only of a record her check found readable.
      // In her own chat her rows are the owner's, which carry no sender.
      const mine: any = { _id: 'conv2', orgId: ORG, userId: ALICE };
      const ownRows = rows.map((row) => {
        const own = { ...row };
        delete own.senderId;
        return own;
      });
      const format = sinon.spy(searchUtils, 'formatPreviousConversations');
      const aliceTurns = (await followUpContext(ownRows, ALICE, mine)).previousConversations as any[];
      // The history formatter is told what her own check found readable, nothing more.
      const access = format.lastCall?.args[1];
      format.restore();
      for (const rec of RECS) {
        if (access?.readable(rec) && !readableFor(ALICE, rec)) failures.push(`${tag} Alice's history formatter may read ${rec}`);
        if (access?.readable(rec)) aliceReadableToHistory += 1;
      }
      const aliceText = JSON.stringify(aliceTurns);
      // Her reply reaches her model naming the option she picked only while she can read its record.
      for (const turn of aliceTurns) {
        const rec = picks.get(String(turn._ref));
        if (rec === undefined || !/→ Option \d/.test(String(turn.content))) continue;
        if (readableFor(ALICE, rec)) aliceNamedReplies += 1;
        else failures.push(`${tag} Alice's model history names her pick of ${rec}`);
      }
      for (const rec of RECS) {
        if (aliceText.includes(TITLE(rec))) failures.push(`${tag} Alice's model history names ${rec}`);
        else if (aliceText.includes(rec) && !readableFor(ALICE, rec)) failures.push(`${tag} Alice's model history offers ${rec}`);
        else if (aliceText.includes(rec)) aliceModelOptions += 1;
      }
      const history = await historyForModel(appConfig, alice, rows, newReadable(), { agentKey: undefined, ownerId: alice.userId });
      if (RECS.some((x) => JSON.stringify(history).includes(TITLE(x)) && !rows.some((m) => m.content.includes(TITLE(x)))))
        failures.push(`${tag} Alice's stored history names a card option`);
    }
    // The oracle is not vacuous: Alice is shown names, her model is offered options, Bob's history is built.
    expect(aliceNamed, 'Alice is shown names in some worlds').to.be.greaterThan(0);
    expect(aliceModelOptions, "Alice's model is offered some options").to.be.greaterThan(0);
    expect(aliceNamedReplies, "Alice's model is told some of her picks").to.be.greaterThan(0);
    expect(aliceReadableToHistory, "some records are readable to Alice's history").to.be.greaterThan(0);
    expect(bobHistoryTurns, "Bob's history is built").to.be.greaterThan(0);
    expect(failures.slice(0, 25)).to.deep.equal([]);
  });
});
