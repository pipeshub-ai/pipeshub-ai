import {
  ConfigConflict,
  SecretUnavailable,
} from '../../../libs/errors/encryption.errors';
import {
  RawKv,
  compareAndSetConfig,
  decodeStored,
  updateConfig,
} from '../../../libs/secrets/updateConfig';
import { configCipher } from '../../../libs/secrets/configCipher';
import { currentReplaceGrant } from '../../../libs/secrets/replaceUnreadable';
import { randomUUID } from 'crypto';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../config/config';
import { configPaths } from '../paths/paths';

/**
 * The stored-write protocol's rollout rules for the platform settings save.
 *
 * `artifactReadGeneration` identifies the current shadow/read activation: a run minted under
 * another generation is never served. It is set by the server (never from the request body) when
 * a flag turns on, kept while one stays on, and null when both are off.
 *
 * Turning a flag on is refused (409) while an indexing member that does not write the stored
 * record by compare-and-set may be running, or while the indexing leader's membership check
 * cannot be seen: the leader publishes one entry per holder under MEMBERSHIP_DIRECTORY.
 */
export const GENERATION_KEY = 'artifactReadGeneration';
export const MEMBERSHIP_DIRECTORY =
  '/services/platform/artifactRollout/membership/';
/** An entry older than this (ms, on the checker's clock) is stale: three timer periods of 30 s. */
export const MEMBERSHIP_STALE_MS = 90_000;

const READ = 'ENABLE_ARTIFACT_READ';
const SHADOW = 'ENABLE_ARTIFACT_READ_SHADOW';

type Flags = Record<string, unknown> | undefined | null;

function flagOn(flags: Flags, name: string): boolean {
  if (!flags || typeof flags !== 'object') return false;
  return Object.entries(flags).some(
    ([key, value]) => key.toUpperCase() === name && Boolean(value),
  );
}

export function artifactFlagsOn(flags: Flags): boolean {
  return flagOn(flags, READ) || flagOn(flags, SHADOW);
}

/**
 * Whether a save needs the membership check: it turns read on, or turns shadow on from both off.
 * Read to shadow, saves that leave the flags as they are, and turning flags off are never refused.
 */
export function savePutsArtifactReadsAtRisk(
  before: Flags,
  after: Flags,
): boolean {
  if (flagOn(after, READ) && !flagOn(before, READ)) return true;
  return flagOn(after, SHADOW) && !artifactFlagsOn(before);
}

/** The generation to store: new on off to on, kept while on (re-stamped if missing), null when off. */
export function nextGeneration(
  storedGeneration: unknown,
  before: Flags,
  after: Flags,
): string | null {
  if (!artifactFlagsOn(after)) return null;
  const kept =
    typeof storedGeneration === 'string' && storedGeneration
      ? storedGeneration
      : null;
  if (artifactFlagsOn(before) && kept) return kept;
  return randomUUID();
}

export interface MembershipVerdict {
  ok: boolean;
  untagged: string[];
  reason?: 'no_entry' | 'stale' | 'untagged';
}

/**
 * An entry proves only the groups it checked: one that does not name the groups it was configured
 * to expect (an older writer), or checked fewer, proves nothing about the others.
 */
function provesEveryExpectedGroup(value: {
  groupsExpected?: unknown;
  groupsChecked?: unknown;
}): boolean {
  const { groupsExpected: expected, groupsChecked: checked } = value;
  if (
    !Array.isArray(expected) ||
    expected.length === 0 ||
    !Array.isArray(checked)
  )
    return false;
  const seen = new Set(checked.map(String));
  return expected.every((group) => seen.has(String(group)));
}

/**
 * The union over fresh entries: untagged if any fresh entry lists an untagged member, stale
 * when no fresh entry checked every group it expected, or when a group some fresh entry expects
 * was checked by none (a new leader expects a group an ex-leader's entry did not). An
 * ex-leader's clean entry cannot hide the new leader's finding.
 */
