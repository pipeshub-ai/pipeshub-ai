import {
  EXTRA_FEATURE_FLAG_SAFE_VALUES,
  EXTRA_UNENCRYPTED_KEYS,
} from '../../edition';
import { SECRET_KEY_REGISTRY_JSON } from './secretKeyRegistry.generated';

/** The shapes a legacy encrypted value under a plain key must decrypt to (registry legacyEncryptedPlain). */
export type LegacyShape =
  | 'migrationFlag'
  | 'strategyName'
  | 'requeueRecord'
  | 'requeueOutboxEntry'
  | 'serviceAccountKindState'
  | 'importLedger'
  | 'appliedLedger';

/**
 * Which configuration keys hold secrets: every key the encrypted stores encrypt, i.e. every key except the plaintext
 * ones. Answers from the shared registry, exactly as backend/python/app/config/secret_keys.py does.
 */

interface SecretKeyRegistry {
  featureFlags: Record<string, { safe: boolean | 'refuse' }>;
  legacyEncryptedPlain: Record<string, LegacyShape>;
  globalKeys: string[];
  unencryptedKeys: string[];
  unencryptedPrefixes: string[];
  legacyPlaintextKeys: string[];
  componentSealedKeys: string[];
  recoverySecretFields: Record<string, string[]>;
  recoveryDeletableKeys: string[];
  bootKeys: Record<
    string,
    {
      readBy: string[];
      regenerable: 'generated' | 'env' | 'no';
      env?: string[];
      effect?: string;
    }
  >;
}

/** The shared registry (backend/config/secret_key_registry.json, embedded by scripts/gen_secret_key_registry.py). */
export const SECRET_KEY_REGISTRY = JSON.parse(
  SECRET_KEY_REGISTRY_JSON,
) as SecretKeyRegistry;

/**
 * The shared registry's `unencryptedKeys` plus the plain keys this build adds (`EXTRA_UNENCRYPTED_KEYS`, an
 * extension point). An extra key must be an unscoped path the shared registry does not already classify (plain,
 * legacy-plaintext or component-sealed): one key has one class, listed in one place. Python's
 * `merged_unencrypted_keys` is the same rule.
 */
export function mergedUnencryptedKeys(
  extra: readonly string[],
): readonly string[] {
  const refused = extra
    .filter(
      (key) =>
        !key.startsWith('/') ||
        SECRET_KEY_REGISTRY.unencryptedKeys.includes(key) ||
        SECRET_KEY_REGISTRY.unencryptedPrefixes.some((prefix) =>
          key.startsWith(prefix),
        ) ||
        SECRET_KEY_REGISTRY.legacyPlaintextKeys.includes(key) ||
        SECRET_KEY_REGISTRY.componentSealedKeys.includes(key),
    )
    .sort();
  if (refused.length > 0)
    throw new Error(
      `plain keys this build adds must be unscoped paths the shared registry does not classify: ${refused.join(', ')}`,
    );
  return [...SECRET_KEY_REGISTRY.unencryptedKeys, ...extra];
}

export const UNENCRYPTED_KEYS: readonly string[] = mergedUnencryptedKeys(
  EXTRA_UNENCRYPTED_KEYS,
);

export const UNENCRYPTED_PREFIXES: readonly string[] =
  SECRET_KEY_REGISTRY.unencryptedPrefixes;

/** Keys released builds wrote as plaintext although the stores encrypt them; re-encrypted once at startup. */
export const LEGACY_PLAINTEXT_KEYS: readonly string[] =
  SECRET_KEY_REGISTRY.legacyPlaintextKeys;

/**
 * Documents Node seals for a sandbox-plane component under that component's own key (Python's
 * component_key.COMPONENT_DOCUMENTS); the stores still encrypt them, but SECRET_KEY never opens them.
 */
export const COMPONENT_SEALED_KEYS: readonly string[] =
  SECRET_KEY_REGISTRY.componentSealedKeys;

/**
 * The exact plain keys released builds wrote encrypted, with the shape their decrypted value must have: only there is
 * stored ciphertext read through the cipher, and only when it decrypts to that shape. A `*` segment matches one path
 * segment; there are no prefixes, so no other key under `/migrations/` qualifies. Under every other plain key a value
 * is returned as stored, so ciphertext copied there never reads as plaintext.
 */
export const LEGACY_ENCRYPTED_PLAIN: Readonly<Record<string, LegacyShape>> =
  SECRET_KEY_REGISTRY.legacyEncryptedPlain;

/** Keys every edition keeps install-wide: the key fence and its leases, the recovery audit and quarantine records. */
export const GLOBAL_KEYS: readonly string[] = SECRET_KEY_REGISTRY.globalKeys;

