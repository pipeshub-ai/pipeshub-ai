import * as fs from 'fs';
import * as path from 'path';
import { connectorFileSegment } from './watcher-state-store';
import type { WatchEvent } from '../watcher/replay-event-expander';

const JOURNAL_VERSION = 1;
const MAX_JOURNAL_BYTES = 10 * 1024 * 1024;
const MAX_ROTATIONS = 5;
const DEDUP_WINDOW_MS = 2000;

export type BatchStatus = 'pending' | 'failed' | 'synced' | 'quarantined';

export interface ConnectorMeta {
  connectorId?: string;
  updatedAt?: number;
  connectorName?: string;
  rootPath?: string;
  apiBaseUrl?: string;
  includeSubfolders?: boolean;
  connectorDisplayType?: string;
  syncStrategy?: 'MANUAL' | 'SCHEDULED';
  /**
   * Set when the watcher had to rebuild its snapshot from the disk alone, with
   * nothing to compare against (snapshot lost or unreadable, or the folder
   * changed). The journal then cannot say what was deleted since the server
   * last synced, so incremental pulls are refused until a full one completes.
   */
  fullSyncRequired?: boolean;
  /**
   * Which build's rules wrote this connector's history. A connector last run
   * by an older build may have records on the server that those builds left
   * wrong (see STATE_VERSION in manager.ts); one full sync puts them right.
   */
  stateVersion?: number;
}

export interface JournalCursor {
  lastAckBatchId: string | null;
  lastRecordedBatchId: string | null;
  updatedAt?: number;
}

export interface JournalBatchInput {
  batchId: string;
  timestamp: number;
  events?: WatchEvent[] | null;
  source?: string;
  replayEvents?: WatchEvent[];
}

export interface JournalRecord {
  version: number;
  connectorId: string;
  status: BatchStatus;
  attemptCount: number;
  source: string;
  fingerprint: string;
  createdAt: number;
  updatedAt: number;
  batchId: string;
  timestamp: number;
  events?: WatchEvent[];
  replayEvents?: WatchEvent[];
  lastError?: string | null;
}

export interface JournalSummary {
  pendingCount: number;
  failedCount: number;
  syncedCount: number;
  quarantinedCount: number;
  lastBatchId: string | null;
  lastAckAt: number | null;
}

export interface ReplayBatchesOptions {
  includeSynced?: boolean;
}

function eventsFingerprint(events: WatchEvent[]): string {
  const sorted = [...(events || [])].sort((a, b) => {
    const pa = `${a.path}\0${a.type}`;
    const pb = `${b.path}\0${b.type}`;
    return pa.localeCompare(pb);
  });
  // sha256 is part of the identity: without it, an edit and its revert inside
  // the dedup window fingerprint the same and the second batch is dropped,
  // leaving the backend on the wrong revision until the next full run.
  return JSON.stringify(sorted.map((e) => ({
    t: e.type, p: e.path, o: e.oldPath, s: e.size, d: e.isDirectory, h: e.sha256,
  })));
}

function ensureDir(dirPath: string): void {
  if (!fs.existsSync(dirPath)) fs.mkdirSync(dirPath, { recursive: true });
}

function readLines(filePath: string): string[] {
  if (!fs.existsSync(filePath)) return [];
  const content = fs.readFileSync(filePath, 'utf8');
  if (!content.trim()) return [];
  return content.split('\n').map((l) => l.trim()).filter(Boolean);
}

function safeParseJson<T = unknown>(line: string): T | null {
  try { return JSON.parse(line) as T; } catch { return null; }
}

function writeFileAtomic(filePath: string, content: string): void {
  const tmp = `${filePath}.tmp`;
  fs.writeFileSync(tmp, content, 'utf8');
  fs.renameSync(tmp, filePath);
}

/**
 * The path of `fileName` directly inside `baseDir`. Throws unless the resolved
 * file is a child of `baseDir` under exactly that name. The name has to match
 * because Windows reads `C:x.json` as "x.json on drive C:", so two different
 * names could otherwise reach the same file. `pathImpl` lets a test check the
 * Windows rules on any platform.
 */
export function directChildPath(
  baseDir: string,
  fileName: string,
  pathImpl: Pick<typeof path.posix, 'resolve' | 'relative' | 'dirname'> = path,
): string {
  const base = pathImpl.resolve(baseDir);
  // Safe: the check below rejects any name that does not resolve to that same name directly inside `base`.
  // nosemgrep: javascript.lang.security.audit.path-traversal.path-join-resolve-traversal.path-join-resolve-traversal
  const target = pathImpl.resolve(base, fileName);
  const rel = pathImpl.relative(base, target);
  if (!rel || rel === '..' || rel !== fileName || pathImpl.dirname(rel) !== '.') {
    throw new Error(`journal file name must stay inside the journal directory: ${JSON.stringify(fileName)}`);
  }
  return target;
}

export class LocalSyncJournal {
  private baseDir: string;

  constructor(baseDir: string) {
    this.baseDir = baseDir;
    ensureDir(this.baseDir);
  }

