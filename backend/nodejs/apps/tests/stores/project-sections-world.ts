/**
 * A project for the section plan tests on a real MongoDB: one large project, the caller's chats in it and elsewhere,
 * and another org of the same size. Four callers: `light` owns 10 of the project's chats, `dense` an eighth of them,
 * `heavy` 10 of them and 4,000 newer chats elsewhere in the org, `recent` half of them, the project's newest. All but
 * two of the caller's are private. Also what a list sent to MongoDB, and how many index keys each read examines.
 */
import { expect } from 'chai';
import mongoose from 'mongoose';
import { ChatSession } from '../../src/modules/enterprise_search/schema/chat.session.schema';

export type Caller = 'light' | 'dense' | 'heavy' | 'recent';

export interface ProjectWorld {
  org: string;
  me: string;
  project: string;
  /** Another project the caller can read, with some of their chats in it. */
  elsewhere: string;
  /** The caller's own section, newest first: their chats in the project with nobody else in them, private. */
  own: string[];
  /** The shared section, newest first: the caller's own shared chats and those of others that name them. */
  shared: string[];
  /** The project section, newest first: every other chat of the project the caller can read. */
  open: string[];
  /** Every chat of the caller's in the project. */
  mine: number;
  /** How many keys a page of 10 of the project section reads at most: its index down to the section's tenth row. */
  openPageKeys: number;
  /** The project's chats in the project section's index (shared, readable by the project or with share rows). */
  sharedIndexSize: number;
  /** How many keys a page of 10 of the whole list reads at most: the project's chats down to its tenth row. */
  wholePageKeys: number;
  /** Every chat of the project, the caller's or not. */
  projectSize: number;
}

const id = (): mongoose.Types.ObjectId => new mongoose.Types.ObjectId();

/**
 * Seeds one caller's world in an org of its own. Readable by the caller: their own chats and, of the others', every
 * third one (open to the project). Every seventh of the others' is shared with people, the caller among them for half:
 * readable too when the list reads share rows (`shareRows`). Every fiftieth from the second has a share row naming the
 * caller but no `isShared` (written before the flag was kept with the rows): it names them only when the list reads
 * share rows. Of the caller's own in the project, the second is shared, the third is open to the project, and the fifth
 * has a share row but no `isShared`, which stays in their own section.
 */
export async function seedProjectWorld(
  caller: Caller,
  size: number,
  { shareRows = false }: { shareRows?: boolean } = {},
): Promise<ProjectWorld> {
  const org = id(), me = id(), project = id(), elsewhere = id(), org2 = id();
  const others = Array.from({ length: 20 }, id);
  const base = Date.now();
  const mine =
    caller === 'recent'
      ? new Set(Array.from({ length: Math.floor(size / 2) }, (_, i) => i))
      : caller === 'dense'
        ? new Set(Array.from({ length: Math.floor(size / 8) }, (_, i) => i * 8))
        : new Set(Array.from({ length: 10 }, (_, i) => Math.floor(((i + 0.5) * size) / 10)));
  const chat = (n: number, over: Record<string, unknown>) => ({
    _id: id(), orgId: org, userId: me, initiator: me, title: `c${String(n)}`, sessionType: 'chat', isShared: false,
    sharedWith: [], isDeleted: false, isArchived: false, status: 'Complete', lastActivityAt: base - n * 1000,
    createdAt: new Date(), updatedAt: new Date(), ...over,
  });
  const docs: Array<Record<string, unknown>> = [];
  const own: string[] = [];
  const shared: string[] = [];
  const open: string[] = [];
  let openPageKeys = 0;
  let sharedIndexSize = 0;
  let wholePageKeys = 0;
  let mineSeen = 0;
  for (let i = 0; i < size; i++) {
    const isMine = mine.has(i);
    const nth = isMine ? ++mineSeen : 0;
    const owner = isMine ? me : others[i % others.length]!;
    const isShared = isMine ? nth === 2 : i % 7 === 0;
    const rowWithoutFlag = isMine ? nth === 5 : i % 50 === 1;
    const openToProject = isMine ? nth === 3 : i % 3 === 0;
    const hasRow = isShared || rowWithoutFlag;
    const person = !isMine && (i % 14 === 0 || rowWithoutFlag) ? me : others[(i + 1) % others.length];
    const doc = chat(i, {
      userId: owner, initiator: owner, projectId: project, isShared,
      sharedWith: hasRow ? [{ userId: person, accessLevel: 'read' }] : [],
      projectVisibility: openToProject ? 'project' : 'private',
    });
    docs.push(doc);
    const namesMe = hasRow && person === me && (isShared || shareRows);
    if (hasRow || openToProject) {
      sharedIndexSize++;
      if (open.length < 10) openPageKeys++;
    }
    if (!isMine && !openToProject && !(shareRows && namesMe)) continue;
    if (isMine && !isShared && !openToProject) own.push(String(doc._id));
    else if (isMine ? isShared : namesMe) shared.push(String(doc._id));
    else open.push(String(doc._id));
    if (own.length + shared.length + open.length === 10) wholePageKeys = i + 1;
  }
  const mineElsewhere = caller === 'heavy' ? 4000 : 200;
  for (let i = 0; i < mineElsewhere; i++) {
    docs.push(chat(caller === 'heavy' ? -1 - i : size + i * 7, i % 2 ? { projectId: elsewhere } : {}));
  }
  for (let i = 0; i < size; i++) {
    const owner = others[i % others.length];
    docs.push(chat(i, { orgId: org2, userId: owner, initiator: owner, projectId: id(), isShared: i % 5 === 0 }));
  }
  for (let i = 0; i < docs.length; i += 5000) await ChatSession.collection.insertMany(docs.slice(i, i + 5000));
  return {
    org: org.toHexString(), me: me.toHexString(), project: project.toHexString(), elsewhere: elsewhere.toHexString(),
    own, shared, open, mine: mine.size, openPageKeys, sharedIndexSize, wholePageKeys, projectSize: size,
  };
}