const STRATEGY_NAME = /^[a-z][a-z0-9_]{0,40}$/;

/** `pattern` names `path`: equal segment counts, and each `*` segment matches one non-empty segment. */
const patternMatches = (pattern: string, path: string): boolean => {
  const patternParts = pattern.split('/');
  const parts = path.split('/');
  return (
    patternParts.length === parts.length &&
    patternParts.every(
      (want, i) => (want === '*' && parts[i] !== '') || want === parts[i],
    )
  );
};

/** The shape of the entry that names `key` exactly or through `*` segments (Python's _legacy_shape). */
const legacyShape = (key: string): LegacyShape | undefined => {
  const path = unscopedPath(key);
  if (Object.prototype.hasOwnProperty.call(LEGACY_ENCRYPTED_PLAIN, path))
    return LEGACY_ENCRYPTED_PLAIN[path];
  for (const [pattern, shape] of Object.entries(LEGACY_ENCRYPTED_PLAIN)) {
    if (pattern.split('/').includes('*') && patternMatches(pattern, path))
      return shape;
  }
  return undefined;
};

/** Whether a plain key may hold legacy ciphertext at all (Python's _legacy_shape). */
export const mayHoldLegacyCiphertext = (key: string): boolean =>
  legacyShape(key) !== undefined;

const isInt = (v: unknown): boolean =>
  typeof v === 'number' && Number.isInteger(v);
const isStrList = (v: unknown): boolean =>
  Array.isArray(v) && v.every((x) => typeof x === 'string');

/** Records released builds wrote encrypted under `/migrations/` that are not done flags (Python's _LEGACY_RECORD_SHAPES). */
const RECORD_SHAPES: Partial<
  Record<LegacyShape, (v: Record<string, unknown>) => boolean>
> = {
  requeueRecord: (v) => isInt(v.version) && isInt(v.requeued),
  requeueOutboxEntry: (v) =>
    typeof v.orgId === 'string' &&
    typeof v.connectorId === 'string' &&
    isStrList(v.ids) &&
    typeof v.sent === 'boolean',
  serviceAccountKindState: (v) => isInt(v.version) && isStrList(v.userIds),
  importLedger: (v) =>
    typeof v.migration === 'string' && Array.isArray(v.imported),
  appliedLedger: (v) =>
    typeof v.migration === 'string' && Array.isArray(v.applied),
};

const isRecord = (v: unknown): v is Record<string, unknown> =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

/** Whether `value` has the shape a legacy encrypted value under `key` must decrypt to (Python's has_legacy_shape). */
export const hasLegacyShape = (key: string, value: unknown): boolean => {
  const shape = legacyShape(key);
  if (shape === 'migrationFlag')
    return (
      value === true || (isRecord(value) && typeof value.done === 'boolean')
    );
  if (shape === 'strategyName')
    return typeof value === 'string' && STRATEGY_NAME.test(value);
  const check = shape === undefined ? undefined : RECORD_SHAPES[shape];
  return check !== undefined && isRecord(value) && check(value);
};

/**
 * What enforcement uses for a platform feature flag while the stored settings cannot be read: false for a capability,
 * true for a restriction, 'refuse' when the gated operation must not run either way. An unlisted flag is 'refuse'
 * (fail closed). Python's flag_safe_value is the same table (`featureFlagSafeValues`).
 */
export const flagSafeValue = (flag: string): boolean | 'refuse' =>
  featureFlagSafeValues()[flag.toUpperCase()]?.safe ?? 'refuse';

let mergedFeatureFlags: SecretKeyRegistry['featureFlags'] | undefined;

/**
 * The shared registry's `featureFlags` plus the flags this build defines (`EXTRA_FEATURE_FLAG_SAFE_VALUES` in
 * `edition.ts`). A build flag that repeats a shared one is a build error: one flag has one safe value.
 */
export function featureFlagSafeValues(): SecretKeyRegistry['featureFlags'] {
  if (mergedFeatureFlags) return mergedFeatureFlags;
  const repeated = Object.keys(EXTRA_FEATURE_FLAG_SAFE_VALUES).filter((flag) =>
    Object.prototype.hasOwnProperty.call(
      SECRET_KEY_REGISTRY.featureFlags,
      flag,
    ),
  );
  if (repeated.length > 0)
    throw new Error(
      `feature flags listed twice (shared registry and edition): ${repeated.sort().join(', ')}`,
    );
  mergedFeatureFlags = {
    ...SECRET_KEY_REGISTRY.featureFlags,
    ...EXTRA_FEATURE_FLAG_SAFE_VALUES,
  };
  return mergedFeatureFlags;
}

export type KeyClass =
  'plain' | 'secret' | 'legacy-plaintext' | 'component-sealed';