  /** The one place a journal file path is built. */
  private fileInBaseDir(fileName: string): string {
    return directChildPath(this.baseDir, fileName);
  }

  getJournalPath(connectorId: string): string {
    return this.fileInBaseDir(`${connectorFileSegment(connectorId)}.jsonl`);
  }

  getCursorPath(connectorId: string): string {
    return this.fileInBaseDir(`${connectorFileSegment(connectorId)}.cursor.json`);
  }

  getMetaPath(connectorId: string): string {
    // keep backward-compatible filename (non-segmented) since existing installs
    // have already written <connectorId>.meta.json
    if (/[\\/]/.test(connectorId)) throw new Error('connectorId must not contain a path separator');
    return this.fileInBaseDir(`${connectorId}.meta.json`);
  }

  /**
   * Erase every trace of a connector: meta, journal (and its rotations), and
   * cursor. Meta is what `listConnectorIds` keys off, so leaving it behind
   * after the connector is deleted means the next launch mounts a watcher for
   * something that no longer exists — and that watcher holds the sync root
   * against any new connector pointed at the same folder.
   */
  removeConnector(connectorId: string): void {
    const journalPath = this.getJournalPath(connectorId);
    const paths = [
      this.getMetaPath(connectorId),
      journalPath,
      this.getCursorPath(connectorId),
      ...Array.from({ length: MAX_ROTATIONS }, (_, i) => `${journalPath}.${i + 1}`),
    ];
    for (const p of paths) {
      try {
        if (fs.existsSync(p)) fs.unlinkSync(p);
      } catch (error) {
        console.warn(`[local-sync] could not remove ${p}:`, error);
      }
    }
  }

  listConnectorIds(): string[] {
    ensureDir(this.baseDir);
    return fs.readdirSync(this.baseDir)
      .filter((name) => name.endsWith('.meta.json'))
      .map((name) => name.replace(/\.meta\.json$/, ''));
  }

  getMeta(connectorId: string): ConnectorMeta | null {
    const p = this.getMetaPath(connectorId);
    if (!fs.existsSync(p)) return null;
    try { return JSON.parse(fs.readFileSync(p, 'utf8')) as ConnectorMeta; } catch { return null; }
  }

  setMeta(connectorId: string, meta: ConnectorMeta): ConnectorMeta {
    const p = this.getMetaPath(connectorId);
    const merged: ConnectorMeta = { connectorId, updatedAt: Date.now(), ...meta };
    writeFileAtomic(p, JSON.stringify(merged, null, 2));
    return merged;
  }

  readCursor(connectorId: string): JournalCursor {
    const p = this.getCursorPath(connectorId);
    if (!fs.existsSync(p)) return { lastAckBatchId: null, lastRecordedBatchId: null };
    try { return JSON.parse(fs.readFileSync(p, 'utf8')) as JournalCursor; } catch {
      return { lastAckBatchId: null, lastRecordedBatchId: null };
    }
  }

  writeCursor(connectorId: string, cursor: Partial<JournalCursor>): void {
    const p = this.getCursorPath(connectorId);
    writeFileAtomic(p, JSON.stringify({ updatedAt: Date.now(), ...cursor }, null, 2));
  }

  listBatches(connectorId: string): JournalRecord[] {
    return readLines(this.getJournalPath(connectorId))
      .map((l) => safeParseJson<JournalRecord>(l))
      .filter((r): r is JournalRecord => r !== null);
  }

  maybeRotate(connectorId: string): void {
    const p = this.getJournalPath(connectorId);
    if (!fs.existsSync(p)) return;
    let size = 0;
    try { size = fs.statSync(p).size; } catch { return; }
    if (size < MAX_JOURNAL_BYTES) return;

    // Drop synced batches to reduce file; keep pending+failed + quarantined (so the
    // user can still see what was poisoned after rotation).
    const batches = this.listBatches(connectorId);
    const kept = batches.filter((b) => b.status !== 'synced');
    const text = kept.map((b) => JSON.stringify(b)).join('\n');
    writeFileAtomic(p, text ? `${text}\n` : '');

    // Rotation archive
    for (let i = MAX_ROTATIONS - 1; i >= 1; i -= 1) {
      const from = `${p}.${i}`;
      const to = `${p}.${i + 1}`;
      if (fs.existsSync(from)) {
        try { fs.renameSync(from, to); } catch { /* ignore */ }
      }
    }
  }

