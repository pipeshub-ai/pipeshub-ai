import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import { ChatSession } from '../../../src/modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import Citation from '../../../src/modules/enterprise_search/schema/citation.schema';
import { ChatAnswerClosure } from '../../../src/modules/enterprise_search/schema/chat.answer.closure.schema';
import { Conversation } from '../../../src/modules/enterprise_search/schema/conversation.schema';
import { AgentConversation } from '../../../src/modules/enterprise_search/schema/agent.conversation.schema';
import { spawnSync } from 'child_process';
import type { FileFindings } from './support/conversation-write-analysis';
import { dutyProblems, functionsOf, outsideRowProblems } from './support/conversation-change-duties';
import {
  SEAM_WRITE_DUTIES,
  type SeamWriteDuty,
  CONVERSATION_COLLECTIONS,
  CONVERSATION_MODEL_NAMES,
  MESSAGE_ROWS,
  READERS_OUTSIDE_THE_SEAM,
  SEAM,
  inSeam,
  WRITERS_OUTSIDE_THE_SEAM,
  Writer,
} from './support/conversation-stores';

/**
 * The conversation repository is the one write seam of conversations.
 *
 * Whatever is derived from conversations later (change rows, part versions) is only as complete as the set of writers
 * that go through `ConversationRepository`. Its implementations live in `libs/repositories/conversation/`. Every other
 * module that writes the conversation collections (MongoDB) or tables (PostgreSQL) is listed in
 * `support/conversation-stores.ts` with why, and so is every module that only reads them; both lists may only shrink.
 * The analysis uses the TypeScript compiler and its type checker (`support/conversation-write-analysis.ts`), so an
 * alias, a namespace import, a loop over models or a query chain is seen as what it is. The runtime half is
 * `tests/helpers/conversation-write-guard-global.ts`, installed for every test run.
 */

const APPS = join(__dirname, '..', '..', '..');
const SRC = join(APPS, 'src');
const FIX = join(SRC, '__seam_fixtures__');
const S = "'../modules/enterprise_search/schema/chat.session.schema'";
const M = "'../modules/enterprise_search/schema/chat.session.message.schema'";
const C = "'../modules/enterprise_search/schema/citation.schema'";
const LEGACY = "'../modules/enterprise_search/schema/conversation.schema'";
const AGENT = "'../modules/enterprise_search/schema/agent.conversation.schema'";

