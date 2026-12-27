import { expect } from 'chai';
import path from 'node:path';
import vm from 'node:vm';
import { ChatSession } from '../../src/modules/enterprise_search/schema/chat.session.schema';
import { transactionWrites } from '../../src/libs/repositories/agent-harness/transaction-writes/mongo';
import {
  callerOf,
  assertNoPendingViolations,
  checkConversationWrite,
  ConversationWriteBypassError,
  takeViolations,
} from './conversation-write-guard-global';

const SRC = path.join(__dirname, '..', '..', 'src');
const TESTS = path.join(__dirname, '..');
const frame = (file: string, fn = 'f'): string => `    at ${fn} (${file}:10:5)`;
const stackOf = (...frames: string[]): string => ['Error', ...frames].join('\n');

/** A function whose frames sit in `file` under src/, as a module there would. */
const asModule = (file: string, body: string, ...args: unknown[]): unknown =>
  (vm.runInThisContext(`(function bypass(a, b) { return ${body}; })`, { filename: path.join(SRC, file) }) as (...a: unknown[]) => unknown)(...args);

describe('conversation write guard', () => {
  // A violation an earlier test recorded (and caught) is not this suite's to take: it fails the run here, and stays.
  before(() => assertNoPendingViolations());
  afterEach(() => takeViolations());

  it("a violation still pending from an earlier test is reported, not taken", () => {
    expect(() => checkConversationWrite('op', stackOf(frame(path.join(SRC, 'modules', 'x', 'y.ts'))))).to.throw(ConversationWriteBypassError);
    expect(() => assertNoPendingViolations()).to.throw(/modules\/x\/y\.ts/);
    expect(takeViolations(), 'still recorded for the run').to.have.length(1);
  });

  describe('who made a write', () => {
    it('a module under src/ that is neither the repository nor listed', () => {
      expect(callerOf(stackOf(frame(path.join(SRC, 'modules', 'x', 'y.ts'))))).to.equal('modules/x/y.ts');
    });
    it('past mongoose and the generic write helpers, to the module that called them', () => {
      const stack = stackOf(
        frame(path.join(SRC, 'libs', 'repositories', 'fence.ts')),
        frame(path.join(SRC, 'modules', 'x', 'y.ts'), 'async caller'),
      );
      expect(callerOf(stack)).to.equal('modules/x/y.ts');
    });
    it('nobody to judge when the call came from inside mongoose (judged where it entered) or from test code', () => {
      expect(callerOf(stackOf(frame('/x/node_modules/mongoose/lib/query.js'), frame(path.join(SRC, 'modules', 'x', 'y.ts'))))).to.equal(null);
      expect(callerOf(stackOf(frame(path.join(TESTS, 'x.test.ts'))))).to.equal(null);
    });
    it("the batcher's own send was judged where each write was queued; a module calling the fence itself is judged", () => {
      const fence = frame(path.join(SRC, 'libs', 'repositories', 'fence.ts'));
      const batcher = frame(path.join(SRC, 'libs', 'repositories', 'agent-harness', 'transaction-writes', 'mongo.ts'));
      expect(callerOf(stackOf(fence, batcher, frame(path.join(SRC, 'modules', 'x', 'commit.ts'))))).to.equal(null);
      expect(callerOf(stackOf(fence, frame(path.join(SRC, 'modules', 'x', 'y.ts'))))).to.equal('modules/x/y.ts');
    });
    it('the repository and listed writers may write; others are refused and recorded', () => {
      expect(() => checkConversationWrite('op', stackOf(frame(path.join(SRC, 'libs', 'repositories', 'conversation', 'mongo.ts'))))).to.not.throw();
      expect(() => checkConversationWrite('op', stackOf(frame(path.join(SRC, 'libs', 'repositories', 'org-erase', 'mongo.ts'))))).to.not.throw();
      expect(() => checkConversationWrite('op', stackOf(frame(path.join(SRC, 'modules', 'x', 'y.ts'))))).to.throw(ConversationWriteBypassError);
      expect(takeViolations()).to.have.length(1);
    });
  });

  describe('a module past the repository is stopped before its write is sent (negative controls)', () => {
    const SNEAK = path.join('modules', 'sneak', 'bypass.ts');
    const refused = (fn: () => unknown): void => {
      expect(fn).to.throw(ConversationWriteBypassError, 'modules/sneak/bypass.ts');
      expect(takeViolations()).to.have.length(1);
    };
    it('a model static', () => refused(() => asModule(SNEAK, 'a.updateOne({}, {})', ChatSession)));
    it('a query chain', () => refused(() => asModule(SNEAK, 'a.find({}).updateMany({}, {})', ChatSession)));
    it("a document's save", () => refused(() => asModule(SNEAK, 'new a({}).save()', ChatSession)));
    it('a write method bound now and called later, when the module that bound it is off the stack', () =>
      refused(() => asModule(SNEAK, 'Promise.resolve().then(a.deleteMany.bind(a, {}))', ChatSession)));
    it('insertOne, and the $save alias insertOne calls', () => {
      refused(() => asModule(SNEAK, 'a.insertOne({})', ChatSession));
      refused(() => asModule(SNEAK, 'new a({}).$save()', ChatSession));
    });
    it("a bulk-operation builder on a conversation collection (its execute calls no other wrapper)", () => {
      refused(() => asModule(SNEAK, 'a.collection.initializeOrderedBulkOp()', ChatSession));
      refused(() => asModule(SNEAK, 'a.collection.initializeUnorderedBulkOp()', ChatSession));
    });
    it("a model's collection", () => refused(() => asModule(SNEAK, 'a.collection.updateOne({}, {})', ChatSession)));
    it('an aggregation into a conversation collection', () =>
      refused(() => asModule(SNEAK, "a.aggregate([{ $merge: { into: 'chatSessions' } }])", ChatSession)));
    it('a model handed to the transaction write batcher', () =>
      refused(() => asModule(SNEAK, 'b.insert(null, a, [], () => Promise.resolve())', ChatSession, transactionWrites)));
    const driver = require(require.resolve('mongodb', { paths: [require.resolve('mongoose')] })) as {
      MongoClient: { prototype: object };
      Db: { prototype: object };
    };
    const client = Object.create(driver.MongoClient.prototype) as object;
    const db = Object.create(driver.Db.prototype) as object;
    it("a client-level bulk write naming a conversation collection's namespace (what the fenced batcher sends)", () =>
      refused(() => asModule(SNEAK, "a.bulkWrite([{ namespace: 'pipeshub.chatSessions', name: 'deleteMany', filter: {} }])", client)));
    it('a driver command on a conversation collection', () =>
      refused(() => asModule(SNEAK, "a.command({ delete: 'chatSessionMessages', deletes: [{ q: {}, limit: 0 }] })", db)));
    it('dropping a conversation collection', () => refused(() => asModule(SNEAK, "a.dropCollection('chatSessions')", db)));
    it('renaming a conversation collection', () => refused(() => asModule(SNEAK, "a.renameCollection('chatSessions', 'x')", db)));
    it("an aggregation builder's append or out into a conversation collection", () => {
      refused(() => asModule(SNEAK, "a.aggregate([]).append({ $merge: { into: 'chatSessions' } })", ChatSession));
      refused(() => asModule(SNEAK, "a.aggregate([]).append({ $out: 'citations' })", ChatSession));
      refused(() => asModule(SNEAK, "a.aggregate().out('chatSessions')", ChatSession));
      refused(() => asModule(SNEAK, "a.aggregate([]).append([{ $merge: { into: 'chatSessions' } }])", ChatSession));
    });
    it('an aggregation into a conversation collection named with its database', () => {
      refused(() => asModule(SNEAK, "a.aggregate([{ $merge: { into: { db: 'pipeshub', coll: 'chatSessionMessages' } } }])", ChatSession));
      refused(() => asModule(SNEAK, "a.aggregate([]).append({ $merge: { into: { db: 'pipeshub', coll: 'citations' } } })", ChatSession));
      refused(() => asModule(SNEAK, "a.aggregate([{ $out: { db: 'pipeshub', coll: 'chatSessions' } }])", ChatSession));
      // Another collection's merge passes through.
      expect(() => asModule(SNEAK, "a.aggregate([{ $merge: { into: { db: 'pipeshub', coll: 'reports' } } }])", ChatSession)).to.not.throw();
      expect(takeViolations()).to.deep.equal([]);
    });
    it('renaming another collection into a conversation collection', () => {
      refused(() => asModule(SNEAK, "a.db.collection('staging').rename('chatSessions')", ChatSession));
      refused(() => asModule(SNEAK, "a.command({ renameCollection: 'pipeshub.staging', to: 'pipeshub.chatSessions' })", db));
    });
    it('a raw document handed to the transaction write batcher for a conversation collection', () => {
      const name = ['chatSession', 'Messages'].join('');
      refused(() => asModule(SNEAK, 'b.insertRaw(null, a, {}, () => Promise.resolve())', name, transactionWrites));
      // Another collection's raw insert passes through.
      expect(() => asModule(SNEAK, "b.insertRaw(null, 'auditPending', {}, () => Promise.resolve())", undefined, transactionWrites)).to.not.throw();
      expect(takeViolations()).to.deep.equal([]);
    });
    it('a raw driver collection', () => {
      const driver = require(require.resolve('mongodb', { paths: [require.resolve('mongoose')] })) as { Collection: { prototype: object } };
      const raw = Object.create(driver.Collection.prototype, { collectionName: { value: 'chatsessionmessages' } }) as object;
      refused(() => asModule(SNEAK, 'a.deleteMany({})', raw));
    });
  });
});
