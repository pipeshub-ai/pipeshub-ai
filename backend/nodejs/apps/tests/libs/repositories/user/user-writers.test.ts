/**
 * Every place that writes a user row, and what it does to the hold for custom sources. A writer that is not listed here
 * fails: one that removes, brings back, creates or renames an account without the hold gives the next person at an address
 * what the last one had. Before adding a name, read `src/libs/repositories/user/push-hold.ts`.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import { readFileSync, readdirSync } from 'node:fs';
import { join, relative } from 'node:path';
import ts from 'typescript';

const ROOT = join(__dirname, '../../../..');

/** Changes no address, and neither removes a person nor switches a removed one on. */
const NOTHING = 'nothing: no address, removal or return';
const SERVICE = 'nothing: service accounts are never held';
const USER = 'src/libs/repositories/user';

const MONGO: Record<string, string> = {
  [`${USER}/mongo.ts create`]: 'unchecked, then looked up',
  [`${USER}/mongo.ts createMany`]: 'unchecked, then looked up; its undo remembers no address',
  [`${USER}/mongo.ts settleHolds`]: 'the lookup',
  [`${USER}/mongo.ts holdSwitchedOff`]: 'full with a life to close, address remembered: what an older release removed',
  [`${USER}/mongo.ts holdChanged`]: 'full with a new life, address remembered: whom an older release removed, switched off or brought back',
  [`${USER}/mongo.ts noteClosedAfterReturn`]: 'the closed life of whom an older release brought back',
  [`${USER}/mongo.ts prepareReturn`]: 'full with a new life',
  [`${USER}/mongo.ts liftHold`]: "an administrator's confirmation: lifts a full hold",
  [`${USER}/mongo.ts suspend`]: 'full with a new life, address remembered',
  [`${USER}/mongo.ts reinstate`]: 'only a closed account comes back',
  [`${USER}/mongo.ts noteClosed`]: 'the closed life',
  [`${USER}/mongo.ts updateProfile`]: 'full with a new life when it removes; looked up when the address changes',
  [`${USER}/mongo.ts markDeleted`]: 'full with a new life, address remembered',
  [`${USER}/mongo.ts releaseRemovedAddress`]: 'address remembered',
  [`${USER}/mongo.ts restoreByEmails`]: 'only a closed or never switched-on account comes back',
  [`${USER}/mongo.ts moveAddress`]: 'old address remembered, new one looked up',
  [`${USER}/mongo.ts hardDeleteIfStillDeleted`]: 'address remembered',
  [`${USER}/mongo.ts deleteRemoved`]: 'address remembered, except when undoing a create',
  [`${USER}/mongo.ts deleteById`]: 'nothing: undoes an account the same request made',
  [`${USER}/mongo.ts stampDeletedAt`]: NOTHING,
  [`${USER}/mongo.ts setPurgeState`]: NOTHING,
  [`${USER}/mongo.ts setOpenRestore`]: NOTHING,
  [`${USER}/mongo.ts takeHeirProjectRole`]: NOTHING,
  [`${USER}/mongo.ts putBackHeirProjectRole`]: NOTHING,
  [`${USER}/mongo.ts promoteToAdmin`]: NOTHING,
  [`${USER}/mongo.ts setRole`]: NOTHING,
  [`${USER}/mongo.ts holdLiveAdmin`]: NOTHING,
  [`${USER}/mongo.ts holdLivePeople`]: NOTHING,
  [`${USER}/mongo.ts holdRemoved`]: NOTHING,
  [`${USER}/mongo.ts holdOpenRestore`]: NOTHING,
  [`${USER}/mongo.ts setDisabledByEmailDomain`]: 'nothing: sample accounts as a set, never on past a suspension',
  [`${USER}/mongo.ts disableEnabledAccounts`]: 'nothing: the whole organisation is switched off, nobody leaves it',
  [`${USER}/mongo.ts setAccountsDisabled`]: 'nothing: the same accounts are switched on again with their organisation, never past a suspension',
  [`${USER}/mongo.ts enableServiceAccount`]: SERVICE,
  [`${USER}/mongo.ts updateServiceAccount`]: SERVICE,
  'src/libs/repositories/org/mongo.ts createWithAdmin': 'nothing: the first account of a new organisation, where no address was used',
  'src/libs/repositories/agent-harness/coding-engine-preferences/mongo.ts writeUser': NOTHING,
  'src/libs/repositories/agent-harness/coding-engine-preferences/mongo.ts writeMemoryOff': NOTHING,
  'src/libs/repositories/agent-harness/coding-engine-preferences/mongo.ts writeAgentMemoryOptIn': 'nothing: a preference about one agent, stored on the row',
  'src/libs/repositories/agent-harness/coding-engine-preferences/mongo.ts eraseUser': NOTHING,
  'src/modules/configuration_manager/services/migrations/admin_role.migration.ts run': 'nothing: roles only; what it removes are the old admin groups',
  'src/libs/repositories/org/mongo.ts setOnboardingStatus': "nothing: the organisation's own document",
  'src/libs/repositories/org/mongo.ts softDelete': "nothing: the organisation's own document",
  'src/libs/repositories/org/mongo.ts removeLogo': "nothing: the organisation's own document",
  'src/libs/repositories/org-erase/mongo.ts deleteBatched': 'nothing: the whole organisation goes, its used addresses too',
  'src/libs/repositories/org-erase/mongo.ts deleteOrgDocs': 'nothing: the whole organisation goes, its used addresses too',
  'src/libs/services/mongo.service.ts cleanDatabase': 'nothing: tests only, the whole database goes',
  'src/scripts/docstore-migrate/carry/run.ts replace': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/carry/run.ts update': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/carry/run.ts remove': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/carry/run.ts writeWithDocuments': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/carry/run.ts removeWithDocuments': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/carry/run.ts applyCarried': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/fence.ts setMongoFence': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/fence.ts casMongoFence': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/fence.ts revokeAppWrites': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/fence.ts restoreAppWrites': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/follow.ts clearMarkers': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/online.ts writeMarker': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/online.ts catchUp': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/online.ts cutoverSteps': "nothing: the store move's own records",
  'src/scripts/docstore-migrate/reverse.ts noteOldChangesSettled': 'nothing: marks activity entries, of organisations without a custom source',
  'src/scripts/docstore-migrate/reverse.ts reverseIds': 'the store move back: copies the hold as it is',
  'src/scripts/docstore-migrate/reverse.ts reverseCollection': 'the store move back: copies the hold as it is',
};

