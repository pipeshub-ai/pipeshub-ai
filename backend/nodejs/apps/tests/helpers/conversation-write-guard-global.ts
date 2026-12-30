/**
 * Loaded via .mocharc.yaml `require` (and by the real-store test commands): the runtime half of the conversation
 * write-seam architecture test (`tests/libs/repositories/conversation-write-seam.test.ts`).
 *
 * Every MongoDB write to a conversation collection is checked where it is made: a model's statics, a query's write
 * methods, a document's `save`, a model's `collection`, the driver's collections (raw `db.collection(...)`), an
 * aggregation `$merge`/`$out`, and a model handed to the transaction write batcher. The module that made the call (the
 * first source frame of the stack, past mongoose, the driver and the generic write helpers) must be the conversation
 * repository (`libs/repositories/conversation/`) or a listed writer (`support/conversation-stores.ts`). Test code may
 * write directly. Anything else throws, so the write never lands, and fails the run when the tests are done (a
 * caller's own `catch` cannot hide it). This catches, in any module's tests, a bypass the static analysis misses.
 */
import Module from 'node:module';
import path from 'node:path';
import mongoose from 'mongoose';
import {
  CONVERSATION_COLLECTIONS,
  CONVERSATION_MODEL_NAMES,
  PASS_THROUGH_HELPERS,
  inSeam,
  WRITE_BATCHER,
  WRITERS_OUTSIDE_THE_SEAM,
} from '../libs/repositories/support/conversation-stores';

const SRC = `${path.join(__dirname, '..', '..', 'src')}${path.sep}`;
const TESTS = `${path.join(__dirname, '..')}${path.sep}`;
const MODELS = new Set<string>(CONVERSATION_MODEL_NAMES);
const COLLECTIONS = new Set(CONVERSATION_COLLECTIONS.map((c) => c.toLowerCase()));

export class ConversationWriteBypassError extends Error {}

const violations: string[] = [];

type Frame = { kind: 'source'; path: string } | { kind: 'test' } | { kind: 'library' } | { kind: 'batcher' };

/** The frames of a stack that matter, in order: library, source (relative to `src/`) and test code. */
export const framesOf = (stack: string): Frame[] =>
  stack
    .split('\n')
    .slice(1)
    .flatMap((line): Frame[] => {
      const file = /\(([^()]+?):\d+:\d+\)\s*$/.exec(line)?.[1] ?? /at (?:async )?([^\s()]+?):\d+:\d+\s*$/.exec(line)?.[1];
      if (file === undefined || file === __filename) return [];
      if (file.includes(`${path.sep}node_modules${path.sep}`) || file.startsWith('node:')) return [{ kind: 'library' }];
      if (file.startsWith(SRC)) {
        const relative = file.slice(SRC.length).split(path.sep).join('/');
        if ((PASS_THROUGH_HELPERS as readonly string[]).includes(relative)) return [];
        return relative === WRITE_BATCHER ? [{ kind: 'batcher' }] : [{ kind: 'source', path: relative }];
      }
      return file.startsWith(TESTS) ? [{ kind: 'test' }] : [];
    });

/**
 * Who made a write, judged from its stack: `null` when the call came from inside mongoose or the driver, or from the
 * write batcher (each was judged where it entered or was queued), or from test code; else the source module that made it.
 */
export const callerOf = (stack: string): string | null => {
  const first = framesOf(stack)[0];
  return first?.kind === 'source' ? first.path : null;
};

export const mayWrite = (module: string): boolean =>
  inSeam(module) || WRITERS_OUTSIDE_THE_SEAM[module] !== undefined;

/** Checks one conversation write; throws (and records) when its module may not write conversations. */
export const checkConversationWrite = (operation: string, stack = captureStack()): void => {
  const caller = callerOf(stack);
  if (caller === null || mayWrite(caller)) return;
  const message = `${caller} wrote conversations past ConversationRepository (${operation})`;
  violations.push(message);
  throw new ConversationWriteBypassError(message);
};

/** The violations recorded so far, removed: for the guard's own tests, whose bypasses are deliberate. */
export const takeViolations = (): string[] => violations.splice(0);

/** Fails, leaving them recorded for the run, when violations are pending: a test that takes them must not hide others. */
export const assertNoPendingViolations = (): void => {
  if (violations.length > 0)
    throw new Error(`Conversation writes past ConversationRepository recorded before this suite:\n  ${[...new Set(violations)].join('\n  ')}`);
};

const captureStack = (): string => {
  const limit = Error.stackTraceLimit;
  Error.stackTraceLimit = 200;
  const stack = new Error().stack ?? '';
  Error.stackTraceLimit = limit;
  return stack;
};

