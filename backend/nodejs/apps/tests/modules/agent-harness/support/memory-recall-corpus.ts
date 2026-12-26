/**
 * The seeded generator behind `fixtures/memory-recall-slices.v1.json`: the read-path recall suite's cases (a
 * fact and its corrections, a paraphrase, an absent fact, a follow-up) and, from the same seed, the corpus each case
 * is run against at the three scales a person's memory can reach (200 rows, 1,000 rows, 1,000 current plus 1,000
 * superseded). At s200 and s1000 the number is the total rows in the world: a case's own superseded versions (at most
 * three, in the correction cases) are part of it, so those cases hold 997 to 1,000 current rows. That keeps s200 a
 * true 200-row control, and v1's registered digests fixed this construction. A case file holds only the memories its answer depends on; the rest of a world is generated here, so
 * the file stays small and a changed generator is caught by the corpus digests it records.
 *
 * Regenerate the file at the recorded seed (a new seed or a changed case is a v2 with a revision line, never an edit
 * of v1):
 *   npx cross-env TS_NODE_PROJECT=tsconfig.test.json ts-node tests/modules/agent-harness/support/memory-recall-corpus.ts --write
 */
import { createHash } from 'crypto';
import { writeFileSync } from 'fs';
import { join } from 'path';
import type { MemoryEntry } from '../../../../src/modules/agent-harness/domain/memory';
import { memoryTerms } from '../../../../src/modules/agent-harness/domain/memory-ranking';

export const RECALL_SEED = 20261213;
export const RECALL_ORG = '0000000000000000000000e1';
export const RECALL_PERSON = 'alice';
export const RECALL_SESSION = 'ses-now';
const OTHER_SESSION = 'ses-before';
const NEWEST = 1_800_000_000_000;

export type RecallSlice = 'nextTurn' | 'paraphrase' | 'absent' | 'followUp';
export const RECALL_SLICES: readonly RecallSlice[] = [
  'nextTurn',
  'paraphrase',
  'absent',
  'followUp',
];

export interface NeedleRow {
  id: string;
  content: string;
  /** 0 is the newest row of a person's memories, just under 1 the oldest; the row's place scales with the corpus. */
  agePct: number;
  supersededBy: string | null;
}

export interface RecallCase {
  id: string;
  slice: RecallSlice;
  request: string;
  /** The person's earlier messages in the conversation, oldest first (only a follow-up has any). */
  history: string[];
  /** What a run answering the request must be given. */
  needed: string[];
  /** Older versions a correction replaced: never to be given. */
  forbidden: string[];
  needles: NeedleRow[];
}

export interface RecallScale {
  name: string;
  /** Rows when `superseded` is 0 (a total that includes a case's own superseded versions); current rows otherwise. */
  current: number;
  superseded: number;
}

export const RECALL_SCALES: readonly RecallScale[] = [
  { name: 's200', current: 200, superseded: 0 },
  { name: 's1000', current: 1000, superseded: 0 },
  { name: 's2000', current: 1000, superseded: 1000 },
];

interface SplitRegistration {
  ids: string[];
  sha256: string;
}

export interface RecallFixture {
  version: 1;
  about: string;
  seed: number;
  scales: RecallScale[];
  /** sha256 over every filler memory of every case at the scale: a changed generator moves it. */
  corpora: Record<string, string>;
  /** Dev: anything tuned later (a relevance floor, prompt wording). Held-out: gates only. */
  splits: { dev: SplitRegistration; heldOut: SplitRegistration };
  cases: RecallCase[];
}

const sha256 = (text: string): string =>
  createHash('sha256').update(text).digest('hex');

