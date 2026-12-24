/**
 * Edition constants that must stay import-free: some are read while modules
 * load, and `config.ts` re-exports routes, so importing from there would cycle.
 */

/** Whether usage data collection is on when the deployment's flag is unset. */
export const USAGE_DATA_DEFAULT_ENABLED = true;

/** Whether usage data is always collected, whatever the deployment's flag says. */
export const USAGE_DATA_ALWAYS_ON: boolean = false;

/**
 * Whether the admin routes that drop and rebuild the shared records vector
 * collection are offered. A deployment where one collection holds more than
 * one workspace's records turns this off, and the routes then answer 403.
 */
export const VECTOR_STORE_REBUILD_AVAILABLE = true;

/**
 * Sign-in methods this edition does not offer; saved policies that name them are rewritten. SAML is offered while the
 * licence covers it (the edition boot's `signInGate`), so a saved SAML policy is kept.
 */
export const REMOVED_SIGN_IN_METHODS: readonly string[] = ['oauth'];

/** Sign-in methods a saved policy may name but no sign-in flow of this edition implements; a new policy can't name one. */
export const UNSUPPORTED_SIGN_IN_METHODS: readonly string[] = ['github'];

/** Sign-in methods this edition offers under another name. */
export const RENAMED_SIGN_IN_METHODS: Readonly<Record<string, string>> = {
  azureAd: 'microsoft',
};

/** Labs flags of this edition's own, read and saved beside the shared ones; a flag in neither list is dropped. */
export const EDITION_PLATFORM_FEATURE_FLAGS: readonly import('./modules/configuration_manager/constants/constants').PlatformFeatureFlagDef[] =
  [];

/** This edition's Labs flags the durable worker reads, pinned beside the shared WORKER_STAGES (rollout.<key>). */
export const EDITION_WORKER_STAGES: readonly string[] = [];

/**
 * Sign-in history entries this edition writes besides the built-in ones: activity types and login modes that both
 * document stores accept (`USER_ACTIVITY_TYPES`, `USER_LOGIN_MODES` in libs/utils/userActivities.utils.ts).
 */
export const EDITION_ACTIVITY_TYPES: readonly string[] = [];
export const EDITION_LOGIN_MODES: readonly string[] = [];

/**
 * Logging provider override, or `null` for the default text logging. Typed
 * `unknown` so this file stays import-free; `getProvider` in
 * `libs/services/structured-logging` checks the shape.
 */
export function structuredLoggingProvider(): unknown {
  return null;
}

/**
 * Whether the PostgreSQL key-value store binds the ambient org (`app.org_id`) while it reads or writes `key` (for a
 * listing, the prefix it lists). This build's keys belong to the whole install, so it binds none.
 */
export function kvKeyBindsOrg(_key: string): boolean {
  return false;
}

/**
 * Runs once per request after `AuthMiddleware.authenticate` accepts its token and before the request runs (before its org
 * is bound): an error to answer the request with, or null to let it go on. Typed `unknown` so this file stays
 * import-free; the middleware passes the request and its logger. This build refuses none.
 * Requests on scoped tokens (`AuthMiddleware.scopedTokenValidator`) are outside it on purpose: they carry the services' own
 * traffic (storage, user lookup, fetch-config), which a build's request admission must not slow, or indexing could stall.
 */
export function admitRequest(
  _req: unknown,
  _logger: unknown,
): Promise<Error | null> {
  return Promise.resolve(null);
}

/**
 * Keys inside an AI model's `configuration`, besides the built-in public ones,
 * that hold settings rather than secrets, so reads return them as stored.
 */
export const EXTRA_AI_PUBLIC_CONFIG_KEYS: readonly string[] = [];

/**
 * Schema branches of the edition's own migration locations (`EXTRA_MIGRATION_LOCATIONS` in backend/python/app/edition.py)
 * that this process reads under `DOC_STORE=postgres`, with the epoch its code needs: it waits for them at start-up as it
 * waits for the shipped branches (`schemaRequirements`, libs/repositories/doc-store.ts).
 */
export const EDITION_SCHEMA_REQUIREMENTS: Readonly<
  Record<string, { requires: number; code: number }>
> = {};

/**
 * Collections this edition stores besides this build's, for a move of the document store to PostgreSQL
 * (docstore-migrate, ADR-DOCMIG-01): every collection is copied, listed as not copied, or held, and preflight refuses
 * a move while a held one holds documents. `held` names the PostgreSQL tables its data lives in (none when the edition
 * keeps it in MongoDB only); `heldFields` are fields an edition adds to a collection the copy maps, held the same way.
 * `carriers` map what would otherwise stay held: each is a docstore-migrate `Carrier` (scripts/docstore-migrate/carry/types.ts)
 * that copies, follows, verifies, rolls back and resets its collections and fields, so a held collection or field it carries
 * (this build's or the edition's) is no longer held. Typed `unknown` so this file stays import-free; the migrator checks each
 * one's shape, and what it may carry, when it loads. `replaced` names collections this build maps whose documents the edition stores in
 * another shape: the generic copy leaves them alone, and they are held until one of the edition's carriers carries them.
 */
export interface EditionDocstoreCoverage {
  held: ReadonlyArray<{
    collection: string;
    reason: string;
    tables: readonly string[];
  }>;
  ignored: ReadonlyArray<{
    collection: string;
    reason: string;
    tables?: readonly string[];
  }>;
  heldFields: ReadonlyArray<{
    collection: string;
    path: string;
    reason: string;
  }>;
  carriers: readonly unknown[];
  replaced: ReadonlyArray<{ collection: string; reason: string }>;
  /** Tables of the document-store schemas only this edition creates that hold no collection's data (none to move), with why. */
  unmappedTables: Readonly<Record<string, string>>;
}