export interface SentRead {
  method: 'find' | 'countDocuments';
  filter: object;
  options: { hint?: object };
}

/** Runs `list` and returns what it sent to the chat collection: each find and count, with its filter and options. */
export async function readsOf<T>(list: () => Promise<T>): Promise<{ result: T; sent: SentRead[] }> {
  const sent: SentRead[] = [];
  mongoose.set('debug', (collection: string, method: string, ...args: unknown[]) => {
    if (collection === ChatSession.collection.collectionName && (method === 'find' || method === 'countDocuments')) {
      sent.push({
        method,
        filter: args[0] as object,
        // after the filter: a projection for a find, then the options (`hint`, `sort`, `limit`)
        options: Object.assign({}, ...args.slice(1).filter((a) => typeof a === 'object' && a !== null)),
      });
    }
  });
  try {
    return { result: await list(), sent };
  } finally {
    mongoose.set('debug', false);
  }
}

export interface ReadPlan {
  indexes: string[];
  sorted: boolean;
  collscan: boolean;
  keys: number;
}

/** How MongoDB runs a read the list sent: a find as a page of 10 newest first (or `whole`, as it is), a count as the count it is. */
export async function planOf(sent: SentRead[], method: SentRead['method'], whole = false): Promise<ReadPlan> {
  const read = sent.find((s) => s.method === method);
  expect(read, `the list sent a ${method}`).to.not.equal(undefined);
  const options = read!.options.hint ? { hint: read!.options.hint } : {};
  const coll = ChatSession.collection;
  const explained = (method === 'find'
    ? await (whole ? coll.find(read!.filter, options) : coll.find(read!.filter, options).sort({ lastActivityAt: -1, _id: -1 }).limit(10)).explain('executionStats')
    : await coll.aggregate([{ $match: read!.filter }, { $group: { _id: 1, n: { $sum: 1 } } }], options).explain('executionStats')) as unknown;
  const text = JSON.stringify(explained);
  const plan = JSON.stringify((explained as { queryPlanner?: { winningPlan?: unknown } }).queryPlanner?.winningPlan ?? explained);
  return {
    indexes: [...new Set([...plan.matchAll(/"indexName":"([^"]+)"/g)].map((m) => m[1]!))],
    sorted: plan.includes('"stage":"SORT"'),
    collscan: plan.includes('COLLSCAN'),
    keys: Math.max(0, ...[...text.matchAll(/"totalKeysExamined":(\d+)/g)].map((m) => Number(m[1]))),
  };
}
