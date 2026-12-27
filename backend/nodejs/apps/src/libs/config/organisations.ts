/**
 * How many organisations the document store holds, read before the app has connected to anything: the empty-Redis guard
 * needs it to tell a new install from one that lost its settings. Writes nothing, and connects as the app itself does
 * (the same URL, client options and, on PostgreSQL, the same wait for the migrations).
 */
import {
  PgRuntime,
  configurePg,
  createPgPool,
  pgRuntime,
  waitForSchema,
} from '../db';
import { MONGO_DB_NAME } from '../enums/db.enum';
import { schemaRequirements } from '../repositories/doc-store';
import { getOrgRepository } from '../repositories/org';
import { countLiveOrgsAt } from '../repositories/org/mongo';
import { docStore, fallbackList } from '../repositories/store-select';
import { appMongoConnectOptions } from '../services/mongo.service';

export async function countLiveOrganisations(
  env: NodeJS.ProcessEnv = process.env,
): Promise<number> {
  return docStore(env) === 'postgres' && !fallbackList(env).has('org')
    ? countOnPostgres(env)
    : countOnMongo(env);
}

async function countOnMongo(env: NodeJS.ProcessEnv): Promise<number> {
  if (!env.MONGO_URI) throw new Error('MONGO_URI is not set');
  return countLiveOrgsAt(env.MONGO_URI, appMongoConnectOptions(MONGO_DB_NAME));
}

async function countOnPostgres(env: NodeJS.ProcessEnv): Promise<number> {
  // a running app has its runtime already, which must be left as it is
  try {
    pgRuntime();
    return await getOrgRepository().countLive();
  } catch (error) {
    if (!/not configured/.test((error as Error).message)) throw error;
  }
  if (!env.PG_NODE_URL) throw new Error('PG_NODE_URL is not set');
  const pool = createPgPool({
    connectionString: env.PG_NODE_URL,
    service: 'node',
    version: env.APP_VERSION ?? 'dev',
    max: 1,
  });
  try {
    const runtime = new PgRuntime({
      pool,
      defaultService: 'node',
      pooler: (env.PG_POOLER as 'pgbouncer_txn' | undefined) ?? 'pgbouncer_txn',
    });
    await waitForSchema(runtime, schemaRequirements());
    configurePg(runtime);
    try {
      return await getOrgRepository().countLive();
    } finally {
      configurePg(undefined);
    }
  } finally {
    await pool.end();
  }
}
