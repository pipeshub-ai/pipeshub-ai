/**
 * The cleanup contract suites run every case on MongoDB and on PostgreSQL. `describeStores` registers a block per store and
 * hands it the store's repositories and a few fixture writes the repositories have no method for (moving a row's time,
 * clearing a field an old release never wrote). One MongoDB database and one PostgreSQL cluster serve every suite of the run.
 *
 * A store that is known to break a case is listed with the case (`contract(..., { pg: 'id: reason' })`): there the case must
 * still fail an assertion, so a fix shows up as a failing "now meets the contract" test and the entry is removed.
 *
 *   MONGO_IT_URI=mongodb://127.0.0.1:27017 REPLICA_SET_AVAILABLE=false PG_TEST_BINS=… npm run test:cleanup-stores
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import { AssertionError } from 'chai';
import mongoose from 'mongoose';
import type { Client } from 'pg';
import { MongoService } from '../../../../src/libs/services/mongo.service';
import { MongoActivityRepository } from '../../../../src/libs/repositories/activity/mongo';
import { PgActivityRepository } from '../../../../src/libs/repositories/activity/pg';
import { MongoConversationRepository } from '../../../../src/libs/repositories/conversation/mongo';
import { PgConversationRepository } from '../../../../src/libs/repositories/conversation/pg';
import { MongoOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app/mongo';
import { PgOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app/pg';
import { MongoOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token/mongo';
import { PgOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token/pg';
import { MongoSlackThreadRepository } from '../../../../src/libs/repositories/slack-thread/mongo';
import { PgSlackThreadRepository } from '../../../../src/libs/repositories/slack-thread/pg';
import { MongoProjectRepository } from '../../../../src/libs/repositories/project/mongo';
import { PgProjectRepository } from '../../../../src/libs/repositories/project/pg';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';
import { PgUserRepository } from '../../../../src/libs/repositories/user/pg';
import { MongoGroupRepository } from '../../../../src/libs/repositories/group/mongo';
import { PgGroupRepository } from '../../../../src/libs/repositories/group/pg';
import { MongoDocumentRepository } from '../../../../src/libs/repositories/document/mongo';
import { PgDocumentRepository } from '../../../../src/libs/repositories/document/pg';
import { MongoMailLogRepository } from '../../../../src/libs/repositories/mail-log/mongo';
import { PgMailLogRepository } from '../../../../src/libs/repositories/mail-log/pg';
import type { OrgEraseRepository } from '../../../../src/libs/repositories/org-erase';
import { EditionPgIdentityPort, editionOrgEraseRepository } from '../../../support/edition-stores';
import { setIdentityPort } from '../../../../src/libs/repositories/identity';
import type { ActivityRepository } from '../../../../src/libs/repositories/activity';
import type { ConversationRepository } from '../../../../src/libs/repositories/conversation';
import type { OAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import type { OAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import type { SlackThreadRepository } from '../../../../src/libs/repositories/slack-thread/types';
import type { ProjectRepository } from '../../../../src/libs/repositories/project/types';
import type { UserRepository } from '../../../../src/libs/repositories/user/types';
import type { GroupRepository } from '../../../../src/libs/repositories/group/types';
import type { DocumentRepository } from '../../../../src/libs/repositories/document';
import type { MailLogRepository } from '../../../../src/libs/repositories/mail-log';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { UserActivities } from '../../../../src/modules/auth/schema/userActivities.schema';
import { OAuthApp } from '../../../../src/modules/oauth_provider/schema/oauth.app.schema';
import { MailModel } from '../../../../src/modules/mail/schema/mailInfo.schema';
import { DocumentModel } from '../../../../src/modules/storage/schema/document.schema';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import { Project } from '../../../../src/modules/projects/schema/project.schema';
import { OrgLedger, PG_BINS, PgStack, haveStack, newId, scoped, startPgStack } from '../../../stores/pg-store-harness';
import { GROUP_SPEC, IdentityWorld, USER_SPEC } from '../../../stores/pg-identity-harness';
import { MongoIdentityPort } from '../../../../src/libs/repositories/identity/mongo';
import { setActivityRepository } from '../../../../src/libs/repositories/activity';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { setOAuthAppRepository } from '../../../../src/libs/repositories/oauth-app';
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger, type JanitorTask } from '../../../../src/libs/services/janitor';

export type StoreKind = 'mongo' | 'pg';
/** Rows the fixtures reach directly. */
export type Kind = 'activity' | 'app' | 'mail' | 'document' | 'session' | 'project';

