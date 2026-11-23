import crypto from 'crypto';
import os from 'os';
import { BaseError } from '../errors/base.error';
import { markClientSafe } from '../errors/reader-friendly';
import { spawnDetached } from '../context/orgContext';
import type { WriteGuard } from '../keyValueStore/keyValueStore';

/**
 * The key fence (Python's app/config/key_fence.py is the same record and rule): `/services/keyFence` holds a one-way
 * fingerprint of the SECRET_KEY this install's stored secrets are encrypted with. A process whose fingerprint differs
 * refuses every write and delete of a stored secret (KeyValueStoreService is the chokepoint), so two keys never mix in
 * one install. Each process keeps an expiring lease under `/services/keyFence/live/<fp8>/<instance>` so that the
 * recover command can see a process holding another key. Only `recover adopt-key` changes the fence.
 */
export const FENCE_KEY = '/services/keyFence';
export const LEASE_PREFIX = '/services/keyFence/live/';
export const LEASE_TTL_SECONDS = 90;
export const LEASE_RENEW_MS = 30_000;
const MESSAGE = 'pipeshub key fence v1';

export const SECRET_KEY_MISMATCH = 'SECRET_KEY_MISMATCH';

export class KeyFenced extends BaseError {
  constructor(public readonly why: string) {
    super(
      SECRET_KEY_MISMATCH,
      "This process runs with a different SECRET_KEY than the one this install's stored secrets are encrypted with, so writes are refused and two keys never mix. Restart it with the right key, or see docs/deployment/lost-secret-key-recovery.md.",
      503,
      { why },
    );
    markClientSafe(this);
  }
}

/** HMAC-SHA256(derived key, message), first 32 hex; the derived key is the hex SHA-256 of SECRET_KEY the ciphers use. */
export const fingerprintOfDerivedKey = (hexKey: string): string =>
  crypto
    .createHmac('sha256', Buffer.from(hexKey, 'hex'))
    .update(MESSAGE)
    .digest('hex')
    .slice(0, 32);

export const fingerprintOfSecret = (secret: string): string =>
  fingerprintOfDerivedKey(
    crypto.createHash('sha256').update(secret).digest('hex'),
  );

/** This process's fingerprint, or undefined when it holds no SECRET_KEY (then it encrypts nothing either). */
export const processFingerprint = (): string | undefined => {
  const secret = process.env.SECRET_KEY;
  return secret ? fingerprintOfSecret(secret) : undefined;
};

export type FenceRecord =
  { state: 'absent' } | { state: 'ok'; fp: string } | { state: 'invalid' };

/** The fence as stored; anything but a version-1 record with a 32-hex fingerprint is invalid (refuse, never absent). */
export const parseFence = (raw: unknown): FenceRecord => {
  if (raw === null || raw === undefined) return { state: 'absent' };
  let value: unknown = raw;
  try {
    if (typeof value === 'string') value = JSON.parse(value);
    if (typeof value === 'string') value = JSON.parse(value);
  } catch {
    return { state: 'invalid' };
  }
  const record = value as { v?: unknown; fp?: unknown } | null;
  if (
    !record ||
    typeof record !== 'object' ||
    record.v !== 1 ||
    typeof record.fp !== 'string' ||
    !/^[0-9a-f]{32}$/.test(record.fp)
  )
    return { state: 'invalid' };
  return { state: 'ok', fp: record.fp };
};

let fenceSeen = false;

/**
 * Refuses (KeyFenced) unless the install's fence names this process's key; an absent fence is allowed until seen.
 * Answers the fence exactly as stored, as a write guard, so the write that follows compares it in the same store
 * operation (a fence moved between this check and the write stops the write); undefined when there is nothing to
 * compare (no SECRET_KEY, or an install with no fence yet).
 */
export const assertKeyFence = async <T = unknown>(
  get: (key: string) => Promise<T | null | undefined>,
  fingerprint: string | undefined = processFingerprint(),
): Promise<WriteGuard<T> | undefined> => {
  if (!fingerprint) return undefined;
  const raw = await get(FENCE_KEY);
  const record = parseFence(raw);
  if (record.state === 'absent') {
    if (fenceSeen) throw new KeyFenced('the key fence disappeared');
    return undefined;
  }
  if (record.state === 'invalid')
    throw new KeyFenced('the key fence cannot be read');
  fenceSeen = true;
  if (record.fp !== fingerprint)
    throw new KeyFenced('the key fence names another key');
  return { key: FENCE_KEY, value: raw as T };
};

/** For tests: forget that a fence was seen. */
export const resetKeyFenceMemory = (): void => {
  fenceSeen = false;
};

export const leaseKey = (fp: string, instance: string): string =>
  `${LEASE_PREFIX}${fp.slice(0, 8)}/${instance}`;

export const instanceId = (service: string): string =>
  `${service}-${os.hostname()}-${process.pid}`;

/** Renews this process's lease until the returned stop function is called. A failed renewal is retried next time. */
export const keepKeyFenceLease = (
  setWithExpiry: (
    key: string,
    value: string,
    ttlSeconds: number,
  ) => Promise<void>,
  service: string,
  onError: (error: unknown) => void = () => undefined,
): (() => void) => {
  const fp = processFingerprint();
  if (!fp) return () => undefined;
  const key = leaseKey(fp, instanceId(service));
  const renew = (): void => {
    try {
      setWithExpiry(
        key,
        JSON.stringify({ fp8: fp.slice(0, 8), at: new Date().toISOString() }),
        LEASE_TTL_SECONDS,
      ).catch(onError);
    } catch (error) {
      onError(error); // a lease is best effort: recover treats a missing one as "not running"
    }
  };
  // Process-wide, never any request's org: started outside every org context.
  return spawnDetached(() => {
    renew();
    const timer = setInterval(renew, LEASE_RENEW_MS);
    timer.unref();
    return () => clearInterval(timer);
  });
};