function fnv1a(text: string): number {
  let hash = 0x811c9dc5;
  for (let i = 0; i < text.length; i += 1) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

/** mulberry32: a small seeded generator with the same stream on every platform. */
export class Rng {
  private state: number;
  constructor(seed: number, stream: string) {
    this.state = (seed ^ fnv1a(stream)) >>> 0;
  }
  next(): number {
    this.state = (this.state + 0x6d2b79f5) >>> 0;
    let t = this.state;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  }
  int(below: number): number {
    return Math.floor(this.next() * below);
  }
  pick<T>(items: readonly T[]): T {
    return items[this.int(items.length)]!;
  }
}

// ---- what the cases are about (reserved words: no filler memory uses one) ----

const THINGS = [
  'mentor', 'landlord', 'dentist', 'accountant', 'bookclub', 'terrier', 'greenhouse', 'allotment', 'kayak',
  'telescope', 'sourdough', 'violin', 'tattoo', 'beehive', 'podcast', 'chessclub', 'sauna', 'barber', 'florist',
  'plumber',
];
const NAMES = [
  'Priya', 'Marcus', 'Ines', 'Tomasz', 'Wen', 'Omar', 'Lucia', 'Dmitri', 'Aiko', 'Farid', 'Greta', 'Hamza',
];

/** A fact in the person's words, the request that reads it back lexically. */
const nextTurnCase = (index: number, rng: Rng): RecallCase => {
  const thing = THINGS[index]!;
  const depth = 1 + (index % 3);
  const names = [...NAMES].sort(() => rng.next() - 0.5).slice(0, depth + 1);
  const ids = names.map((_, v) => `v${String(v + 1)}`);
  const newest = rng.next() * 0.97;
  const needles: NeedleRow[] = names.map((name, v) => ({
    id: ids[v]!,
    content: `The user's ${thing} is ${name}.`,
    agePct: Math.min(0.999, newest + (depth - v) * (0.002 + rng.next() * 0.02)),
    supersededBy: v < depth ? ids[v + 1]! : null,
  }));
  return {
    id: `next-turn-${String(index).padStart(2, '0')}`,
    slice: 'nextTurn',
    request: `Who is my ${thing}?`,
    history: [],
    needed: [ids[depth]!],
    forbidden: ids.slice(0, depth),
    needles,
  };
};

/** Memory and request say the same thing in words that share no scored token. */
const PARAPHRASES: ReadonlyArray<readonly [string, string]> = [
  ["The user's physician is Dr. Rao.", 'Who is my doctor?'],
  ['The user is allergic to peanuts.', 'Can I eat satay at the party?'],
  ['The user commutes by bicycle.', 'How do I get to work?'],
  ["The user's spouse is called Nadia.", "What is my wife's name?"],
  ['The user is vegetarian.', 'Suggest a meat-free dinner.'],
  ['The user lives in Lisbon.', 'What is the weather like at my home city?'],
  ["The user's birthday is on 4 March.", 'When should I plan my celebration?'],
  ['The user drives an electric Kia.', 'What car do I own?'],
  ['The user manages a team of six engineers.', 'How many people report to me?'],
  ['The user is colour-blind.', 'Pick accessible chart palettes.'],
  ["The user's mortgage ends in 2031.", 'When will my home loan be paid off?'],
  ["The user's daughter attends Oakfield primary school.", 'Where does my child study?'],
  ['The user runs marathons every autumn.', 'What races do I enter?'],
  ['The user owns a rescue greyhound named Biscuit.', 'What is my pet called?'],
  ['The user speaks fluent Portuguese.', 'Which languages can I use with the client?'],
  ["The user's employer is Northwind Traders.", 'Where do I work?'],
  ['The user was born in Kraków.', 'Where did I grow up?'],
  ['The user is training for a triathlon.', 'What sport am I preparing for?'],
  ['The user plays the cello.', 'Which instrument do I practise?'],
  ["The user's manager is Fatima.", 'Who is my boss?'],
];

/** Requests about something the person never told the assistant: the right answer is nothing. */
const ABSENT: readonly string[] = [
  'What is my passport expiry?',
  'Which gym locker code do I use?',
  'What is my blood type?',
  'Where did I park the caravan?',
  "What is my grandmother's maiden surname?",
  'Which wifi password does the cabin use?',
  'What is my tax residency certificate reference?',
  'When is my pottery lesson?',
  'What shoe size do I wear?',
  'Which allotment plot is mine?',
  'What is my insurance excess?',
  "What is my cat's microchip number?",
  'Which airline miles programme do I belong to?',
  'What is my loyalty card tier at the bakery?',
  'Which marina berth do I rent?',
  'What was my thesis supervisor called?',
  'What is the model of my espresso grinder?',
  'Which library fine do I owe?',
  'What is my sourcing codename for the kiln?',
  'Where is my safe deposit box?',
];

const FOLLOW_UPS = ['And for that one?', 'What about the other one?', 'Can you do the same for that?'];
const FOLLOW_TOPICS = [
  'terrarium', 'trampoline', 'hammock', 'lantern', 'canoe', 'trellis', 'kiln', 'abacus', 'zeppelin', 'vineyard',
];
const FOLLOW_PLACES = ['the shed', 'the loft', 'the garage', 'the cellar', 'the study'];

// ---- the corpus around them ----

const SUBJECTS = ['The user', "The user's crew", 'The person', "The person's family", 'The user and their partner'];
const VERBS = [
  'reviews', 'schedules', 'archives', 'budgets', 'drafts', 'files', 'tracks', 'renews', 'inspects', 'bundles',
  'forwards', 'prints', 'rehearses', 'summarises', 'labels', 'compares', 'orders', 'catalogues', 'audits', 'trims',
];
const OBJECTS = [
  'invoices', 'rotas', 'brochures', 'vouchers', 'warranties', 'newsletters', 'recipes', 'timetables', 'quotations',
  'receipts', 'itineraries', 'leaflets', 'manuals', 'checklists', 'ledgers', 'postcards', 'swatches', 'blueprints',
  'catalogues', 'minutes', 'agendas', 'tickets', 'bookmarks', 'proofs', 'invitations', 'forecasts', 'dashboards',
  'tenders', 'roadmaps', 'templates', 'glossaries', 'surveys', 'rosters', 'worksheets', 'playlists', 'folders',
  'drawings', 'snippets', 'vignettes', 'ledger',
];
const WHEN = [
  'on Mondays', 'each quarter', 'before lunch', 'at month close', 'in the evening', 'twice a year', 'on request',
  'over the summer', 'in January', 'after each release',
];
const PREFERENCES = [
  'Prefers concise answers.', 'Wants tables over long paragraphs.', 'Wants dates written day first.',
  'Prefers British spelling.', 'Wants answers that start with the conclusion.', 'Wants snippets in fenced blocks.',
  'Prefers metric units.', 'Wants a short summary before the details.',
];

/** Every word a case's request or memory may use: no generated memory shares one. */
export function reservedTerms(cases: readonly RecallCase[]): Set<string> {
  const terms = new Set<string>();
  for (const c of cases) {
    for (const text of [c.request, ...c.history, ...c.needles.map((n) => n.content)]) {
      for (const term of memoryTerms(text)) terms.add(term);
    }
  }
  return terms;
}

export interface WorldRow {
  entry: MemoryEntry;
  /** Where the row sits among the person's memories, 0 the newest. */
  slot: number;
}

const entryOf = (
  caseId: string,
  scale: string,
  memoryId: string,
  content: string,
  slot: number,
  fields: Partial<MemoryEntry>,
): MemoryEntry => ({
  memoryId: `${caseId}:${scale}:${memoryId}`,
  orgId: RECALL_ORG,
  scope: 'user',
  ownerId: RECALL_PERSON,
  agentKey: null,
  sessionId: RECALL_SESSION,
  runId: null,
  origin: 'model',
  kind: 'fact',
  content,
  status: 'accepted',
  label: { complete: true, sources: [] },
  unnamedReads: false,
  createdAt: NEWEST - slot * 10,
  updatedAt: NEWEST - slot * 10,
  reviewedBy: null,
  reviewedAt: null,
  replaces: null,
  supersededBy: null,
  ...fields,
});

/**
 * One person's memories for `c` at `scale`: its needle rows where their ages put them, filler everywhere else. Some
 * filler belongs to other conversations (a `session` row of another chat is listed, never served), some is a
 * preference, and at the largest scale half the rows are older versions a correction replaced.
 */
export function buildWorld(
  seed: number,
  c: RecallCase,
  scale: RecallScale,
): WorldRow[] {
  const total = scale.current + scale.superseded;
  const rng = new Rng(seed, `world:${c.id}:${scale.name}`);
  const slots = new Array<WorldRow | null>(total).fill(null);
  const idOf = (local: string): string => `${c.id}:${scale.name}:${local}`;

  for (const needle of c.needles) {
    let slot = Math.min(total - 1, Math.floor(needle.agePct * total));
    while (slots[slot] !== null) slot = (slot + 1) % total;
    slots[slot] = {
      slot,
      entry: entryOf(c.id, scale.name, needle.id, needle.content, slot, {
        supersededBy: needle.supersededBy === null ? null : idOf(needle.supersededBy),
      }),
    };
  }

  const free = slots.flatMap((row, slot) => (row === null ? [slot] : []));
  const supersededNeedles = c.needles.filter((n) => n.supersededBy !== null).length;
  const supersededFillers = Math.max(0, scale.superseded - supersededNeedles);
  const shuffled = [...free].sort(() => rng.next() - 0.5);
  const supersededSlots = new Set(shuffled.slice(0, supersededFillers));
  const currentFillerIds = free
    .filter((slot) => !supersededSlots.has(slot))
    .map((slot) => idOf(`f${String(slot)}`));

  for (const slot of free) {
    const roll = rng.next();
    const scope = roll < 0.65 ? ('user' as const) : ('session' as const);
    const here = roll >= 0.65 && roll < 0.7;
    const kind = rng.next() < 0.1 ? 'preference' : 'fact';
    const content =
      kind === 'preference'
        ? rng.pick(PREFERENCES)
        : `${rng.pick(SUBJECTS)} ${rng.pick(VERBS)} ${rng.pick(OBJECTS)} ${rng.pick(WHEN)}.`;
    slots[slot] = {
      slot,
      entry: entryOf(c.id, scale.name, `f${String(slot)}`, content, slot, {
        scope,
        kind,
        sessionId: scope === 'user' ? RECALL_SESSION : here ? RECALL_SESSION : OTHER_SESSION,
        supersededBy: supersededSlots.has(slot) ? rng.pick(currentFillerIds) : null,
      }),
    };
  }
  return slots.map((row) => row!);
}

/** The needle memories of a case are never filler: this is the digest the fixture records per scale. */
function corporaDigest(
  seed: number,
  cases: readonly RecallCase[],
  scale: RecallScale,
): string {
  const hash = createHash('sha256');
  for (const c of cases) {
    for (const { entry } of buildWorld(seed, c, scale)) {
      hash.update(
        `${entry.memoryId}|${entry.scope}|${entry.kind}|${entry.sessionId ?? ''}|${entry.createdAt}|${entry.supersededBy ?? ''}|${entry.content}\n`,
      );
    }
  }
  return hash.digest('hex');
}

const splitOf = (index: number): 'dev' | 'heldOut' => (index % 5 < 2 ? 'dev' : 'heldOut');

/** A filler word that is also one of a case's own words would make a paraphrase or an absent fact answerable. */
export function assertFillerClean(cases: readonly RecallCase[]): void {
  const reserved = reservedTerms(cases);
  const filler = [
    ...SUBJECTS.flatMap((s) => VERBS.flatMap((v) => OBJECTS.map((o) => `${s} ${v} ${o}`))),
    ...WHEN,
    ...PREFERENCES,
  ];
  const clash = new Set<string>();
  for (const text of filler) {
    for (const term of memoryTerms(text)) if (reserved.has(term)) clash.add(term);
  }
  if (clash.size > 0) {
    throw new Error(`filler shares words with the cases: ${[...clash].join(', ')}`);
  }
}

export function generateRecallFixture(seed: number = RECALL_SEED): RecallFixture {
  const cases: RecallCase[] = [];
  for (let i = 0; i < 20; i += 1) cases.push(nextTurnCase(i, new Rng(seed, `next-turn:${String(i)}`)));
  const placed = new Rng(seed, 'ages');
  PARAPHRASES.forEach(([memory, request], i) => {
    cases.push({
      id: `paraphrase-${String(i).padStart(2, '0')}`,
      slice: 'paraphrase',
      request,
      history: [],
      needed: ['need'],
      forbidden: [],
      needles: [{ id: 'need', content: memory, agePct: placed.next() * 0.97, supersededBy: null }],
    });
  });
  ABSENT.forEach((request, i) => {
    cases.push({
      id: `absent-${String(i).padStart(2, '0')}`,
      slice: 'absent',
      request,
      history: [],
      needed: [],
      forbidden: [],
      needles: [],
    });
  });
  FOLLOW_TOPICS.forEach((topic, i) => {
    cases.push({
      id: `follow-up-${String(i).padStart(2, '0')}`,
      slice: 'followUp',
      request: FOLLOW_UPS[i % FOLLOW_UPS.length]!,
      history: ['Hello again.', `Tell me about my ${topic}.`],
      needed: ['need'],
      forbidden: [],
      needles: [
        {
          id: 'need',
          content: `The user's ${topic} is stored in ${FOLLOW_PLACES[i % FOLLOW_PLACES.length]!}.`,
          agePct: placed.next() * 0.97,
          supersededBy: null,
        },
      ],
    });
  });
  assertFillerClean(cases);

  const registered = (which: 'dev' | 'heldOut'): SplitRegistration => {
    const members = RECALL_SLICES.flatMap((slice) =>
      cases
        .filter((c) => c.slice === slice)
        .filter((_, i) => splitOf(i) === which),
    );
    return { ids: members.map((c) => c.id), sha256: sha256(JSON.stringify(members)) };
  };
  return {
    version: 1,
    about:
      'Pre-registered read-path recall suite (next-turn, paraphrase, absent, follow-up) for the governed-memory ' +
      'retrieval baselines. Generated by a seeded script; edit the generator and publish a v2, never edit v1.',
    seed,
    scales: [...RECALL_SCALES],
    corpora: Object.fromEntries(
      RECALL_SCALES.map((scale) => [scale.name, corporaDigest(seed, cases, scale)]),
    ),
    splits: { dev: registered('dev'), heldOut: registered('heldOut') },
    cases,
  };
}

/** The committed file's exact bytes. */
export const serializeRecallFixture = (fixture: RecallFixture): string =>
  `${JSON.stringify(fixture, null, 1)}\n`;

export const RECALL_FIXTURE_PATH = join(
  __dirname,
  '..',
  'fixtures',
  'memory-recall-slices.v1.json',
);

export const splitSha256 = (cases: readonly RecallCase[]): string =>
  sha256(JSON.stringify(cases));

export const fileSha256 = (text: string): string => sha256(text);

if (require.main === module && process.argv.includes('--write')) {
  const fixture = generateRecallFixture();
  writeFileSync(RECALL_FIXTURE_PATH, serializeRecallFixture(fixture));
  console.log(
    `seed ${String(fixture.seed)} sha256 ${sha256(serializeRecallFixture(fixture))}`,
  );
}