export interface Repos {
  activity: ActivityRepository;
  conversation: ConversationRepository;
  apps: OAuthAppRepository;
  tokens: OAuthTokenRepository;
  slack: SlackThreadRepository;
  projects: ProjectRepository;
  users: UserRepository;
  groups: GroupRepository;
  documents: DocumentRepository;
  mail: MailLogRepository;
  /** What the store's factory gives (null where the store has no org erase). */
  orgErase(): OrgEraseRepository | null;
}

/** Writes and reads outside the repositories, for fixtures and for checking what is left. */
export interface Raw {
  setTime(kind: Kind, orgId: string, id: string, field: 'createdAt' | 'updatedAt', at: Date): Promise<void>;
  /** Removes fields of a session, as a session written before they existed has none. */
  clearSession(orgId: string, id: string, fields: Array<'deletedAt' | 'lastActivityAt'>): Promise<void>;
  session(orgId: string, id: string): Promise<{ deletedAt: number | null; lastActivityAt: number | null; updatedAt: number }>;
  markAppDeleted(orgId: string, id: string): Promise<void>;
  /** Takes the hold off a removed account, as a release before the hold left it. */
  forgetHold(orgId: string, id: string): Promise<void>;
  /** Ids of the organisation's rows of a kind. */
  ids(kind: Kind, orgId: string): Promise<string[]>;
  /** Ids of the mail log rows with this subject, in any organisation. */
  mailIds(subject: string): Promise<string[]>;
}

export interface Store {
  kind: StoreKind;
  repos: Repos;
  /** The repositories as the application's factories give them (no test org binding), for running janitor tasks. */
  plain: Pick<Repos, 'activity' | 'conversation' | 'apps' | 'tokens'>;
  raw: Raw;
  newId(): string;
  /** An organisation record, live unless `deleted` (then deleted at `deletedAt`, if given). The first one made is the install's organisation. */
  newOrg(opts?: { deleted?: boolean; deletedAt?: Date }): Promise<string>;
  installOrg(): Promise<string>;
}

const oid = (id: string) => new mongoose.Types.ObjectId(id);

const uniq = (): string => randomUUID().slice(0, 8);

// ---- MongoDB ------------------------------------------------------------------------------------------------------------

const MODELS: Record<Kind, mongoose.Model<never>> = {
  activity: UserActivities as never,
  app: OAuthApp as never,
  mail: MailModel as never,
  document: DocumentModel as never,
  session: ChatSession as never,
  project: Project as never,
};

let mongo: MongoService | undefined;
let mongoInstall: string | undefined;

async function startMongo(): Promise<void> {
  if (mongo) return;
  const uri = process.env.MONGO_IT_URI as string;
  mongo = new MongoService({ uri, db: `pipeshub_cleanup_${uniq()}` });
  await mongo.initialize();
  for (const model of Object.values(mongoose.models)) await model.createCollection().catch(() => undefined);
  for (const model of Object.values(mongoose.models)) await model.syncIndexes();
}

async function mongoOrg(opts: { deleted?: boolean; deletedAt?: Date } = {}): Promise<string> {
  const id = newId();
  await Org.collection.insertOne({
    _id: oid(id),
    registeredName: 'Cleanup Org',
    slug: `org-${id}`,
    domain: `${uniq()}.example.com`,
    contactEmail: `owner-${uniq()}@example.com`,
    accountType: 'business',
    isDeleted: opts.deleted === true,
    ...(opts.deleted ? { deletedAt: opts.deletedAt ?? new Date() } : {}),
    createdAt: new Date(),
    updatedAt: new Date(),
  } as never);
  mongoInstall ??= id;
  return id;
}

/** Where a call names its organisation; the stores of both kinds act only for the bound one, as a request binds it. */
const CONVERSATION_ARGS = {
  appendMessages: 1, markEphemeral: 0, markAccessRevoked: 0, listSessionAttachmentRefs: 0, softDeleteByOwner: 0,
  softDeleteByProject: 0, softDeleteByAgent: 0, markDeletedForErasure: 0, citationIdsInUse: 0, replaceMessage: 1,
  deleteMessages: 1, discardSession: 1, getCitations: 1,
};
/** The janitor's walks, which run with no organisation. */
const CONVERSATION_CROSS_ORG = ['listPurgeable', 'listRevocationOwed', 'listUndatedDeleted', 'setDeletedAtIfUndated'];
const PROJECT_ARGS = { create: 0, transferOwner: 0, listWithLinkedKb: 0, listPurgeable: 0, purge: 0 };
const mongoLedger = new OrgLedger();