const PG: Record<string, string> = {
  user_create: 'unchecked, then looked up',
  user_settle_hold: 'the lookup',
  user_return_hold: 'full with a new life',
  user_lift_hold: "an administrator's confirmation: lifts a full hold",
  user_suspend: 'full with a new life, address remembered',
  user_reinstate: 'only a closed account comes back',
  user_note_closed: 'the closed life',
  user_update: 'full with a new life when it removes; looked up when the address changes',
  user_mark_deleted: 'full with a new life, address remembered',
  user_release_removed_address: 'address remembered',
  user_restore: 'only a closed or never switched-on account comes back',
  user_set_email: 'old address remembered, new one looked up',
  user_hard_delete_if_still_deleted: 'address remembered',
  user_delete_removed: 'address remembered, except when undoing a create',
  user_delete: 'nothing: undoes an account the same request made',
  user_stamp_deleted_at: NOTHING,
  user_set_purge: NOTHING,
  user_set_open_restore: NOTHING,
  user_take_heir_project_role: NOTHING,
  user_put_back_heir_project_role: NOTHING,
  user_promote: NOTHING,
  user_set_role: NOTHING,
  user_set_disabled_by_domain: 'nothing: sample accounts as a set, never on past a suspension',
  user_disable_enabled: 'nothing: the whole organisation is switched off, nobody leaves it',
  user_set_disabled: 'nothing: the same accounts are switched on again with their organisation, never past a suspension',
  service_enable: SERVICE,
  service_update: SERVICE,
  admin_create: 'nothing: the first account of a new organisation, where no address was used',
  'src/libs/repositories/user/pg-import.ts importUserDocs': 'the store move: copies the hold',
  'src/libs/repositories/identity/credentials-import.ts importCredentialDocs': 'nothing: credentials',
  'src/libs/repositories/slack-user-link/pg-import.ts importSlackUserLinkDocs': 'nothing: Slack links',
};