export function evaluateMembership(
  entries: unknown[],
  now: number,
  staleMs: number = MEMBERSHIP_STALE_MS,
): MembershipVerdict {
  const untagged = new Set<string>();
  const expected = new Set<string>();
  const checked = new Set<string>();
  let proven = 0;
  for (const entry of entries) {
    const value = entry as {
      checkedAt?: unknown;
      untagged?: unknown;
      groupsExpected?: unknown;
      groupsChecked?: unknown;
    } | null;
    if (!value || typeof value.checkedAt !== 'number') continue;
    if (now - value.checkedAt > staleMs) continue;
    if (provesEveryExpectedGroup(value)) proven += 1;
    if (Array.isArray(value.untagged)) {
      for (const name of value.untagged) untagged.add(String(name));
    }
    if (Array.isArray(value.groupsExpected)) {
      for (const group of value.groupsExpected) expected.add(String(group));
    }
    if (Array.isArray(value.groupsChecked)) {
      for (const group of value.groupsChecked) checked.add(String(group));
    }
  }
  if (untagged.size > 0)
    return { ok: false, untagged: [...untagged], reason: 'untagged' };
  const unchecked = [...expected].some((group) => !checked.has(group));
  if (proven === 0 || unchecked)
    return { ok: false, untagged: [], reason: 'stale' };
  return { ok: true, untagged: [] };
}

function parseEntry(raw: unknown): unknown {
  // Redis keeps a dict as a JSON string of JSON, so a string may need parsing twice.
  let value = raw;
  for (let i = 0; i < 2 && typeof value === 'string'; i += 1) {
    try {
      value = JSON.parse(value);
    } catch {
      return null;
    }
  }
  return value;
}

export async function readMembership(
  keyValueStoreService: KeyValueStoreService,
  now: number = Date.now(),
): Promise<MembershipVerdict> {
  let keys: string[];
  try {
    keys = await keyValueStoreService.listKeysInDirectory(MEMBERSHIP_DIRECTORY);
  } catch {
    return { ok: false, untagged: [], reason: 'stale' };
  }
  const entries: unknown[] = [];
  for (const key of keys) {
    try {
      entries.push(parseEntry(await keyValueStoreService.get<unknown>(key)));
    } catch {
      // An unreadable entry counts as no entry.
    }
  }
  return evaluateMembership(entries, now);
}

/**
 * The stored blob as saved (decrypted), including fields the typed reader drops, with the bytes it was read from
 * (null when nothing is stored) so a save can be a compare-and-set against them.
 */
export async function readStoredPlatformBlobWithRaw(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<{ blob: Record<string, unknown>; raw: string | null }> {
  const encrypted = await keyValueStoreService.get<string>(
    configPaths.platform.settings,
  );
  if (!encrypted) return { blob: {}, raw: encrypted ?? null };
  const cfg = loadConfigurationManagerConfig();
  // Absent is {}; stored but unreadable raises SecretUnavailable (503), so a caller never saves over it.
  const parsed = decodeStored<unknown>(
    configPaths.platform.settings,
    encrypted,
    EncryptionService.getInstance(cfg.algorithm, cfg.secretKey),
  );
  if (parsed === null || typeof parsed !== 'object') {
    throw new SecretUnavailable(
      'unknown_format',
      configPaths.platform.settings,
    );
  }
  return { blob: parsed as Record<string, unknown>, raw: encrypted };
}

/**
 * readStoredPlatformBlobWithRaw for the save: under an explicit replacement (an admin session's `replaceUnreadable`,
 * see libs/secrets/replaceUnreadable.ts) settings that cannot be read are taken as absent (`replacing`), so the save
 * starts from the request alone. Any other unreadable value still raises (503).
 */
export async function readStoredPlatformBlobForSave(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<{
  blob: Record<string, unknown>;
  raw: string | null;
  replacing: boolean;
}> {
  try {
    return {
      ...(await readStoredPlatformBlobWithRaw(keyValueStoreService)),
      replacing: false,
    };
  } catch (error) {
    if (!(error instanceof SecretUnavailable) || !currentReplaceGrant())
      throw error;
    return { blob: {}, raw: null, replacing: true };
  }
}

/**
 * Writes the platform settings only if the stored bytes are still those read (409 otherwise). A replacement goes
 * through updateConfig, which checks the grant, swaps against the unreadable bytes once and audits it; a value someone
 * saved meanwhile is theirs, a 409.
 */
export async function writePlatformSettings(
  keyValueStoreService: RawKv,
  stored: { raw: string | null; replacing: boolean },
  value: Record<string, unknown>,
): Promise<void> {
  const key = configPaths.platform.settings;
  if (!stored.replacing) {
    await compareAndSetConfig(
      keyValueStoreService,
      configCipher(),
      key,
      stored.raw,
      value,
    );
    return;
  }
  await updateConfig<Record<string, unknown>>(
    keyValueStoreService,
    configCipher(),
    key,
    (current) => {
      if (current !== null) throw new ConfigConflict(key);
      return value;
    },
    { maxAttempts: 1 },
  );
}

export async function readStoredPlatformBlob(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<Record<string, unknown>> {
  return (await readStoredPlatformBlobWithRaw(keyValueStoreService)).blob;
}