const mongoStore: Store = {
  kind: 'mongo',
  newId,
  plain: {
    activity: new MongoActivityRepository(),
    conversation: new MongoConversationRepository(),
    apps: new MongoOAuthAppRepository(),
    tokens: new MongoOAuthTokenRepository(),
  },
  newOrg: mongoOrg,
  installOrg: async () => mongoInstall ?? mongoOrg(),
  repos: {
    activity: new MongoActivityRepository(),
    conversation: pgRepo(new MongoConversationRepository(), CONVERSATION_ARGS, CONVERSATION_CROSS_ORG, mongoLedger),
    apps: new MongoOAuthAppRepository(),
    tokens: new MongoOAuthTokenRepository(),
    slack: new MongoSlackThreadRepository(),
    projects: scoped(new MongoProjectRepository(), mongoLedger, PROJECT_ARGS),
    users: new MongoUserRepository(),
    groups: new MongoGroupRepository(),
    documents: new MongoDocumentRepository(),
    mail: new MongoMailLogRepository(),
    orgErase: () => editionOrgEraseRepository('mongo'),
  },
  raw: {
    async setTime(kind, _orgId, id, field, at) {
      // a document stores its times as epoch ms, the others as dates
      const value = kind === 'document' ? at.getTime() : at;
      const r = await MODELS[kind].collection.updateOne({ _id: oid(id) }, { $set: { [field]: value } });
      if (r.matchedCount !== 1) throw new Error(`no ${kind} ${id} to set ${field} on`);
    },
    async clearSession(_orgId, id, fields) {
      await ChatSession.collection.updateOne({ _id: oid(id) }, { $unset: Object.fromEntries(fields.map((f) => [f, ''])) });
    },
    async session(_orgId, id) {
      const s = await ChatSession.collection.findOne({ _id: oid(id) });
      if (!s) throw new Error(`no session ${id}`);
      return { deletedAt: typeof s.deletedAt === 'number' ? s.deletedAt : null, lastActivityAt: typeof s.lastActivityAt === 'number' ? s.lastActivityAt : null, updatedAt: (s.updatedAt as Date).getTime() };
    },
    async markAppDeleted(_orgId, id) {
      await OAuthApp.collection.updateOne({ _id: oid(id) }, { $set: { isDeleted: true } });
    },
    async forgetHold(_orgId, id) {
      const r = await Users.collection.updateOne({ _id: oid(id), isDeleted: true }, { $unset: { pushHold: '', pushLife: '', pushClosedLife: '', pushAddress: '' } });
      if (r.matchedCount !== 1) throw new Error(`no removed account ${id}`);
    },
    async ids(kind, orgId) {
      const rows = await MODELS[kind].collection.find({ orgId: { $in: [oid(orgId), orgId] } }, { projection: { _id: 1 } }).toArray();
      return rows.map((r) => String(r._id)).sort();
    },
    async mailIds(subject) {
      const rows = await MailModel.collection.find({ subject }, { projection: { _id: 1 } }).toArray();
      return rows.map((r) => String(r._id)).sort();
    },
  },
};

// ---- PostgreSQL ---------------------------------------------------------------------------------------------------------

const TABLES: Record<Kind, string> = {
  activity: 'identity.user_activities',
  app: 'oauth.apps',
  mail: 'platform.mail_log',
  document: 'content.documents',
  session: 'conversation.chat_sessions',
  project: 'content.projects',
};
const COLUMN = { createdAt: 'created_at', updatedAt: 'updated_at' } as const;

let stack: PgStack | undefined;
const ledger = new OrgLedger();
const world = new IdentityWorld(undefined as never, ledger);
let pgInstall: string | undefined;
const pgPort = new EditionPgIdentityPort();

async function startPg(): Promise<void> {
  if (stack) return;
  // shortcut: the run uses the first PostgreSQL build named; loop over PG_BINS here if CI starts passing several at once.
  stack = await startPgStack(PG_BINS[0] as string, 'cleanup_stores', { jobs: true });
  world.stack = stack;
  pgInstall = await world.newOrg();
}