/** Files that name the model, the collection or the table and never write a user. */
const READS = [
  'src/config.ts',
  'src/libs/repositories/activity/mongo.ts',
  'src/libs/repositories/agent-harness/actor-authority/mongo.ts',
  'src/libs/repositories/agent-harness/approver-directory/mongo.ts',
  'src/libs/repositories/agent-harness/approver-directory/pg.ts',
  'src/libs/repositories/agent-harness/audit-names/mongo.ts',
  'src/libs/repositories/agent-harness/engine-signin/mongo.ts',
  'src/libs/repositories/agent-harness/org-deletion/mongo.ts',
  'src/libs/repositories/agent-harness/schedule-notifier/mongo.ts',
  'src/libs/repositories/generated/docstore-tables.ts',
  'src/libs/repositories/org-erase/pg.ts',
  'src/libs/repositories/org-metrics-job/mongo.ts',
  'src/libs/repositories/slug/pg-import.ts',
  'src/libs/repositories/used-address/mongo.ts',
  'src/modules/user_management/schema/service-account.rules.ts',
  'src/modules/user_management/schema/users.schema.ts',
  'src/scripts/docstore-migrate/credentials.ts',
  'src/scripts/docstore-migrate/mapping/identity.ts',
  'src/scripts/docstore-migrate/preflight.ts',
  'src/scripts/docstore-migrate/verify-identity.ts',
];

const WRITES =
  /^(create|insertMany|insertOne|save|bulkSave|bulkWrite|updateOne|updateMany|replaceOne|findOneAndUpdate|findOneAndReplace|findByIdAndUpdate|findOneAndDelete|findByIdAndDelete|deleteOne|deleteMany|remove|drop|deleteCollection|initializeOrderedBulkOp|initializeUnorderedBulkOp)$/;