/** Ways a module could write conversations past the repository: each must be found as a write. */
const BYPASSES: Record<string, string> = {
  b01_named_import: `import { ChatSession } from ${S};\nChatSession.updateOne({}, {});`,
  b02_alias_import: `import { ChatSessionMessage as R } from ${M};\nR.deleteMany({});`,
  b03_namespace_import: `import * as NS from ${S};\nNS.ChatSession.updateOne({}, {});`,
  b04_require: `const { ChatSession } = require(${S});\nChatSession.updateOne({}, {});`,
  b05_import_equals: `import CS = require(${S});\nCS.ChatSession.updateOne({}, {});`,
  b06_dynamic_import: `export const f = async () => {\n  const { ChatSession } = await import(${S});\n  await ChatSession.updateOne({}, {});\n};`,
  b07_local_alias: `import { ChatSession } from ${S};\nconst X = ChatSession;\nX.updateOne({}, {});`,
  b08_model_by_name: `import mongoose from 'mongoose';\nmongoose.model('ChatSession').updateOne({}, {});`,
  b09_models_by_name: `import mongoose from 'mongoose';\nmongoose.models.ChatSession!.deleteMany({});`,
  b10_connection_collection: `import mongoose from 'mongoose';\nmongoose.connection.collection('chatSessions').updateOne({}, {});`,
  b11_collection_from_constants: `declare const db: { collection(n: string): { updateOne(a: object, b: object): void } };\nconst name = 'chat' + 'Sessions';\ndb.collection(name).updateOne({}, {});`,
  b12_model_collection: `import { ChatSession } from ${S};\nChatSession.collection.updateOne({}, {});`,
  b13_document_save: `import { ChatSession } from ${S};\nexport const f = async (id: string) => {\n  const d = await ChatSession.findById(id);\n  d!.title = 'x';\n  await d!.save();\n};`,
  b14_bulk_save: `import { ChatSession } from ${S};\nexport const f = (docs: never[]) => ChatSession.bulkSave(docs);`,
  b15_query_chain: `import { ChatSession } from ${S};\nexport const f = () => ChatSession.find({}).updateMany({}, { $set: { title: '' } });`,
  b16_aggregate_merge: `import { ChatSessionMessage } from ${M};\nexport const f = () => ChatSessionMessage.aggregate([{ $merge: { into: 'chatSessionMessages' } }]);`,
  b17_sql_lowercase: `export const q = 'update conversation.chat_messages set content = $1';`,
  b18_sql_quoted: `export const q = 'UPDATE "conversation"."chat_messages" SET content = $1';`,
  b19_sql_template_table: "export const q = `DELETE FROM conversation.${'chat_messages'} WHERE id = $1`;",
  b20_sql_unqualified: `export const q = 'DELETE FROM chat_messages WHERE id = $1';`,
  b21_sql_upsert: `export const q = 'INSERT INTO conversation.chat_sessions (id) VALUES ($1) ON CONFLICT DO NOTHING';`,
  b22_sql_multiline: "export const q = `UPDATE\n  conversation.chat_messages\n  SET content = $1`;",
  b23_legacy_collection_raw: `declare const db: { collection(n: string): { deleteMany(a: object): void } };\ndb.collection('agentconversations').deleteMany({});`,
  b24_split_lines: `import { ChatSession } from ${S};\nChatSession\n  .updateOne({}, {});`,
  b25_find_by_id_and_update: `import { ChatSession } from ${S};\nChatSession.findByIdAndUpdate('id', {});`,
  b26_where_update: `import { ChatSession } from ${S};\nChatSession.where({ _id: 'id' }).updateOne({ title: '' });`,
  b27_barrel: `import { ChatSession } from './barrel';\nChatSession.updateOne({}, {});`,
  b28_default_and_type_import: `import Citation, { type ICitation } from ${C};\nexport type T = ICitation;\nCitation.deleteMany({});`,
  b29_sql_merge: `export const q = 'MERGE INTO conversation.chat_messages m USING x ON true WHEN MATCHED THEN DELETE';`,
  b30_sql_with_update: `export const q = 'WITH x AS (SELECT 1) UPDATE conversation.chat_sessions SET title = $1';`,
  b31_loop_over_models: `import { Conversation } from ${LEGACY};\nimport { AgentConversation } from ${AGENT};\nexport const f = async () => {\n  for (const Model of [Conversation, AgentConversation]) await Model.collection.updateOne({}, {});\n};`,
  b32_model_to_batching_helper: `import { ChatSessionMessage } from ${M};\ndeclare const transactionWrites: { insert(tx: unknown, m: unknown, d: unknown[]): void };\ntransactionWrites.insert(null, ChatSessionMessage, []);`,
  b34_sql_two_writes: `export const q = 'WITH c AS (DELETE FROM conversation.citations RETURNING id) DELETE FROM conversation.chat_messages WHERE id = $1';`,
  b33_sql_concatenated: `export const q = 'DELETE FROM ' + 'conversation.citations WHERE id = $1';`,
  b34_raw_collection_variable: `declare const db: { collection(n: string): { insertOne(a: object): void } };\nconst rows = db.collection('chatSessionMessages');\nrows.insertOne({});`,
  b35_aggregate_out: `declare const db: { collection(n: string): { aggregate(p: object[]): void } };\ndb.collection('other').aggregate([{ $out: 'citations' }]);`,
  b42_sql_do_block: "export const q = 'DO $$ BEGIN DELETE FROM conversation.chat_messages WHERE id = 1; END $$';",
  b43_sql_do_language_tagged: "export const q = 'DO LANGUAGE plpgsql $body$ BEGIN UPDATE conversation.chat_sessions SET title = 1; END $body$';",
  b38_sql_truncate_list: `export const q = 'TRUNCATE unrelated_table, conversation.chat_messages';`,
  b39_sql_after_dollar_quote: "export const q = 'SELECT $$\\'$$; DELETE FROM conversation.chat_messages WHERE id = $1';",
  b40_quoted_destructured_key: `import { ChatSession } from ${S};\nconst { 'updateOne': mutate } = ChatSession;\nmutate.call(ChatSession, {}, {});`,
  b41_quoted_merge_into: `import { ChatSessionMessage } from ${M};\nChatSessionMessage.aggregate([{ $merge: { 'into': { 'coll': 'chatSessionMessages' } } }]);`,
  b36_sql_update_quoted_alias: `export const q = 'UPDATE conversation.chat_messages AS "m" SET content = $1';`,
  b37_sql_concatenated_value: `export const f = (pool: { query(q: string): void }, value: string) => pool.query('UPDATE conversation.chat_messages SET content = ' + value);`,
  // Calls by element access, bound or destructured methods, aggregation builders, driver commands, namespaces.
  w01_any_cast: `import { ChatSession } from ${S};\n(ChatSession as any).updateOne({}, {});`,
  w02_element_access: `import { ChatSession } from ${S};\nChatSession['updateOne']({}, {});`,
  w03_destructured_method: `import { ChatSession } from ${S};\nconst { updateOne } = ChatSession;\nupdateOne.call(ChatSession, {}, {});`,
  w04_reflect_apply: `import { ChatSession } from ${S};\nReflect.apply(ChatSession.updateOne, ChatSession, [{}, {}]);`,
  w05_bound_method: `import { ChatSession } from ${S};\nexport const f = (ids: string[]) => Promise.all(ids.map(ChatSession.deleteOne.bind(ChatSession)));`,
  w08_aggregate_builder_out: `import { ChatSession } from ${S};\nexport const f = () => ChatSession.aggregate().out('chatSessions');`,
  w09_aggregate_append_merge: `import { ChatSession } from ${S};\nexport const f = () => ChatSession.aggregate([]).append({ $merge: 'chatSessions' });`,
  w10_db_command: `import mongoose from 'mongoose';\nexport const f = () => mongoose.connection.db!.command({ delete: 'chatSessionMessages', deletes: [{ q: {}, limit: 0 }] });`,
  w11_bulk_op: `import { ChatSession } from ${S};\nexport const f = () => { const b = ChatSession.collection.initializeOrderedBulkOp(); b.find({}).deleteOne(); return b.execute(); };`,
  w12_client_bulkwrite: `import mongoose from 'mongoose';\nexport const f = () => mongoose.connection.getClient().bulkWrite([{ namespace: 'db.chatSessions', name: 'deleteMany', filter: {} }] as never);`,
  w13_drop_collection: `import mongoose from 'mongoose';\nexport const f = () => mongoose.connection.db!.dropCollection('chatSessions');`,
  w14_sql_inline_comment: `export const q = 'UPDATE /* x */ conversation.chat_messages SET content = $1';`,
  w15_sql_table_from_const_object: "const T = { m: 'conversation.chat_messages' } as const;\nexport const q = `DELETE FROM ${T.m} WHERE id = $1`;",
  w17_hydrate_save: `import { ChatSession } from ${S};\nexport const f = () => ChatSession.hydrate({ _id: 'x' }).save();`,
  w18_then_doc_delete: `import { ChatSession } from ${S};\nexport const f = (id: string) => ChatSession.findById(id).then((d) => d?.deleteOne());`,
  w19_collection_template: `import mongoose from 'mongoose';\nexport const f = () => mongoose.connection.collection(\`chat\${'Session'}Messages\`).deleteMany({});`,
  w20_pg_query_config: `declare const k: { query(c: { text: string }): void };\nk.query({ text: 'update conversation.chat_messages set content = $1' });`,
  w21_insertOne_static: `import { ChatSessionMessage } from ${M};\nexport const f = () => (ChatSessionMessage as unknown as { insertOne(d: object): unknown }).insertOne({});`,
  w22_model_from_connection_models: `import mongoose from 'mongoose';\nexport const f = () => mongoose.connection.models['ChatSession']!.deleteMany({});`,
  w23_model_name_variable: `import mongoose from 'mongoose';\nconst n = 'Chat' + 'Session';\nexport const f = () => mongoose.model(n).deleteMany({});`,
  w24_db_model_by_name: `import mongoose from 'mongoose';\nexport const f = () => mongoose.connection.model('ChatSessionMessage').deleteMany({});`,
  w25_rename_collection: `import mongoose from 'mongoose';\nexport const f = () => mongoose.connection.db!.renameCollection('chatSessions', 'x');`,
  w26_string_concat_sql_var: `const t = 'chat_messages';\nexport const q = 'DELETE FROM conversation.' + t;`,
  w28_sql_comment_marker_in_literal: `export const q = "WITH x AS (SELECT '--' AS marker) UPDATE conversation.chat_messages SET content = $1";`,
  w29_sql_block_marker_in_literal: `export const q = "WITH x AS (SELECT '/*' AS a) UPDATE conversation.chat_messages SET content = '*/'";`,
  w30_sql_apostrophe_in_quoted_identifier: `export const q = 'WITH x AS (SELECT 1 AS "owner\\'s") UPDATE conversation.chat_messages SET content = $1';`,
  w31_sql_doubled_quote_in_identifier: `export const q = 'WITH x AS (SELECT 1 AS "a""b") UPDATE "conversation"."chat_messages" SET content = $1';`,
  w27_fenced_client_bulkwrite: `declare const fencedClientBulkWrite: (c: unknown, db: string, ops: object[]) => Promise<unknown>;\nexport const f = () => fencedClientBulkWrite(null, 'pipeshub', [{ namespace: 'pipeshub.chatSessionMessages', name: 'insertOne', document: {} }]);`,
};