/** A repository whose calls run as the organisation their arguments name, but `crossOrg` ones, which run with no organisation as the jobs do. */
function pgRepo<T extends object>(repo: T, orgArgs: Record<string, number>, crossOrg: string[] = [], book: OrgLedger = ledger): T {
  const inOrgs = scoped(repo, book, orgArgs);
  return new Proxy(repo, {
    get: (target, prop, receiver) =>
      typeof prop === 'string' && crossOrg.includes(prop)
        ? (Reflect.get(target, prop, receiver) as (...a: unknown[]) => unknown).bind(target)
        : (Reflect.get(inOrgs, prop) as unknown),
  });
}

const sql = <T>(fn: (c: Client) => Promise<T>): Promise<T> => (stack as PgStack).admin(fn);

const pgStore: Store = {
  kind: 'pg',
  newId,
  plain: {
    activity: new PgActivityRepository(),
    conversation: new PgConversationRepository(),
    apps: new PgOAuthAppRepository(),
    tokens: new PgOAuthTokenRepository(),
  },
  async newOrg(opts = {}) {
    const org = await world.newOrg();
    if (opts.deleted) await sql((c) => c.query('UPDATE identity.orgs SET is_deleted = true WHERE org_id = $1', [org]));
    if (opts.deleted && opts.deletedAt) await sql((c) => c.query('UPDATE identity.orgs SET deleted_at = $2 WHERE org_id = $1', [org, opts.deletedAt]));
    return org;
  },
  installOrg: async () => pgInstall as string,
  repos: {
    activity: pgRepo(new PgActivityRepository(), { deleteForUser: 0, latestSessionEnding: 1 }, ['pageOlderThan', 'newestLiveIds', 'deleteByIds']),
    conversation: pgRepo(new PgConversationRepository(), CONVERSATION_ARGS, CONVERSATION_CROSS_ORG),
    apps: pgRepo(new PgOAuthAppRepository(), { hardDelete: 0 }, ['pageForRetention']),
    // by-key calls resolve their organisation themselves (the install's) when no context is set
    tokens: new PgOAuthTokenRepository(),
    slack: new PgSlackThreadRepository(),
    projects: scoped(new PgProjectRepository(), ledger, PROJECT_ARGS),
    users: world.scoped(new PgUserRepository(), { ...USER_SPEC, listPurgeDue: { org: 0 }, stampDeletedAt: { org: 0 } }),
    groups: world.scoped(new PgGroupRepository(), { ...GROUP_SPEC, listPurgeDue: { org: 0 }, purgeDeleted: { org: 0 } }),
    documents: scoped(new PgDocumentRepository(), ledger, { pageUnderPrefix: 0 }),
    mail: pgRepo(new PgMailLogRepository(), { purgeBatch: 0 }),
    orgErase: () => editionOrgEraseRepository('postgres'),
  },
  raw: {
    async setTime(kind, orgId, id, field, at) {
      const r = await sql((c) => c.query(`UPDATE ${TABLES[kind]} SET ${COLUMN[field]} = $3 WHERE org_id = $1 AND id = $2`, [orgId, id, at]));
      if (r.rowCount !== 1) throw new Error(`no ${kind} ${id} to set ${field} on`);
    },
    async clearSession(orgId, id, fields) {
      const set = fields.map((f) => (f === 'deletedAt' ? 'deleted_at = NULL' : 'last_activity_at = NULL')).join(', ');
      await sql((c) => c.query(`UPDATE conversation.chat_sessions SET ${set} WHERE org_id = $1 AND id = $2`, [orgId, id]));
    },
    async session(orgId, id) {
      const { rows } = await sql((c) => c.query('SELECT deleted_at, last_activity_at, updated_at FROM conversation.chat_sessions WHERE org_id = $1 AND id = $2', [orgId, id]));
      if (!rows[0]) throw new Error(`no session ${id}`);
      return { deletedAt: rows[0].deleted_at === null ? null : Number(rows[0].deleted_at), lastActivityAt: rows[0].last_activity_at === null ? null : (rows[0].last_activity_at as Date).getTime(), updatedAt: (rows[0].updated_at as Date).getTime() };
    },
    async markAppDeleted(orgId, id) {
      await sql((c) => c.query('UPDATE oauth.apps SET is_deleted = true WHERE org_id = $1 AND id = $2', [orgId, id]));
    },
    async forgetHold(orgId, id) {
      const r = await sql((c) => c.query('UPDATE identity.users SET push_hold = NULL, push_life = NULL, push_closed_life = NULL WHERE org_id = $1 AND id = $2 AND is_deleted', [orgId, id]));
      if (r.rowCount !== 1) throw new Error(`no removed account ${id}`);
    },
    async ids(kind, orgId) {
      const { rows } = await sql((c) => c.query(`SELECT id FROM ${TABLES[kind]} WHERE org_id = $1 ORDER BY id`, [orgId]));
      return rows.map((r) => r.id as string);
    },
    async mailIds(subject) {
      const { rows } = await sql((c) => c.query('SELECT id FROM platform.mail_log WHERE subject = $1 ORDER BY id', [subject]));
      return rows.map((r) => r.id as string);
    },
  },
};