const pipelineTargets = (pipeline: unknown): string[] =>
  (Array.isArray(pipeline) ? pipeline : []).flatMap((stage: unknown) => {
    if (stage === null || typeof stage !== 'object') return [];
    return ['$merge', '$out'].flatMap((key) => {
      // A collection name, or `{ db, coll }`: `$out`'s value, or `$merge`'s `into`.
      const targetOf = (value: unknown): unknown =>
        typeof value === 'string' ? value : (value as { coll?: unknown } | null | undefined)?.coll;
      const body = (stage as Record<string, unknown>)[key];
      const target = targetOf(key === '$merge' && typeof body === 'object' && body !== null && 'into' in body ? (body as { into: unknown }).into : body);
      return typeof target === 'string' ? [target] : [];
    });
  });
const writesConversations = (pipeline: unknown): boolean =>
  pipelineTargets(pipeline).some((c) => COLLECTIONS.has(c.toLowerCase()));

type Fn = (this: unknown, ...args: unknown[]) => unknown;
const wrap = (owner: object, name: string, applies: (self: unknown, args: unknown[]) => string | null): void => {
  const original = (owner as Record<string, unknown>)[name];
  if (typeof original !== 'function') return;
  const guarded = function guarded(this: unknown, ...args: unknown[]): unknown {
    const operation = applies(this, args);
    if (operation !== null) checkConversationWrite(operation);
    return (original as Fn).apply(this, args);
  };
  // A bound write runs later, when the module that bound it is off the stack: it is judged where it is bound.
  Object.defineProperty(guarded, 'bind', {
    value(this: Fn, self: unknown, ...bound: unknown[]): Fn {
      const operation = applies(self, bound);
      if (operation !== null) checkConversationWrite(operation);
      return Function.prototype.bind.call(this, self, ...bound) as Fn;
    },
  });
  (owner as Record<string, unknown>)[name] = guarded;
};

const modelNameOf = (self: unknown): string | undefined => (self as { modelName?: string } | undefined)?.modelName;
const collectionNameOf = (self: unknown): string => {
  const named = self as { collectionName?: unknown; name?: unknown } | undefined;
  const value = named?.collectionName ?? named?.name;
  return typeof value === 'string' ? value : '';
};

// Model statics, inherited by every model.
for (const name of [
  'create',
  'insertOne',
  'insertMany',
  'updateOne',
  'updateMany',
  'replaceOne',
  'findOneAndUpdate',
  'findByIdAndUpdate',
  'findOneAndReplace',
  'findOneAndDelete',
  'findByIdAndDelete',
  'deleteOne',
  'deleteMany',
  'bulkWrite',
  'bulkSave',
]) {
  wrap(mongoose.Model, name, (self) => (MODELS.has(modelNameOf(self) ?? '') ? `${String(modelNameOf(self))}.${name}` : null));
}
wrap(mongoose.Model, 'aggregate', (self, args) => (writesConversations(args[0]) ? `${String(modelNameOf(self))}.aggregate into a conversation collection` : null));
// Documents.
// `$save` keeps the original `save` (what `insertOne` calls), so it is wrapped on its own.
for (const name of ['save', '$save', 'deleteOne', 'updateOne', 'replaceOne']) {
  wrap(mongoose.Model.prototype, name, (self) => {
    const model = modelNameOf((self as { constructor?: unknown }).constructor);
    return MODELS.has(model ?? '') ? `${String(model)} document.${name}` : null;
  });
}
// Query chains (`Model.find(...).updateMany(...)`).
for (const name of ['updateOne', 'updateMany', 'replaceOne', 'deleteOne', 'deleteMany', 'findOneAndUpdate', 'findOneAndReplace', 'findOneAndDelete', 'findByIdAndUpdate']) {
  wrap(mongoose.Query.prototype, name, (self) => {
    const model = modelNameOf((self as { model?: unknown }).model);
    return MODELS.has(model ?? '') ? `${String(model)} query.${name}` : null;
  });
}
// The bulk-operation builders are judged where they are made: their `execute` sends without any of these.
const COLLECTION_WRITES = ['insertOne', 'insertMany', 'updateOne', 'updateMany', 'replaceOne', 'deleteOne', 'deleteMany', 'findOneAndUpdate', 'findOneAndReplace', 'findOneAndDelete', 'bulkWrite', 'initializeOrderedBulkOp', 'initializeUnorderedBulkOp', 'drop', 'rename'];
const guardCollections = (prototype: object, layer: string): void => {
  for (const name of COLLECTION_WRITES) {
    wrap(prototype, name, (self, args) =>
      COLLECTIONS.has(collectionNameOf(self).toLowerCase()) ||
      // a rename writes its destination too
      (name === 'rename' && typeof args[0] === 'string' && COLLECTIONS.has(args[0].toLowerCase()))
        ? `${layer} ${collectionNameOf(self)}.${name}`
        : null,
    );
  }
  wrap(prototype, 'aggregate', (self, args) => (writesConversations(args[0]) ? `${layer} ${collectionNameOf(self)}.aggregate into a conversation collection` : null));
};
// A model's `collection` (mongoose's driver wrapper) and the driver's own collections.
guardCollections(
  (require('mongoose/lib/drivers/node-mongodb-native/collection') as { prototype: object }).prototype,
  'model collection',
);
const driver = require(require.resolve('mongodb', { paths: [require.resolve('mongoose')] })) as {
  Collection: { prototype: object };
  Db: { prototype: object };
  MongoClient: { prototype: object };
};
guardCollections(driver.Collection.prototype, 'collection');
wrap(driver.Db.prototype, 'aggregate', (_self, args) => (writesConversations(args[0]) ? 'db.aggregate into a conversation collection' : null));