/**
 * Writes no static analysis can see: the model handed through a helper typed \`Model<any>\` or a structural type, an SQL
 * table from a parameter. A new module doing one still reaches a conversation model, collection or table, so it is
 * flagged as an unlisted reader; the runtime guard catches the MongoDB ones.
 */
const REFERENCES_ONLY: Record<string, string> = {
  r01_model_any_helper: `import type { Model } from 'mongoose';\nimport { ChatSession } from ${S};\nconst wipe = (m: Model<any>) => m.deleteMany({});\nwipe(ChatSession);`,
  r02_structural_helper: `import { ChatSession } from ${S};\nconst go = (m: { deleteMany(q: object): unknown }) => m.deleteMany({});\ngo(ChatSession);`,
  r03_collection_name_only: `export const name = 'chatSessionMessages';`,
  r04_namespace_only: `export const ns = (db: string) => \`\${db}.chatSessions\`;`,
  r05_barrel_read: `import { ChatSession } from './barrel';\nexport const f = () => ChatSession.findOne({}).lean();`,
};

/** Shapes that are not writes: reads, types, comments, other tables, a module path. */
const NOT_WRITES: Record<string, string> = {
  n01_read: `import { ChatSession } from ${S};\nexport const f = () => ChatSession.findOne({}).lean();`,
  n02_type_only: `import type { ChatSessionMessage } from ${M};\nexport type T = typeof ChatSessionMessage;`,
  n03_comment: `// ChatSession.updateOne would bypass the repository\nexport const x = 1;`,
  n04_saved_search_sql: `export const q = 'INSERT INTO conversation.semantic_searches (id) VALUES ($1)';`,
  n05_select: `export const q = 'SELECT id FROM conversation.chat_sessions WHERE org_id = $1';`,
  n06_other_model_update: `import mongoose from 'mongoose';\nmongoose.model('Org').updateOne({}, {});`,
  n07_count: `import { ChatSession } from ${S};\nexport const f = () => ChatSession.countDocuments({});`,
  n08_other_table_prefix: `export const q = 'UPDATE conversation.chat_messages_archive SET x = 1';`,
  n09_prose_message: `export const msg = 'Could not update chat_sessions for this org';`,
  n10_type_position: `import { ChatSession } from ${S};\nexport type T = ReturnType<typeof ChatSession.updateOne>;`,
  n11_other_model_batcher: `declare const transactionWrites: { insert(tx: unknown, m: unknown, d: unknown[]): void };\ndeclare const Org: unknown;\ntransactionWrites.insert(null, Org, []);`,
  n12_select_with_update_word: `export const q = "SELECT id FROM conversation.chat_messages WHERE content ILIKE '%update chat_messages%'";`,
  n13_string_naming_method: `export const s = 'ChatSession.updateOne is not allowed here';`,
  n14_query_merge: `import { ChatSession } from ${S};\nexport const f = () => ChatSession.find({}).merge({ orgId: 'o' }).lean();`,
  n15_sql_comment_only: `export const q = 'SELECT 1 -- then UPDATE conversation.chat_messages SET content = $1';`,
  n17_sql_inert_dollar_literal: "export const q = 'SELECT $$DELETE FROM conversation.chat_messages$$ AS text';",
};