// `[\s\S]` rather than `.` with the `s` flag (the build targets ES2016): any character, line terminators included,
// exactly as Python's re.DOTALL fullmatch.
const SCOPED = /^[^/]+(\/(?:services|migrations)\/[\s\S]*)$/;

// Control characters (C0, DEL, C1) and the Unicode line and paragraph separators: never part of a key name.
// eslint-disable-next-line no-control-regex
const FORBIDDEN_KEY_CHARS = /[\u0000-\u001f\u007f-\u009f\u2028\u2029]/;

/** A configuration key name holding a control or line-terminator character; refused before any store call. */
export class InvalidConfigKey extends Error {
  constructor(key: string) {
    super(
      `configuration key ${JSON.stringify(key)} contains a control character`,
    );
    this.name = 'InvalidConfigKey';
  }
}

/** `key` unchanged, or InvalidConfigKey: the two languages could otherwise classify it differently. */
export const checkKeyName = (key: string): string => {
  if (typeof key !== 'string' || FORBIDDEN_KEY_CHARS.test(key))
    throw new InvalidConfigKey(key);
  return key;
};

/**
 * `<orgId>/services/smtp` -> `/services/smtp` (and `<orgId>/migrations/x` -> `/migrations/x`): an org-scoped key is
 * judged by its unscoped path. Python's unscoped_path is the same rule; a shared test pins it.
 */
export const unscopedPath = (key: string): string => {
  const match = SCOPED.exec(key);
  return match?.[1] ?? key;
};

/** The organisation an org-scoped key belongs to (`<orgId>/services/...`), or undefined for an unscoped key. */
export const keyOrg = (key: string): string | undefined =>
  SCOPED.test(key) ? key.split('/', 1)[0] : undefined;

/** Whether a recovery granted to `orgId` may act on `key`: an org-scoped key must be that org's own. */
export const orgMatches = (key: string, orgId: string | undefined): boolean => {
  const owner = keyOrg(key);
  return owner === undefined || owner === orgId;
};

/**
 * How the stores hold a key: plain JSON, secret (encrypted), or legacy-plaintext (encrypted, but released builds wrote
 * it plain). The one rule both languages use (backend/config/secret_key_classification_cases.json).
 */
export const classify = (key: string): KeyClass => {
  const path = unscopedPath(key);
  if (
    UNENCRYPTED_KEYS.includes(path) ||
    UNENCRYPTED_PREFIXES.some((prefix) => path.startsWith(prefix))
  )
    return 'plain';
  if (LEGACY_PLAINTEXT_KEYS.includes(path)) return 'legacy-plaintext';
  if (COMPONENT_SEALED_KEYS.includes(path)) return 'component-sealed';
  return 'secret';
};

/**
 * The only keys an admin may replace while their stored value is unreadable (explicit recovery, see
 * replaceUnreadable.ts), with the fields the replacement must supply fresh. Any other key keeps answering 503. Mirrors
 * the shared registry; a test checks it. Grammar (same in Python's secret_keys.py):
 *
 *  - key: an unscoped key path; a `*` segment matches exactly one path segment (`/services/connectors/*` + `/config`).
 *  - field: dotted path (a key that stores a list starts with `[]` / `[k=a|b]`: the stored list itself), each segment `name` | `name[]` | `name[k=a|b]`; the head `*` stands for every list-valued member
 *    of an object (`*[]`, `*[provider=a|b]`).
 *      `name`          an object member; it must be a non-empty string (a missing member is a problem);
 *      `name[]`        every element of the list at `name` (the list must exist; an empty list requires nothing);
 *      `name[k=a|b]`   only the elements whose member `k` is one of `a`, `b` (`[k=a,j=c]`: all conditions hold);
 *      as the LAST segment a filter is an assertion: every element must have `k` in `a|b`, so an element of a kind the
 *      table does not know is refused instead of passing unchecked.
 */
export const RECOVERY_SECRET_FIELDS: Readonly<
  Record<string, readonly string[]>
> = SECRET_KEY_REGISTRY.recoverySecretFields;

/**
 * Per-instance records with no replace path (a server-generated id): an admin may delete one while it is unreadable,
 * under the same grant as a replacement, then recreate it. Same key grammar as above. Today only Python stores these
 * (MCP server instances; Python's ConfigurationService.delete_unreadable_config does the compare-and-delete); Node
 * proxies the request unchanged.
 */
export const RECOVERY_DELETABLE_KEYS: readonly string[] =
  SECRET_KEY_REGISTRY.recoveryDeletableKeys;

/** What the config routes show in place of a stored secret (CONFIG_SECRET_PLACEHOLDER and Python's REDACTED_PLACEHOLDER). */
export const MASK_PLACEHOLDERS: readonly string[] = [
  '*'.repeat(16),
  '\u2022'.repeat(8),
];

