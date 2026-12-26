/**
 * Follow mode (migration design section 4): MongoDB change streams, `client.watch()` over the API and Slack databases with
 * `fullDocument: 'updateLookup'`. Every event is applied unconditionally in stream order (an upsert replaces all of a
 * document's rows in one unit, a delete removes them), only once its cluster time is at or below the majority commit point, and
 * the resume token is saved after each applied batch. Opened before the bulk copy (`follow start`), so nothing between is missed.
 *
 * For real use it also: measures its lag (an alarm in the job state and the log above `MIGRATE_LAG_ALARM_MS`, default 60 s);
 * recovers when the saved token has fallen out of the oplog (a fresh token, then a full compare and an id-diff repair, repeated
 * until clean); can run until a marker document it wrote has come through the stream (everything written before the marker has
 * then been applied: the final catch-up of the freeze); and counts the application's events after the freeze (the flip needs zero).
 */
import { ChangeStream, ChangeStreamDocument, Timestamp } from 'mongodb';
import {
  deleteDocs,
  deleteUnclaimedRows,
  liveEvents,
  replaceDocs,
} from './apply';
import { Log } from './bulk';
import type { DocDiff } from './compare';
import { MAPPINGS, isMapped } from './mapping';
import type { CollectionMapping } from './mapping/types';
import { syncAllCredentials, syncCredentials } from './credentials';
import { SLACK_LINKS, syncSlackLinks } from './slack-links';
import { repair } from './repair';
import { idString } from './mongo-read';
import type { MigrationRuntime } from './runtime';
import type { JobState } from './state';
import { VerifyReport, verifyAll } from './verify';
import { carrierOfCollection, carriersOfFields } from './carry';
import {
  accountsChangedCarried,
  applyCarried,
  resyncCarried,
} from './carry/run';
import { carryMongo, carryPg } from './carry/steps';
import { dropRefusals } from './refusals';

const BY_NAME = new Map(MAPPINGS.map((m) => [m.collection, m]));

/** A carried document's id as its carrier keys it: an ObjectId as lower-case hex, a string id as it is (data key ids are case-sensitive). */
const carriedId = (id: unknown): string =>
  typeof id === 'string' ? id : String(id).toLowerCase();
const USERS = MAPPINGS.find(
  (m) => m.collection === 'users',
) as CollectionMapping;

/**
 * The credential rows of these accounts (all of them after a deleted credential), from the credentials in MongoDB. Nothing when an
 * edition replaced the credentials' mapping: its carrier follows them, and this would rewrite its rows in this build's shape.
 */
export async function syncCredentialRows(
  rt: MigrationRuntime,
  accounts: Set<string>,
  all: boolean,
): Promise<void> {
  if (!isMapped('userCredentials')) return;
  if (all) await syncAllCredentials(rt);
  else await syncCredentials(rt, accounts);
}

/** The Slack user links, written again whole from MongoDB. Nothing when an edition replaced their mapping (its carrier follows them). */
export async function syncSlackLinkRows(
  rt: MigrationRuntime,
  js: JobState,
): Promise<void> {
  if (isMapped(SLACK_LINKS)) await syncSlackLinks(rt, js);
}

/**
 * After the follow lost its place (a resume token gone from the oplog, or a resync that did not finish): every row this build derives
 * from a whole collection rather than event by event (credentials, Slack user links) is written again from MongoDB. A collection an
 * edition replaced is its carrier's (resyncCarried) and is not touched here.
 */
export async function syncDerivedRows(
  rt: MigrationRuntime,
  js: JobState,
): Promise<void> {
  await syncCredentialRows(rt, new Set(), true);
  await syncSlackLinkRows(rt, js);
}

/** Collection the migrator writes its own markers to (and the fence lives in): not application events. */
export const MARKER_COLLECTION = 'docstore_migrate_marker';

/**
 * Removes the marker documents (they are only the follower's own sync points): a finished job leaves nothing in the application database.
 * '' when they are gone (a collection already absent too); otherwise the sentence that says they are left and how to remove them.
 */
export async function clearMarkers(rt: MigrationRuntime): Promise<string> {
  try {
    await rt.db().collection(MARKER_COLLECTION).drop();
    return '';
  } catch (e) {
    if ((e as { codeName?: string }).codeName === 'NamespaceNotFound')
      return '';
    return ` The follower's markers could not be removed (${e instanceof Error ? e.message : String(e)}): drop the ${MARKER_COLLECTION} collection by hand.`;
  }
}
const FENCE_COLLECTION = 'docstore_fence';