const fixtures = (): Record<string, string> => ({
  [join(FIX, 'barrel.ts')]: `export { ChatSession } from ${S};`,
  [join(FIX, 'type-barrel.ts')]: `export type { ChatSession } from ${S};\nexport const helper = (): number => 1;`,
  [join(FIX, 'value-barrel.ts')]: `export { ChatSession } from ${S};\nexport const helper = (): number => 1;`,
  [join(FIX, 'r06_namespace_of_value_barrel.ts')]: `import * as b from './value-barrel';\nexport const f = () => b.helper();\nexport {};\n`,
  [join(FIX, 'n16_namespace_of_type_barrel.ts')]: `import * as b from './type-barrel';\nexport const f = () => b.helper();\nexport {};\n`,
  [join(FIX, 'ns-barrel-inner.ts')]: `export * as models from ${S};`,
  [join(FIX, 'r08_namespace_export_of_namespace_barrel.ts')]: `export * as ns from './ns-barrel-inner';\nexport {};\n`,
  [join(FIX, 'chain-type-inner.ts')]: `export type * from ${S};\nexport const helper = (): number => 1;`,
  [join(FIX, 'chain-type-middle.ts')]: `export * from './chain-type-inner';`,
  [join(FIX, 'n19_namespace_through_type_star_chain.ts')]: `export * as ns from './chain-type-middle';\nexport {};\n`,
  [join(FIX, 'chain-value-inner.ts')]: `export * from ${S};\nexport const helper = (): number => 1;`,
  [join(FIX, 'chain-value-middle.ts')]: `export * from './chain-value-inner';`,
  [join(FIX, 'r09_namespace_through_value_star_chain.ts')]: `export * as ns from './chain-value-middle';\nexport {};\n`,
  [join(FIX, 'namespace-decl-barrel.ts')]: `import { ChatSession as Model } from ${S};\nexport namespace models { export const ChatSession = Model; }`,
  [join(FIX, 'r10_namespace_of_namespace_declaration.ts')]: `export * as outer from './namespace-decl-barrel';\nexport {};\n`,
  [join(FIX, 'type-star-barrel.ts')]: `export type * from ${S};\nexport const helper = (): number => 1;`,
  [join(FIX, 'value-star-barrel.ts')]: `export * from ${S};\nexport const helper = (): number => 1;`,
  [join(FIX, 'n18_namespace_of_type_star_barrel.ts')]: `import * as b from './type-star-barrel';\nexport const f = () => b.helper();\nexport {};\n`,
  [join(FIX, 'r07_namespace_of_value_star_barrel.ts')]: `import * as b from './value-star-barrel';\nexport const f = () => b.helper();\nexport {};\n`,
  ...Object.fromEntries(
    // Each a module of its own (`export {}`), so names declared in one do not meet the others' or the DOM's globals.
    Object.entries({ ...BYPASSES, ...NOT_WRITES, ...REFERENCES_ONLY }).map(([name, text]) => [join(FIX, `${name}.ts`), `${text}\nexport {};\n`]),
  ),
});