const containsPlaceholder = (value: unknown): boolean => {
  if (typeof value === 'string') return MASK_PLACEHOLDERS.includes(value);
  if (Array.isArray(value)) return value.some(containsPlaceholder);
  if (value && typeof value === 'object') {
    return Object.values(value as Record<string, unknown>).some(
      containsPlaceholder,
    );
  }
  return false;
};

/** The secret fields a replacement of `key` must supply, or undefined when it has no explicit replacement. */
export const recoveryFieldsFor = (
  key: string,
): readonly string[] | undefined => {
  const path = unscopedPath(key);
  const exact = RECOVERY_SECRET_FIELDS[path];
  if (exact !== undefined) return exact;
  for (const [pattern, fields] of Object.entries(RECOVERY_SECRET_FIELDS)) {
    if (pattern.split('/').includes('*') && patternMatches(pattern, path))
      return fields;
  }
  return undefined;
};

const FILTER = '[\\w-]+=[^\\[\\]=,]+';
const SEGMENT = new RegExp(
  `^(?<head>\\*|[A-Za-z_][\\w-]*|)(?<suffix>\\[\\]|\\[(?<filters>${FILTER}(?:,${FILTER})*)\\])?$`,
);

const isObject = (v: unknown): v is Record<string, unknown> =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

const parseFilters = (spec: string): [string, string[]][] =>
  spec.split(',').map((part) => {
    const at = part.indexOf('=');
    return [part.slice(0, at), part.slice(at + 1).split('|')];
  });

const passes = (el: unknown, filters: [string, string[]][]): boolean =>
  isObject(el) &&
  filters.every(([name, allowed]) => {
    const v = el[name];
    return typeof v === 'string' && allowed.includes(v);
  });

/** Why `value` does not supply the secret field `path` (grammar above), or null when it does. */
export const fieldProblem = (value: unknown, path: string): string | null => {
  const segments = path.split('.');
  let nodes: unknown[] = [value];
  for (const [index, segment] of segments.entries()) {
    const match = SEGMENT.exec(segment);
    const groups = match?.groups;
    if (
      !groups ||
      ((groups.head === '*' || groups.head === '') &&
        groups.suffix === undefined)
    )
      return `required field ${path} is not a valid path`;
    const head = groups.head ?? '';
    const last = index === segments.length - 1;
    const expanded: unknown[] = [];
    for (const node of nodes) {
      let lists: unknown[];
      if (head === '') {
        lists = [node]; // the value itself (a stored list): the path starts with `[]` or `[k=a|b]`
      } else if (!isObject(node)) {
        return `required field ${path} is missing`;
      } else if (head === '*') {
        lists = Object.values(node).filter(Array.isArray);
      } else {
        if (!(head in node)) return `required field ${path} is missing`;
        lists = [node[head]];
      }
      for (const member of lists) {
        if (groups.suffix === undefined) {
          expanded.push(member);
          continue;
        }
        if (!Array.isArray(member)) return `required field ${path} is missing`;
        if (groups.filters === undefined) {
          expanded.push(...(member as unknown[]));
          continue;
        }
        const filters = parseFilters(groups.filters);
        const entries = member as unknown[];
        if (last) {
          if (!entries.every((el) => passes(el, filters)))
            return `an entry is not one ${path} knows`;
        } else {
          expanded.push(...entries.filter((el) => passes(el, filters)));
        }
      }
    }
    nodes = expanded;
  }
  const lastSegment = SEGMENT.exec(segments[segments.length - 1] ?? '');
  if (lastSegment?.groups?.filters !== undefined) return null;
  for (const leaf of nodes) {
    if (typeof leaf !== 'string' || leaf.trim() === '')
      return `required field ${path} is missing`;
  }
  return null;
};

/**
 * Why `value` may not replace an unreadable `key`, or null when every secret field is supplied fresh: no masked
 * placeholder anywhere and every field the key lists is supplied (grammar above). A key with no entry fails closed.
 */
export const replacementProblem = (
  key: string,
  value: unknown,
): string | null => {
  const fields = recoveryFieldsFor(key);
  if (!fields) return 'this key has no explicit replacement';
  if (!isObject(value) && !Array.isArray(value))
    return 'the value is not an object or a list';
  if (containsPlaceholder(value)) return 'a masked placeholder was sent';
  for (const path of fields) {
    const problem = fieldProblem(value, path);
    if (problem !== null) return problem;
  }
  return null;
};

/** True when the key is stored as the cipher writes it, i.e. every key outside the plaintext list. */
export const isSecretBearing = (key: string): boolean =>
  classify(key) !== 'plain';