export function watchOptions(resumeAfter?: unknown): Record<string, unknown> {
  return {
    fullDocument: 'updateLookup',
    promoteLongs: false,
    ...(resumeAfter ? { resumeAfter } : {}),
  };
}

const databases = (rt: MigrationRuntime): string[] => [
  rt.cfg.mongoDb,
  ...(rt.cfg.slackDb ? [rt.cfg.slackDb] : []),
];

function openStream(rt: MigrationRuntime, resume?: unknown): ChangeStream {
  return rt.mongo.watch(
    [{ $match: { 'ns.db': { $in: databases(rt) } } }],
    watchOptions(resume),
  );
}

/** The majority commit point (cluster time) of the replica set. */
export async function majorityPoint(
  rt: MigrationRuntime,
): Promise<Timestamp | null> {
  const s = await rt.mongo.db('admin').command({ replSetGetStatus: 1 });
  return (s.optimes?.lastCommittedOpTime?.ts as Timestamp | undefined) ?? null;
}

/** Server error codes of a change stream that cannot be resumed: history lost (286), fatal (280), resume token not found (260/261/ 40585). */
const HISTORY_LOST = new Set([280, 286, 260, 261, 40585]);
export const isHistoryLost = (e: unknown): boolean => {
  const x = e as { code?: number; message?: string } | null;
  return (
    HISTORY_LOST.has(x?.code ?? -1) ||
    /resume token was not found|may no longer be in the oplog/i.test(
      x?.message ?? '',
    )
  );
};

/** Saves a resume token that is "now", before the copy starts. `force` replaces a token that exists (after history was lost). */
export async function followStart(
  rt: MigrationRuntime,
  js: JobState,
  force = false,
): Promise<void> {
  if (!force && js.progress.follow?.resumeToken) return;
  const stream = openStream(rt);
  try {
    await stream.tryNext();
    js.progress.follow = {
      resumeToken: stream.resumeToken ?? null,
      appliedUntil: null,
      events: js.progress.follow?.events ?? 0,
      ...(js.progress.follow?.resyncs
        ? { resyncs: js.progress.follow.resyncs }
        : {}),
    };
    await js.checkpoint();
  } finally {
    await stream.close();
  }
}

export interface FollowOptions {
  /** Stop after the stream has been idle this long (final catch-up, tests). 0: run until `stop` is aborted. */
  untilIdleMs: number;
  stop?: AbortSignal;
  log: Log;
  /** Lag above which the alarm is raised (default `MIGRATE_LAG_ALARM_MS`, 60 s, from the config). */
  alarmMs?: number;
  /** Return once the event for this marker `_id` has been applied (the marker was written to MARKER_COLLECTION). */
  untilMarker?: string;
  /**
   * Count the events of the application after this cluster time (the fence's own and the markers are not counted). An event within
   * `stragglerSeconds` of it is a write admitted just before the freeze took hold (the wrapper trusts an `active` answer for a moment):
   * it is applied and counted as a straggler. A later one means the freeze leaked.
   */
  watchAfter?: Timestamp;
  stragglerSeconds?: number;
  /** Called with the ids of every applied document (collection -> ids): the incremental verify's worklist. */
  onApplied?: (collection: string, ids: string[]) => void;
  /** Return when the stream is idle and the majority point has reached this time. */
  untilTime?: Timestamp;
}

export interface FollowResult {
  applied: number;
  lagMs: number;
  markerSeen: boolean;
  /** Events on mapped collections later than the straggler window after `watchAfter`. */
  appEventsAfter: number;
  /** Events inside the straggler window (applied, not a violation). */
  stragglers: number;
  /** Times the saved token was lost and the copy was brought level by comparing. */
  resyncs: number;
  /** Largest lag seen, and how many batches were above the alarm limit. */
  maxLagMs: number;
  alarms: number;
}

/**
 * What a change event means for the copy: the document to write, or that it is gone. An update can arrive without its full document
 * (a change of the shard key, or the document was deleted before the lookup ran): the document is read again by its key, so the row is
 * written from what MongoDB holds now, or removed when nothing is there.
 */