export const EDITION_DOCSTORE_COVERAGE: EditionDocstoreCoverage = {
  held: [],
  ignored: [],
  heldFields: [],
  carriers: [],
  replaced: [],
  unmappedTables: {},
};

/**
 * Mounts this build adds whose `/internal` sub-path is service-only, beyond INTERNAL_ROUTE_NAMESPACES
 * (libs/middlewares/internal-route-guard.middleware.ts). `:id` stands for one path segment.
 */
export const EDITION_INTERNAL_ROUTE_NAMESPACES: readonly string[] = [];

/**
 * Throws to refuse, at start-up, a combination of settings this build does not
 * run. Each Node entry point calls it right after `applyStoreUmbrella()`, before
 * it opens a store or listens; it lives here, import-free, so the Slack bot can
 * call it without loading the API. OSS runs every combination.
 */
export function checkStartup(): void {
  return;
}

/**
 * Platform feature flags this build defines beyond the shared registry's
 * `featureFlags`, each with its safe value (what enforcement uses while the
 * stored platform settings cannot be read). Merged by `flagSafeValue` in
 * `libs/secrets/secretKeys`; a flag the shared registry lists is refused there.
 * Here there are none.
 */
export const EXTRA_FEATURE_FLAG_SAFE_VALUES: Readonly<
  Record<string, { safe: boolean | 'refuse' }>
> = {};

/**
 * Configuration keys this build stores as plain JSON beyond the shared
 * registry's `unencryptedKeys` (exact unscoped paths). Merged into
 * `UNENCRYPTED_KEYS` in `libs/secrets/secretKeys`; a key the shared registry
 * already classifies is refused there. Here there are none.
 */
export const EXTRA_UNENCRYPTED_KEYS: readonly string[] = [];

/**
 * The edition this build stamps on an empty store at start-up (`enforceDataEdition`, libs/config/data-edition.ts).
 * Editions keep their configuration in different layouts, so a build reading another edition's data finds it empty.
 */
export const DATA_EDITION = 'community';

/**
 * Whether this build may start on data stamped with `stamp`. An edition that converts another's data on boot (an upgrade)
 * accepts that edition here and rewrites the stamp itself once the data is converted. This build reads only its own.
 */
export function opensDataEditionOf(stamp: string): boolean {
  return stamp === DATA_EDITION;
}

/**
 * How the key-value store turns a string value into the string it keeps, and back, given the value's key
 * (`KeyValueStoreService`): `encode` on every write of a string, `decode` on every read and watch of one; any other value is
 * kept and compared as given. `decode(encode(v))` must be `v`, and one stored string must always decode to the same string
 * (a compare-and-set compares decoded strings). OSS: none, every value is kept as given.
 */
export interface KvValueCodec {
  encode(key: string, value: string): string;
  decode(key: string, stored: string): string;
}

export function kvValueCodec(): KvValueCodec | null {
  return null;
}

// The admin's Data Collection switch before an admin has set it.
export const METRICS_CONSENT_DEFAULT = true;

/** Whether recording waits for the admin's Data Collection switch as well as the flag. */
export const COLLECTION_NEEDS_CONSENT: boolean = false;

/** Where usage data is pushed when neither the stored settings nor the environment name another place. */
export const DEFAULT_METRICS_PUSH_URL: string =
  'https://metrics-collector.intellysense.com/collect-metrics';

/**
 * Runs on each request's MCP server after its tools are registered and before the ones an admin turned off are removed:
 * a build may change those tools there (add arguments, wrap a handler), and add hooks to the HTTP client the
 * @pipeshub-ai/mcp tools call the API with (the code-graph and entity tools do not use it). It cannot add a tool: the controller removes any tool that was not served before the hook ran, since the write
 * switch, the scope step-up and the admin's tool list know only the catalog's tools. Those checks have already judged the
 * tool by its name, and the listing filter reads each of this app's tools' `readOnlyHint` after this hook, so a change
 * must keep that hint and what the tool does within its class: a read tool stays read-only and needs no
 * scope its name does not map to. The admin's tool list shows the package's own arguments, not added ones. Typed
 * `unknown` so this file stays import-free; the MCP controller passes the server, the client and the request. This build changes nothing.
 */
export function extendMcpServer(
  _server: unknown,
  _httpClient: unknown,
  _req: unknown,
): Promise<void> {
  return Promise.resolve();
}

/**
 * Guards that run on `POST /ai-mode/preview` and `PUT /ai-mode` after the admin check, before the body is read. This
 * build adds none.
 */
export const aiModeWriteGuards: import('express').RequestHandler[] = [];

/**
 * Reasons this edition refuses every AI mode card for an org, beside the model checks (`SETTINGS_LOCKED` shows the
 * card as locked and refuses a save with `AI_MODE_SETTINGS_LOCKED`). This build has none.
 */
export function aiModeCardBlockers(_orgId: string): Promise<string[]> {
  return Promise.resolve([]);
}

/** The edition the Version settings name (`GET /api/v1/build-info`). */
export const BUILD_EDITION: 'community' | 'enterprise' = 'community';

/** Whether admins of this install see its version and commit. Every install of this build does. */
export function buildInfoOffered(): boolean {
  return true;
}