  appendBatch(connectorId: string, batch: JournalBatchInput): JournalRecord {
    this.maybeRotate(connectorId);
    const p = this.getJournalPath(connectorId);
    const fp = eventsFingerprint(batch.events || []);
    const now = Date.now();

    // Drop if identical batch was recorded within the dedup window.
    const existing = this.listBatches(connectorId);
    const last = existing.length > 0 ? existing[existing.length - 1] : null;
    if (last && last.batchId === batch.batchId) return last;
    if (
      last &&
      last.source === (batch.source || 'live') &&
      last.fingerprint === fp &&
      Math.abs(now - (last.createdAt || 0)) <= DEDUP_WINDOW_MS
    ) {
      // Callers ignore the return value, so say it out loud — a dropped batch
      // is indistinguishable from a recorded one otherwise.
      console.log(
        `[local-sync:${connectorId}] dropped batch ${batch.batchId}: identical to ${last.batchId} within the dedup window`,
      );
      return last;
    }

    const record: JournalRecord = {
      version: JOURNAL_VERSION,
      connectorId,
      status: 'pending',
      attemptCount: 0,
      source: batch.source || 'live',
      fingerprint: fp,
      createdAt: now,
      updatedAt: now,
      batchId: batch.batchId,
      timestamp: batch.timestamp,
      ...(batch.events ? { events: batch.events } : {}),
      ...(batch.replayEvents ? { replayEvents: batch.replayEvents } : {}),
    };
    fs.appendFileSync(p, `${JSON.stringify(record)}\n`, 'utf8');
    const cursor = this.readCursor(connectorId);
    this.writeCursor(connectorId, { ...cursor, lastRecordedBatchId: record.batchId });
    return record;
  }

  updateBatchStatus(
    connectorId: string,
    batchId: string,
    status: BatchStatus,
    extra: Partial<JournalRecord> = {},
  ): void {
    const p = this.getJournalPath(connectorId);
    const batches = this.listBatches(connectorId);
    const incrementAttempt = status === 'failed';
    const next = batches.map((b): JournalRecord => {
      if (b.batchId !== batchId) return b;
      const updated: JournalRecord = {
        ...b, status, updatedAt: Date.now(), ...extra,
      };
      if (incrementAttempt) updated.attemptCount = (b.attemptCount || 0) + 1;
      return updated;
    });
    const text = next.map((b) => JSON.stringify(b)).join('\n');
    writeFileAtomic(p, text ? `${text}\n` : '');
    if (status === 'synced') {
      const cursor = this.readCursor(connectorId);
      this.writeCursor(connectorId, { ...cursor, lastAckBatchId: batchId });
    }
  }

  /**
   * Ack a run of batches in one rewrite. `updateBatchStatus` rewrites the whole
   * journal per call, so acking a page batch-by-batch is O(batches^2) on the
   * file — noticeable once a busy folder has thousands of them.
   */
  markBatchesSynced(connectorId: string, batchIds: string[]): void {
    if (batchIds.length === 0) return;
    const target = new Set(batchIds);
    const p = this.getJournalPath(connectorId);
    const now = Date.now();
    let lastSynced: string | null = null;
    const next = this.listBatches(connectorId).map((b): JournalRecord => {
      if (!target.has(b.batchId)) return b;
      lastSynced = b.batchId;
      return { ...b, status: 'synced', updatedAt: now, lastError: null };
    });
    const text = next.map((b) => JSON.stringify(b)).join('\n');
    writeFileAtomic(p, text ? `${text}\n` : '');
    if (lastSynced) {
      const cursor = this.readCursor(connectorId);
      this.writeCursor(connectorId, { ...cursor, lastAckBatchId: lastSynced });
    }
  }

  getPendingOrFailedBatches(connectorId: string): JournalRecord[] {
    return this.listBatches(connectorId).filter(
      (b) => b.status === 'pending' || b.status === 'failed'
    );
  }

  /** Non-synced batches: pending + failed + quarantined. Used by REPLACE full-sync to retire stale history. */
  getNonSyncedBatches(connectorId: string): JournalRecord[] {
    return this.listBatches(connectorId).filter((b) => b.status !== 'synced');
  }

  /**
   * Returns batches to replay. Matches CLI's `readReplayableWatchBatches`:
   * - default: only `pending` + `failed` (incremental resync; quarantined batches are skipped)
   * - { includeSynced: true }: every non-quarantined batch in the journal (full resync)
   */
  getReplayableBatches(connectorId: string, opts?: ReplayBatchesOptions): JournalRecord[] {
    const all = this.listBatches(connectorId);
    if (opts && opts.includeSynced === true) {
      return all.filter((b) => b.status !== 'quarantined');
    }
    return all.filter((b) => b.status === 'pending' || b.status === 'failed');
  }

  getSummary(connectorId: string): JournalSummary {
    const batches = this.listBatches(connectorId);
    let pendingCount = 0;
    let failedCount = 0;
    let syncedCount = 0;
    let quarantinedCount = 0;
    let lastBatchId: string | null = null;
    let lastAckAt: number | null = null;
    for (const b of batches) {
      lastBatchId = b.batchId || lastBatchId;
      if (b.status === 'pending') pendingCount += 1;
      if (b.status === 'failed') failedCount += 1;
      if (b.status === 'quarantined') quarantinedCount += 1;
      if (b.status === 'synced') {
        syncedCount += 1;
        lastAckAt = Math.max(lastAckAt || 0, b.updatedAt || 0);
      }
    }
    return { pendingCount, failedCount, syncedCount, quarantinedCount, lastBatchId, lastAckAt };
  }
}