export async function resolveChange(
  rt: MigrationRuntime,
  e: ChangeStreamDocument<Record<string, unknown>>,
): Promise<{ op: 'upsert'; doc: Record<string, unknown> } | { op: 'delete' }> {
  if (e.operationType === 'delete') return { op: 'delete' };
  const full = 'fullDocument' in e ? e.fullDocument : undefined;
  if (full) return { op: 'upsert', doc: full };
  const ns = (e as unknown as { ns: { db: string; coll: string } }).ns;
  const key = (e as { documentKey: { _id: unknown } }).documentKey._id;
  const now = await rt.mongo
    .db(ns.db)
    .collection(ns.coll)
    .findOne({ _id: key } as never, { promoteLongs: false });
  return now ? { op: 'upsert', doc: now } : { op: 'delete' };
}

type Apply = {
  m: CollectionMapping;
  upserts: Map<string, unknown>;
  deletes: Set<string>;
};

const lagOf = (t: Timestamp | undefined): number =>
  t ? Math.max(0, Date.now() - t.t * 1000) : 0;

/** Brings the copy level after the saved token has fallen out of the oplog: new token, full compare, repair, until clean. */
export async function resync(
  rt: MigrationRuntime,
  js: JobState,
  log: Log,
): Promise<void> {
  log('follow_history_lost', {
    m: 'the saved resume token is no longer in the oplog: starting again from now and comparing everything',
  });
  await followStart(rt, js, true);
  // the new position is saved before the compare; until the compare ends clean the next run must compare again, not follow on
  if (js.progress.follow) js.progress.follow.needsResync = true;
  await js.checkpoint();
  await syncDerivedRows(rt, js);
  // the carriers' rows are written again from what MongoDB holds now: the events in between, deletes included, are not known
  await resyncCarried(carryPg(rt, js), carryMongo(rt));
  let last: VerifyReport | undefined;
  for (let pass = 1; pass <= 5; pass++) {
    const diffs = new Map<string, DocDiff[]>();
    const rep = await verifyAll(rt, {
      log,
      onDiff: (c, d) => {
        const list = diffs.get(c) ?? [];
        list.push(d);
        diffs.set(c, list);
      },
    });
    last = rep;
    if (diffs.size === 0 && rep.ok) {
      last = undefined;
      break;
    }
    if (pass === 5) break;
    const r = await repair(rt, diffs, log);
    log('follow_repaired', { pass, ...r });
    // nothing was written: another pass would find the same, and a check that has no differences to repair cannot be repaired here
    if (r.replaced + r.deleted === 0) break;
  }
  if (last)
    throw new Error(
      `the copy could not be brought level after the lost resume token: ${String(last.diffs)} differing documents; failed checks: ${
        [
          ...last.global.filter((g) => !g.ok).map((g) => g.name),
          ...(last.isolation?.failures ?? []),
          ...last.collections
            .filter((c) => c.diffCount > 0)
            .map((c) => c.collection),
          ...last.carried
            .filter((c) => !c.ok)
            .map((c) => `${c.carrier}:${c.collection}`),
        ].join(', ') || 'none named'
      }. Read the verify report, fix the cause and run follow again (it compares again first)`,
    );
  if (js.progress.follow) {
    js.progress.follow.resyncs = (js.progress.follow.resyncs ?? 0) + 1;
    delete js.progress.follow.needsResync;
  }
  await js.checkpoint();
}