const isConversationCollection = (name: unknown): boolean =>
  typeof name === 'string' && COLLECTIONS.has(name.slice(name.indexOf('.') + 1).toLowerCase());

// The client-level bulk write (what the fenced batcher sends): each model names its `<db>.<collection>` namespace.
wrap(driver.MongoClient.prototype, 'bulkWrite', (_self, args) => {
  const models = Array.isArray(args[0]) ? (args[0] as Array<{ namespace?: unknown }>) : [];
  const hit = models.find((m) => isConversationCollection(m?.namespace));
  return hit === undefined ? null : `client bulkWrite to ${String(hit.namespace)}`;
});
// Driver commands that name the collection they write.
const COMMAND_WRITES = ['insert', 'update', 'delete', 'findAndModify', 'findandmodify', 'drop', 'renameCollection'];
wrap(driver.Db.prototype, 'command', (_self, args) => {
  const command = (args[0] ?? {}) as Record<string, unknown>;
  const key = COMMAND_WRITES.find((k) => isConversationCollection(command[k]));
  if (key !== undefined) return `db.command ${key} ${String(command[key])}`;
  if ('renameCollection' in command && isConversationCollection(command['to'])) return `db.command renameCollection to ${String(command['to'])}`;
  return 'aggregate' in command && writesConversations(command['pipeline']) ? 'db.command aggregate into a conversation collection' : null;
});
wrap(driver.Db.prototype, 'dropCollection', (_self, args) => (isConversationCollection(args[0]) ? `dropCollection ${String(args[0])}` : null));
wrap(driver.Db.prototype, 'renameCollection', (_self, args) =>
  isConversationCollection(args[0]) || isConversationCollection(args[1]) ? `renameCollection ${String(args[0])}` : null,
);
// An aggregation built step by step: judged when the writing stage is added, where the caller adds it.
const aggregate = (mongoose as unknown as { Aggregate: { prototype: object } }).Aggregate.prototype;
// `append` takes its stages as arguments or as one array of them.
wrap(aggregate, 'append', (_self, args) => (writesConversations(args.flat()) ? 'aggregate.append into a conversation collection' : null));
wrap(aggregate, 'out', (_self, args) => (isConversationCollection(args[0]) ? `aggregate.out ${String(args[0])}` : null));

// The transaction write batcher queues a model's writes and sends them later: judge them where they are queued.
const BATCHER = path.join(SRC, ...WRITE_BATCHER.split('/'));
const guardBatcher = (exports: Record<string, unknown>): void => {
  const batcher = exports['TransactionWrites'] as { prototype?: object } | undefined;
  const queued = (_self: unknown, args: unknown[]): string | null =>
    MODELS.has(modelNameOf(args[1]) ?? '') ? `${String(modelNameOf(args[1]))} through the transaction write batcher` : null;
  if (batcher?.prototype) {
    for (const name of ['insert', 'update']) wrap(batcher.prototype, name, queued);
    // A raw document for a collection named by the caller.
    wrap(batcher.prototype, 'insertRaw', (_self, args) =>
      isConversationCollection(args[1]) ? `raw insert into ${String(args[1])} through the transaction write batcher` : null,
    );
  }
  if (typeof exports['createInTransaction'] === 'function') wrap(exports, 'createInTransaction', queued);
};
const load = (Module as unknown as { _load: (request: string, parent: unknown, isMain: boolean) => unknown })._load;
(Module as unknown as { _load: typeof load })._load = function guardedLoad(request, parent, isMain) {
  const exported = load.call(this, request, parent, isMain) as Record<string, unknown>;
  if (!request.includes('transaction-writes')) return exported;
  const filename = (() => {
    try {
      return (Module as unknown as { _resolveFilename: (r: string, p: unknown) => string })._resolveFilename(request, parent);
    } catch {
      return '';
    }
  })();
  if (filename === BATCHER && exported && !(exported as { __conversationGuard?: true }).__conversationGuard) {
    guardBatcher(exported);
    Object.defineProperty(exported, '__conversationGuard', { value: true });
  }
  return exported;
};

export const mochaHooks = {
  afterAll(): void {
    if (violations.length === 0) return;
    throw new Error(
      'Conversation writes past ConversationRepository (write through the repository, or list the module in ' +
        `tests/libs/repositories/support/conversation-stores.ts with why):\n  ${[...new Set(violations.splice(0))].join('\n  ')}`,
    );
  },
};