/**
 * What the lists must say about the findings: every writer outside the seam listed as a writer, every other module
 * that reaches a conversation store listed as a reader or writer, and no entry left that no longer applies.
 */
export const listProblems = (
  found: ReadonlyMap<string, FileFindings>,
  writers: Readonly<Record<string, Writer>>,
  readers: Readonly<Record<string, string>>,
  sourceOf: (path: string) => string | undefined,
): { unlisted: string[]; stale: string[] } => {
  const unlisted: string[] = [];
  for (const [path, f] of found) {
    if (inSeam(path)) continue;
    if (f.writes.length > 0 && writers[path] === undefined) {
      unlisted.push(`${path} writes: ${f.writes.map((w) => `${String(w.line)} ${w.what}`).join('; ')}`);
    } else if (writers[path] === undefined && readers[path] === undefined) {
      unlisted.push(`${path} reaches a conversation store: ${f.references.map((r) => `${String(r.line)} ${r.what}`).join('; ')}`);
    }
  }
  const stale: string[] = [];
  for (const [path, writer] of Object.entries(writers)) {
    const f = found.get(path);
    const source = sourceOf(path);
    const keeps = writer.dynamic
      ? source !== undefined && (f !== undefined || (writer.stillWrites?.test(source) ?? false))
      : (f?.writes.length ?? 0) > 0;
    if (!keeps) stale.push(`${path} (writer)`);
  }
  for (const path of Object.keys(readers)) {
    const f = found.get(path);
    if (f === undefined || f.writes.length > 0) stale.push(`${path} (reader)`);
  }
  return { unlisted, stale };
};