// ---- the suites ---------------------------------------------------------------------------------------------------------

const STORES: Array<{ store: Store; ready: boolean; start(): Promise<void> }> = [
  { store: mongoStore, ready: Boolean(process.env.MONGO_IT_URI), start: startMongo },
  { store: pgStore, ready: haveStack, start: startPg },
];

/** Registers `body` once per store, as `<title> on mongo` and `<title> on pg`. */
export function describeStores(title: string, body: (s: Store) => void): void {
  for (const { store, ready, start } of STORES) {
    (ready ? describe : describe.skip)(`${title} on ${store.kind}`, function () {
      this.timeout(180_000);
      before(async () => {
        await start();
        // the repositories and the janitor's organisation walk reach the identity port through the registry
        setIdentityPort(store.kind === 'pg' ? pgPort : new MongoIdentityPort());
      });
      after(() => {
        setIdentityPort();
      });
      body(store);
    });
  }
}

/**
 * One case of the contract. `known` names the stores known to break it (`'<id>: <reason>'`): there the case must still fail
 * an assertion, and passing is reported as a failure so the entry gets removed.
 */
export function contract(s: Store, title: string, fn: () => Promise<void>, known: Partial<Record<StoreKind, string>> = {}): void {
  const gap = known[s.kind];
  if (!gap) {
    it(title, fn);
    return;
  }
  it(`${title} [known divergence ${gap}]`, async () => {
    try {
      await fn();
    } catch (e) {
      if (e instanceof AssertionError) {
        // CLEANUP_SHOW_GAPS=1 prints how each known divergence fails, to check it fails for its stated reason
        if (process.env.CLEANUP_SHOW_GAPS) console.log(`      gap ${s.kind} ${gap.split(':')[0]}: ${e.message}`);
        return;
      }
      throw e;
    }
    throw new Error(`now meets the contract on ${s.kind}: remove '${gap}' from the case`);
  });
}

/**
 * Runs a janitor task to the end (every batch, its cursor followed) with this store's repositories in the factories; the
 * summed counts. `windows` overrides retention windows in ms (a negative one puts the cutoff in the future).
 */
export async function runTask(
  s: Store,
  task: JanitorTask,
  opts: { dryRun: boolean; windows?: Record<string, number> },
): Promise<{ processed: number; deleted: number; skipped: number; failed: number }> {
  setActivityRepository(s.plain.activity);
  setConversationRepository(s.plain.conversation);
  setOAuthAppRepository(s.plain.apps);
  setOAuthTokenRepository(s.plain.tokens);
  const base = resolveDataRetention({}, {});
  const settings = { ...base, ms: { ...base.ms, ...opts.windows } };
  const sum = { processed: 0, deleted: 0, skipped: 0, failed: 0 };
  const quiet = () => undefined;
  try {
    let cursor: Record<string, unknown> = {};
    for (let batches = 0; ; batches++) {
      if (batches > 100_000) throw new Error('the cursor does not advance');
      const r = await task.runBatch({
        settings,
        task: { enabled: true, dryRun: opts.dryRun },
        cursor,
        attempts: new AttemptLedger({}, Date.now()),
        now: new Date(),
        logger: { info: quiet, warn: quiet, error: quiet, debug: quiet } as never,
      });
      for (const k of Object.keys(sum) as Array<keyof typeof sum>) sum[k] += r[k];
      if (!r.more) return sum;
      cursor = r.cursor ?? {};
    }
  } finally {
    setActivityRepository();
    setConversationRepository();
    setOAuthAppRepository();
    setOAuthTokenRepository();
  }
}

after(async () => {
  await stack?.stop();
  stack = undefined;
  if (mongo?.isConnected()) {
    await mongo.getConnection().dropDatabase();
    await mongo.destroy();
  }
  mongo = undefined;
});

export { uniq };