const MODEL = /users\.schema(?:\.[jt]s)?['"`]/;
const COLLECTION = /(['"`])users\1/;
/** A field that points at a user opens nothing. */
const REFERENCE = /\bref:\s*'users'/g;
const OPENS = /\.\s*(?:model|models|collection|collections)\b|\b(?:model|collection)\s*[(<]/;
const TABLE = /"?\bidentity"?\s*\.\s*"?users\b/i;
/** A statement that writes: into the table by name, or into one whose name is put together at run time. */
const STATEMENT =
  /(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO|TRUNCATE(?:\s+TABLE)?|COPY)\s+(?:ONLY\s+)?(?:"?identity"?\s*\.\s*"?users\b"?|(?:"?identity"?\s*\.\s*)?"?\$\{)/gi;

function sources(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const p = join(dir, e.name);
    if (e.isDirectory()) return e.name === 'node_modules' || e.name === 'tests' ? [] : sources(p);
    return p.endsWith('.ts') && !p.endsWith('.d.ts') ? [p] : [];
  });
}

/** The nearest function that has a name. */
function owner(node: ts.Node): { name: string; node: ts.Node } {
  for (let n: ts.Node | undefined = node; n; n = n.parent) {
    if ((ts.isMethodDeclaration(n) || ts.isFunctionDeclaration(n)) && n.name) return { name: n.name.getText(), node: n };
    if (ts.isVariableDeclaration(n) && n.initializer && ts.isArrowFunction(n.initializer)) return { name: n.name.getText(), node: n };
  }
  return { name: '(top level)', node: node.getSourceFile() };
}

/** What a chain of calls starts from: `a` in `a.b().c`. */
function root(e: ts.Expression): ts.Expression {
  let n = e;
  for (;;) {
    if (
      ts.isPropertyAccessExpression(n) || ts.isElementAccessExpression(n) || ts.isCallExpression(n) || ts.isParenthesizedExpression(n) ||
      ts.isAsExpression(n) || ts.isNonNullExpression(n) || ts.isAwaitExpression(n)
    )
      n = n.expression;
    else return n;
  }
}

interface Found {
  /** `file function` for each function of a file that names the users and writes something that may be a user. */
  mongo: Map<string, string>;
  pg: Map<string, string>;
  names: boolean;
}

/**
 * Finds a write by what it does. In a file that names the model, the collection or the table, every write counts, unless
 * it goes to a model imported from elsewhere: an alias, a loaded document or a name in a constant is no way round it.
 */
function scan(name: string, text: string): Found {
  const found: Found = { mongo: new Map(), pg: new Map(), names: false };
  const model = MODEL.test(text) || (COLLECTION.test(text.replace(REFERENCE, '')) && OPENS.test(text));
  const table = TABLE.test(text);
  found.names = model || table;
  if (!found.names) return found;
  if (table) {
    for (const m of text.matchAll(STATEMENT)) {
      const tag = /pipeshub:identity\.(\w+) \*\/\s*(?:WITH[^;]*)?$/.exec(text.slice(0, m.index))?.[1];
      found.pg.set(tag ?? `${name}: a statement without a tag`, text.slice(m.index).split(/\bWHERE\b|`/)[0]!);
    }
  }
  const file = ts.createSourceFile(name, text, ts.ScriptTarget.Latest, true);
  const elsewhere = new Set<string>();
  for (const s of file.statements) {
    if (!ts.isImportDeclaration(s) || !s.importClause) continue;
    const from = (s.moduleSpecifier as ts.StringLiteral).text;
    // Only a schema module is known to hold other models; anything else may hand out this one.
    if (!/\.schema(?:\.[jt]s)?$/.test(from) || /users\.schema(?:\.[jt]s)?$/.test(from)) continue;
    const { name: whole, namedBindings } = s.importClause;
    if (whole) elsewhere.add(whole.text);
    if (namedBindings && ts.isNamedImports(namedBindings)) for (const e of namedBindings.elements) elsewhere.add(e.name.text);
  }
  const visit = (n: ts.Node): void => {
    const { name: by, node } = owner(n);
    if (model) {
      const add = (): void => void found.mongo.set(`${name} ${by}`, node.getText());
      if (ts.isCallExpression(n)) {
        const f = n.expression;
        const called = ts.isPropertyAccessExpression(f)
          ? f.name.text
          : ts.isElementAccessExpression(f) && ts.isStringLiteralLike(f.argumentExpression)
            ? f.argumentExpression.text
            : '';
        if (WRITES.test(called)) {
          const from = root(f).getText();
          if (!elsewhere.has(from) && from !== 'Object') add();
        }
      }
    }
    // writes MongoDB for its caller, in a file that names no collection
    if (model && ts.isCallExpression(n) && n.expression.getText() === 'writeOver') found.mongo.set(`${name} ${by}`, node.getText());
    if (table && ts.isCallExpression(n) && n.expression.getText() === 'writePlan')
      found.pg.set(`${name} ${by}`, node.getText());
    n.forEachChild(visit);
  };
  visit(file);
  return found;
}

describe('every writer of user rows is known to the hold for custom sources', () => {
  const found = [...sources(join(ROOT, 'src')), ...sources(join(ROOT, 'ee'))].map((p) => {
    const name = relative(ROOT, p);
    return { name, ...scan(name, readFileSync(p, 'utf8')) };
  });
  const merged = (of: (f: Found) => Map<string, string>): Map<string, string> => new Map(found.flatMap((f) => [...of(f)]));

  it('MongoDB', () => {
    expect([...merged((f) => f.mongo).keys()].sort()).to.deep.equal(Object.keys(MONGO).sort());
  });

  it('PostgreSQL', () => {
    expect([...merged((f) => f.pg).keys()].sort()).to.deep.equal(Object.keys(PG).sort());
  });

  it('every other file that names the users only reads', () => {
    const reads = found.filter((f) => f.names && f.mongo.size === 0 && f.pg.size === 0).map((f) => f.name);
    expect(reads.sort()).to.deep.equal([...READS].sort());
  });

  it('a writer listed as harmless sets no address, removal or switch', () => {
    const mongo = merged((f) => f.mongo);
    const pg = merged((f) => f.pg);
    const sets = (text: string): string[] =>
      [...text.matchAll(/\$(?:set|unset)\w*:\s*\{([^}]*)\}|\.(email|isDeleted|isDisabled)\s*=[^=]/g)]
        .flatMap((m) => [...(m[1] ?? m[2]!).matchAll(/\b(email|isDeleted|isDisabled)\b/g)].map((x) => x[1]!));
    for (const [name, why] of Object.entries(MONGO)) if (why === NOTHING) expect(sets(mongo.get(name)!), name).to.deep.equal([]);
    for (const [name, why] of Object.entries(PG))
      if (why === NOTHING) expect(pg.get(name)!, name).to.not.match(/\b(email|is_deleted|is_disabled)\s*=/);
    expect(sets('await Users.updateOne({ isDeleted: true }, { $set: { role, isDeleted: false } }); u.email = x;')).to.deep.equal(['isDeleted', 'email']);
  });

  const MODEL_IMPORT = "import { Users } from '../user_management/schema/users.schema';";
  const NEW_WRITERS: Record<string, string> = {
    'the model': `${MODEL_IMPORT} export async function sneak() { await Users.updateOne({}, {}); }`,
    'an import alias': `import { Users as People } from './users.schema'; export async function sneak() { await People.updateMany({}, {}); }`,
    'the model in a constant': `${MODEL_IMPORT} const M = Users; export async function sneak() { await M.updateOne({}, {}); }`,
    'an import from another path': `import * as schemas from '@/x/users.schema.js'; export async function sneak() { await schemas.Users.create({}); }`,
    'updateOne on a loaded document': `${MODEL_IMPORT} export async function sneak() { const u = await Users.findOne({}); await u!.updateOne({ email }); }`,
    'deleteOne on a loaded document': `${MODEL_IMPORT} export async function sneak(u: Doc) { await u.deleteOne(); }`,
    "mongoose.model('users')": `export async function sneak() { await mongoose.model('users').updateOne({}, {}); }`,
    'mongoose.model("users")': `export async function sneak() { const m = mongoose.model("users"); await m.deleteMany({}); }`,
    "connection.model('users')": `export async function sneak() { await this.connection.model<User>('users').findOneAndUpdate({}, {}); }`,
    'a collection name in a constant': `const NAME = 'users'; export async function sneak() { await db.collection(NAME).updateOne({}, {}); }`,
    'a method called by its name': `${MODEL_IMPORT} export async function sneak() { await (Users as any)['updateOne']({}, {}); }`,
    'a table name in a constant': "const T = 'identity.users'; export const sneak = async () => { await k.query(`/* pipeshub:identity.sneak */ UPDATE ${T} SET email = $1`); };",
    'MERGE INTO': "export const sneak = async () => { await k.query(`/* pipeshub:identity.sneak */ MERGE INTO identity.users u USING x ON true`); };",
    'writePlan': `export async function sneak() { await writePlan(k, [{ table: 'identity.users', rows }], stats); }`,
    'a statement without a tag': `export const sneak = 'DELETE FROM ONLY "identity"."users"';`,
  };
  for (const [how, text] of Object.entries(NEW_WRITERS))
    it(`finds a new writer: ${how}`, () => {
      const added = scan('src/new.ts', text);
      expect([...added.mongo.keys(), ...added.pg.keys()]).to.have.length(1);
      expect([...added.mongo.keys(), ...added.pg.keys()][0]).to.match(/^(src\/new\.ts sneak|sneak|src\/new\.ts: a statement without a tag)$/);
    });

  it('a new file that only reads must be listed as well, and a write to another model does not count', () => {
    const reads = scan('src/new.ts', `${MODEL_IMPORT} import { Org } from './org.schema'; export async function f() { await Users.find({}); await Org.updateOne({}, {}); }`);
    expect([reads.names, reads.mongo.size, reads.pg.size]).to.deep.equal([true, 0, 0]);
    expect(scan('src/new.ts', "new Schema({ userId: { type: ObjectId, ref: 'users' } }); mongoose.model('x', s); a.save();").names).to.equal(false);
  });
});