const sourceOf = (path: string): string | undefined => {
  try {
    return readFileSync(join(SRC, path), 'utf8');
  } catch {
    return undefined;
  }
};

describe('conversation write seam', function () {
  // One program of the whole source tree, with the type checker: a few seconds, in a child process.
  this.timeout(300_000);
  let analysis: { of(path: string): FileFindings };
  let found = new Map<string, FileFindings>();

  before(() => {
    // In a process of its own: the program takes about 2 GB, which a worker running the whole suite cannot spare.
    const run = spawnSync(process.execPath, ['-r', 'ts-node/register', join(__dirname, 'support', 'conversation-write-analysis.cli.ts')], {
      cwd: APPS,
      input: JSON.stringify({ src: SRC, tsconfig: join(APPS, 'tsconfig.json'), extra: fixtures() }),
      // No coverage in the child: it only reads `src/`, and recording it made this take over twice as long.
      env: { ...process.env, NODE_V8_COVERAGE: '', TS_NODE_PROJECT: join(APPS, 'tsconfig.test.json'), TS_NODE_TRANSPILE_ONLY: 'true' },
      maxBuffer: 64 * 1024 * 1024,
      encoding: 'utf8',
    });
    if (run.status !== 0) throw new Error(`the write analysis failed (${String(run.status)}): ${run.stderr.slice(0, 2000)}`);
    const out = JSON.parse(run.stdout) as { all: Array<[string, FileFindings]>; files: Record<string, FileFindings> };
    analysis = {
      of: (path) => {
        const findings = out.files[path];
        if (findings === undefined) throw new Error(`${path} was not analysed`);
        return findings;
      },
    };
    found = new Map(out.all.filter(([path]) => !path.startsWith('__seam_fixtures__/')));
  });

  it('names the conversation models and collections as the models do', () => {
    const models = [ChatSession, ChatSessionMessage, Citation, ChatAnswerClosure, Conversation, AgentConversation] as Array<{
      modelName: string;
      collection: { collectionName: string };
    }>;
    expect(models.map((m) => m.modelName)).to.deep.equal([...CONVERSATION_MODEL_NAMES]);
    expect(models.map((m) => m.collection.collectionName)).to.deep.equal([...CONVERSATION_COLLECTIONS]);
  });

  describe('the analysis', () => {
    for (const name of Object.keys(BYPASSES)) {
      it(`finds the write in ${name}`, () => {
        expect(analysis.of(join(FIX, `${name}.ts`)).writes, BYPASSES[name]).to.not.be.empty;
      });
    }
    it('names every table a statement writes, not only its first', () => {
      const writes = analysis.of(join(FIX, 'b34_sql_two_writes.ts')).writes.map((w) => w.what);
      // Two findings, one per table: a single finding naming the whole statement would not say which tables it writes.
      expect(writes, writes.join('; ')).to.have.length(2);
      expect(writes.filter((w) => /citations/.test(w)), 'citations').to.have.length(1);
      expect(writes.filter((w) => MESSAGE_ROWS.test(w)), 'messages').to.have.length(1);
    });
    for (const name of Object.keys(REFERENCES_ONLY)) {
      it(`finds a reference, and so flags a new module, in ${name}`, () => {
        expect(analysis.of(join(FIX, `${name}.ts`)).references, REFERENCES_ONLY[name]).to.not.be.empty;
      });
    }
    it('a namespace import of a module that re-exports a model is a reference; of one that re-exports only its type, none', () => {
      expect(analysis.of(join(FIX, 'r06_namespace_of_value_barrel.ts')).references, 'value re-export').to.not.be.empty;
      expect(analysis.of(join(FIX, 'n16_namespace_of_type_barrel.ts')).references, 'type-only re-export').to.be.empty;
      expect(analysis.of(join(FIX, 'r07_namespace_of_value_star_barrel.ts')).references, 'value star re-export').to.not.be.empty;
      expect(analysis.of(join(FIX, 'n18_namespace_of_type_star_barrel.ts')).references, 'type-only star re-export').to.be.empty;
      expect(analysis.of(join(FIX, 'r08_namespace_export_of_namespace_barrel.ts')).references, 'a namespace of a namespace of the model').to.not.be.empty;
      expect(analysis.of(join(FIX, 'r09_namespace_through_value_star_chain.ts')).references, 'a value star chain').to.not.be.empty;
      expect(analysis.of(join(FIX, 'n19_namespace_through_type_star_chain.ts')).references, 'a type-only star under a value star').to.be.empty;
      expect(analysis.of(join(FIX, 'r10_namespace_of_namespace_declaration.ts')).references, 'a model inside a declared namespace').to.not.be.empty;
    });
    for (const name of Object.keys(NOT_WRITES)) {
      it(`finds no write in ${name}`, () => {
        expect(analysis.of(join(FIX, `${name}.ts`)).writes, NOT_WRITES[name]).to.be.empty;
      });
    }
    it('finds the repository’s own writes on both stores, so it looks in the right place', () => {
      for (const path of [`${SEAM}mongo.ts`, `${SEAM}pg.ts`, `${SEAM}durable-rows/mongo.ts`, `${SEAM}row-writer/mongo.ts`]) {
        expect(found.get(path)?.writes.length ?? 0, path).to.be.greaterThan(0);
      }
    });
  });

  it("the durable harness's writer and history source reach conversations only through the repository, on both stores", () => {
    for (const path of [
      'libs/repositories/agent-harness/conversation-writer/mongo.ts',
      'libs/repositories/agent-harness/conversation-writer/pg.ts',
      'libs/repositories/agent-harness/history-source/mongo.ts',
      'libs/repositories/agent-harness/history-source/pg.ts',
    ]) {
      expect(found.get(path), path).to.equal(undefined);
      expect(WRITERS_OUTSIDE_THE_SEAM, path).to.not.have.property(path);
    }
  });

  it('no module outside the repository writes or reads conversations unless it is listed', () => {
    const { unlisted } = listProblems(found, WRITERS_OUTSIDE_THE_SEAM, READERS_OUTSIDE_THE_SEAM, sourceOf);
    expect(
      unlisted,
      'Reach conversations through ConversationRepository (libs/repositories/conversation/), whose writes are what ' +
        'every later change record is taken from; or list the module in tests/libs/repositories/support/conversation-stores.ts with why:\n  ' +
        unlisted.join('\n  '),
    ).to.deep.equal([]);
  });

  it('the lists hold no entry that no longer applies (they only shrink)', () => {
    const { stale } = listProblems(found, WRITERS_OUTSIDE_THE_SEAM, READERS_OUTSIDE_THE_SEAM, sourceOf);
    expect(stale, 'remove these from conversation-stores.ts, or move a reader that now writes').to.deep.equal([]);
  });

  describe('every write is followed by its change row', () => {
    it('every function of the repository that writes conversations is listed with what it owes the change stream', () => {
      const { unlisted, stale } = dutyProblems(found, SEAM_WRITE_DUTIES, sourceOf);
      expect(
        unlisted,
        'List each in SEAM_WRITE_DUTIES (tests/libs/repositories/support/conversation-stores.ts): does it write its change rows, ' +
          'does a caller, or why does it need none?',
      ).to.deep.equal([]);
      expect(stale, 'remove these from SEAM_WRITE_DUTIES: they no longer write').to.deep.equal([]);
    });

    it('a function listed as writing its change rows still calls one, on both stores', () => {
      expect(dutyProblems(found, SEAM_WRITE_DUTIES, sourceOf).silent).to.deep.equal([]);
    });

    it('no module outside the repository writes message rows unless it is listed as doing so, with why', () => {
      expect(outsideRowProblems(found, WRITERS_OUTSIDE_THE_SEAM)).to.deep.equal([]);
    });

    it('T-3c: the batched read returns descriptors and asks no projects or teams module, on both stores', () => {
      for (const path of [`${SEAM}mongo.ts`, `${SEAM}pg.ts`]) {
        const body = functionsOf(path, sourceOf(path) ?? '').find((f) => f.name === 'currentPartVersions')?.text;
        expect(body, path).to.be.a('string');
        expect(body, path).to.not.match(/\b(?:ProjectService|getProject\w*|Project\.|Team\w*|getTeam\w*|teams?Service)\b/);
      }
    });

    describe('negative controls (independent of the real tree)', () => {
      const write = { line: 3, what: 'insertMany on model (Model<IChatSessionMessageDocument>)' };
      const path = `${SEAM}fixture.ts`;
      const emitting = 'export async function add(): Promise<void> {\n  await write();\n  await appendChanges([], undefined);\n}\n';
      const silentText = 'export async function add(): Promise<void> {\n  await write();\n  await other();\n}\n';
      const tree = new Map<string, FileFindings>([[path, { references: [], writes: [write] }]]);
      const duties: Record<string, SeamWriteDuty> = { [`${path}::add`]: { emits: true } };

      it('a listed writer that calls its change row passes', () => {
        expect(dutyProblems(tree, duties, () => emitting)).to.deep.equal({ unlisted: [], stale: [], silent: [] });
      });
      it('a writer that drops its change row is caught', () => {
        expect(dutyProblems(tree, duties, () => silentText).silent).to.deep.equal([`${path}::add (by ${path}::add)`]);
      });
      it('a change row call that is only in a comment or a string does not count', () => {
        const commented =
          "export async function add(): Promise<void> {\n  await write();\n  // await appendChanges([], undefined);\n  log('this.changed(');\n}\n";
        expect(dutyProblems(tree, duties, () => commented).silent).to.deep.equal([`${path}::add (by ${path}::add)`]);
      });
      it('a new writing function is caught until it is listed', () => {
        expect(dutyProblems(tree, {}, () => emitting).unlisted).to.deep.equal([`${path}::add`]);
      });
      it('a caller named to write the change rows must write them', () => {
        const byCaller = { [`${path}::add`]: { emittedBy: [`${path}::missing`] } };
        expect(dutyProblems(tree, byCaller, () => emitting).silent).to.have.length(1);
      });
      it('a writer outside the seam that starts writing message rows is caught', () => {
        const outside = new Map([['modules/x/rows.ts', { references: [], writes: [write] }]]);
        const listed = { 'modules/x/rows.ts': { kind: 'repository' as const, why: 'x', changeRows: 'needs none for a reason' } };
        expect(outsideRowProblems(outside, listed)).to.have.length(1);
        expect(outsideRowProblems(outside, { 'modules/x/rows.ts': { ...listed['modules/x/rows.ts'], writesMessageRows: true } })).to.deep.equal([]);
      });
    });
  });

  describe('the list check itself (negative controls, independent of the real tree)', () => {
    const write = { line: 1, what: 'updateOne on model' };
    const ref = { line: 1, what: 'import of a conversation model' };
    const tree = new Map<string, FileFindings>([
      [`${SEAM}mongo.ts`, { references: [ref], writes: [write] }],
      ['listed/writer.ts', { references: [ref], writes: [write] }],
      ['listed/reader.ts', { references: [ref], writes: [] }],
    ]);
    const writers: Record<string, Writer> = { 'listed/writer.ts': { kind: 'repository', why: 'x', changeRows: 'x' } };
    const readers = { 'listed/reader.ts': 'x' };
    const none = (): undefined => undefined;

    it('a clean tree has no problem', () => {
      expect(listProblems(tree, writers, readers, none)).to.deep.equal({ unlisted: [], stale: [] });
    });
    it('a new writer past the repository is caught', () => {
      const sneak = new Map(tree).set('modules/x/sneak.ts', { references: [], writes: [write] });
      expect(listProblems(sneak, writers, readers, none).unlisted).to.have.length(1);
    });
    it('a listed reader that starts writing is caught', () => {
      const turned = new Map(tree).set('listed/reader.ts', { references: [ref], writes: [write] });
      expect(listProblems(turned, writers, readers, none).unlisted).to.have.length(1);
    });
    it('an unlisted reader is caught', () => {
      const reads = new Map(tree).set('modules/x/peek.ts', { references: [ref], writes: [] });
      expect(listProblems(reads, writers, readers, none).unlisted).to.have.length(1);
    });
    it('an entry whose module stopped writing is stale', () => {
      const moved = new Map(tree).set('listed/writer.ts', { references: [ref], writes: [] });
      expect(listProblems(moved, writers, readers, none).stale).to.deep.equal(['listed/writer.ts (writer)']);
    });
  });
});