export async function follow(
  rt: MigrationRuntime,
  js: JobState,
  o: FollowOptions,
): Promise<FollowResult> {
  if (!js.progress.follow?.resumeToken)
    throw new Error('no resume token: run `follow start` before the copy');
  const alarmMs = o.alarmMs ?? rt.cfg.lagAlarmMs;
  // an earlier resync that did not end clean is finished first
  const unfinished = js.progress.follow.needsResync === true;
  if (unfinished) await resync(rt, js, o.log);
  const res: FollowResult = {
    applied: 0,
    lagMs: 0,
    markerSeen: false,
    appEventsAfter: 0,
    stragglers: 0,
    resyncs: unfinished ? 1 : 0,
    maxLagMs: 0,
    alarms: 0,
  };
  let idleSince = Date.now();
  let lastAlarm = 0;
  let stream = openStream(rt, js.progress.follow.resumeToken);
  const reopen = async (): Promise<void> => {
    await stream.close().catch(() => undefined);
    stream = openStream(rt, js.progress.follow?.resumeToken);
  };
  try {
    while (!o.stop?.aborted) {
      const batch: Array<ChangeStreamDocument<Record<string, unknown>>> = [];
      try {
        const first = await stream.tryNext();
        if (first) {
          batch.push(first);
          for (let i = 0; i < 499; i++) {
            const n = await stream.tryNext();
            if (!n) break;
            batch.push(n);
          }
        }
      } catch (e) {
        if (!isHistoryLost(e)) throw e;
        await stream.close().catch(() => undefined);
        await resync(rt, js, o.log);
        res.resyncs += 1;
        stream = openStream(rt, js.progress.follow.resumeToken);
        continue;
      }
      if (batch.length === 0) {
        res.lagMs = 0;
        if (js.progress.follow.lagMs) {
          js.progress.follow.lagMs = 0;
          delete js.progress.follow.alarm;
        }
        const point =
          o.untilTime && (await majorityPoint(rt).catch(() => null));
        if (o.untilTime && point && !point.lessThan(o.untilTime)) break;
        if (o.untilIdleMs > 0 && Date.now() - idleSince >= o.untilIdleMs) break;
        await new Promise((r) => setTimeout(r, 200));
        continue;
      }
      idleSince = Date.now();
      // majority only: hold events past the majority commit point (the stream keeps them; our token stays behind)
      const point = await majorityPoint(rt).catch(() => null);
      const ready = point
        ? batch.filter((e) => !(e.clusterTime as Timestamp).greaterThan(point))
        : batch;
      const held = ready.length < batch.length;
      if (held) {
        o.log('follow_holding', { held: batch.length - ready.length });
        if (ready.length === 0) {
          await new Promise((r) => setTimeout(r, 500));
          await reopen();
          continue;
        }
      }
      // one entry per collection in the batch: the last event for a document wins, and a batch is applied in two phases (deletes
      // children first, then writes parents first), so a batch of 500 events is a handful of units, not 500
      const pending = new Map<CollectionMapping, Apply>();
      // a carried collection (no mapping): the last event for a document wins, as for the mapped ones
      const carried = new Map<
        string,
        { upserts: Map<string, unknown>; deletes: Set<string> }
      >();
      const credentials: string[] = [];
      let credentialDeleted = false;
      let slackLinksChanged = false;
      const flush = async (): Promise<void> => {
        const todo = MAPPINGS.filter((m) => pending.has(m));
        const users = pending.get(USERS);
        for (const m of [...todo].reverse()) {
          const c = pending.get(m) as Apply;
          if (c.deletes.size) {
            const ids = [...c.deletes];
            // the event carries only the id: on a folded table the rows under it that are none of the documents still copied there are
            // the deleted ones (read from MongoDB before the transaction opens)
            const live = m.tableId ? await liveEvents(rt, m, ids) : null;
            await rt.jobs(async (_tx, k) => {
              if (live) await deleteUnclaimedRows(k, m, ids, live);
              else await deleteDocs(k, m, ids);
              // a deleted document is no longer one the copy refused
              await dropRefusals(k, m.collection, ids);
            });
          }
        }
        for (const m of todo) {
          const c = pending.get(m) as Apply;
          if (c.upserts.size) await replaceDocs(rt, m, [...c.upserts.values()]);
          // the fields a carrier keeps elsewhere (the coding-engine choices of a user, an org, a chat) follow their document
          await applyCarried(
            carryPg(rt, js),
            carryMongo(rt),
            m.collection,
            [...c.upserts.values()] as never[],
            [...c.deletes],
            carriersOfFields(m.collection),
          );
          o.onApplied?.(m.collection, [...c.upserts.keys(), ...c.deletes]);
        }
        for (const [coll, c] of carried) {
          await applyCarried(
            carryPg(rt, js),
            carryMongo(rt),
            coll,
            [...c.upserts.values()] as never[],
            [...c.deletes],
          );
          o.onApplied?.(coll, [...c.upserts.keys(), ...c.deletes]);
        }
        carried.clear();
        // a credential row hangs on its account: written from the credentials in MongoDB for the users whose credential changed and
        // for the accounts replaced or removed in this batch (the rows of a removed account go with it)
        const accounts = new Set<string>(credentials);
        for (const id of [
          ...(users?.upserts.keys() ?? []),
          ...(users?.deletes ?? []),
        ])
          accounts.add(id);
        await syncCredentialRows(rt, accounts, credentialDeleted);
        await accountsChangedCarried(carryPg(rt, js), carryMongo(rt), [
          ...(users?.upserts.keys() ?? []),
          ...(users?.deletes ?? []),
        ]);
        if (slackLinksChanged) await syncSlackLinkRows(rt, js);
        pending.clear();
        credentials.length = 0;
        credentialDeleted = false;
        slackLinksChanged = false;
      };
      let lastTime: Timestamp | undefined;
      for (const e of ready) {
        if (!('ns' in e)) continue;
        const coll = (e.ns as { coll: string }).coll;
        lastTime = e.clusterTime;
        if (coll === MARKER_COLLECTION) {
          if (
            o.untilMarker &&
            'documentKey' in e &&
            String((e.documentKey as { _id: unknown })._id) === o.untilMarker
          )
            res.markerSeen = true;
          continue;
        }
        if (!('documentKey' in e)) continue;
        const m = BY_NAME.get(coll);
        const carrier = m ? undefined : carrierOfCollection(coll);
        if (
          o.watchAfter &&
          coll !== FENCE_COLLECTION &&
          (m || carrier) &&
          (e.clusterTime as Timestamp).greaterThan(o.watchAfter)
        ) {
          if (
            (e.clusterTime as Timestamp).t - o.watchAfter.t <=
            (o.stragglerSeconds ?? 3)
          )
            res.stragglers += 1;
          else res.appEventsAfter += 1;
        }
        if (carrier) {
          let cur = carried.get(coll);
          if (!cur) {
            cur = { upserts: new Map(), deletes: new Set() };
            carried.set(coll, cur);
          }
          const id = carriedId((e.documentKey as { _id: unknown })._id);
          const ch = await resolveChange(rt, e);
          if (ch.op === 'delete') {
            cur.upserts.delete(id);
            cur.deletes.add(id);
          } else {
            cur.deletes.delete(id);
            cur.upserts.set(id, ch.doc);
          }
          res.applied += 1;
          continue;
        }
        if (!m) continue;
        if (m.collection === 'userCredentials') {
          // a credential row is written after the batch from the user's credentials in MongoDB (see flush)
          const ch = await resolveChange(rt, e);
          if (ch.op === 'delete') credentialDeleted = true;
          else {
            const u = (ch.doc as { userId?: unknown }).userId;
            if (typeof u === 'string') credentials.push(u);
          }
          res.applied += 1;
          continue;
        }
        if (m.collection === SLACK_LINKS) {
          // a delete names only the _id, which the table does not keep: the whole (small) collection is written again after the batch
          slackLinksChanged = true;
          res.applied += 1;
          continue;
        }
        let current = pending.get(m);
        if (!current) {
          current = { m, upserts: new Map(), deletes: new Set() };
          pending.set(m, current);
        }
        const id = idString((e.documentKey as { _id: unknown })._id);
        const ch = await resolveChange(rt, e);
        if (ch.op === 'delete') {
          current.upserts.delete(id);
          current.deletes.add(id);
        } else {
          current.deletes.delete(id);
          current.upserts.set(id, ch.doc);
        }
        res.applied += 1;
      }
      await flush();
      res.lagMs = lagOf(lastTime);
      const alarm = res.lagMs > alarmMs;
      res.maxLagMs = Math.max(res.maxLagMs, res.lagMs);
      if (alarm) res.alarms += 1;
      js.progress.follow = {
        // the token is the last event applied (every event carries its own as `_id`): held events are read again from there
        resumeToken: held
          ? (ready[ready.length - 1] as { _id: unknown })._id
          : stream.resumeToken,
        appliedUntil: new Date().toISOString(),
        events: js.progress.follow.events + ready.length,
        lagMs: res.lagMs,
        ...(alarm ? { alarm: true } : {}),
        ...(js.progress.follow.resyncs
          ? { resyncs: js.progress.follow.resyncs }
          : {}),
      };
      await js.checkpoint();
      if (alarm && Date.now() - lastAlarm > 60_000) {
        lastAlarm = Date.now();
        o.log('follow_lag_alarm', {
          lagMs: res.lagMs,
          alarmMs,
          m: 'the copy is behind MongoDB by more than the alarm limit (a data node down, or a burst of writes)',
        });
      }
      o.log('follow_applied', { events: ready.length, lagMs: res.lagMs });
      if (held) {
        await new Promise((r) => setTimeout(r, 200));
        await reopen();
      }
      if (o.untilMarker && res.markerSeen) break;
    }
  } finally {
    await stream.close().catch(() => undefined);
  }
  return res;
}
