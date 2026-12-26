// Prints whether coding engines are ready on this server, every check with its state and fix, as the AI settings page
// shows them to an org admin (ENGINE-SETUP). Run it in the app container (in /app/backend), where the running app
// answers it, e.g. docker compose exec pipeshub-ai sh -c 'cd /app/backend && node dist/scripts/engine-readiness.js':
//   node dist/scripts/engine-readiness.js                one org's checks: the install's (its oldest org)
//   node dist/scripts/engine-readiness.js --org <orgId>  another org's
//   node dist/scripts/engine-readiness.js --json         the answer as JSON, for a script
//   node dist/scripts/engine-readiness.js --cached       the broker's answer of the last 30 s, not a new one
// Exit codes: 0 ready, 1 not ready, 2 a usage mistake, 3 the app could not be asked.
// It reads the deployment's worker credential itself, from the configuration store with the app's own key, and sends
// it only to this container's internal listener; nothing it prints carries it.
import '../redisProviders';
import { Logger } from '../libs/services/logger.service';
import { KeyValueStoreService } from '../libs/services/keyValueStore.service';
import { closeAllRedisProviders } from '../libs/services/redis/connectionProviderFactory';
import { loadConfigurationManagerConfig } from '../modules/configuration_manager/config/config';
import { createHarnessAuthorityStores } from '../modules/agent-harness/adapters/configuration/encrypted-config-document-store';
import { WorkerCredentialAuthority } from '../modules/agent-harness/application/worker-credential-authority';
import { setupLines } from '../modules/agent-harness/application/engine-setup';
import { internalListenerConfig } from '../modules/agent-harness/transport/internal-listener';
import { AGENT_HARNESS_INTERNAL_PREFIX } from '../modules/agent-harness/transport/internal-routes';
import {
  ENGINE_READINESS_PATH,
  type EngineReadinessAnswer,
} from '../modules/agent-harness/transport/engine-readiness-route';

export const USAGE =
  'Usage: node dist/scripts/engine-readiness.js [--org <orgId>] [--json] [--cached]';

export const EXIT = {
  ready: 0,
  notReady: 1,
  usage: 2,
  unreachable: 3,
} as const;

/** An org id never starts with `-`, so `--org --json` is a missing id, not an org named `--json`. */
const ORG_ID = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$/;
const ASK_TIMEOUT_MS = 15_000;
/** The configuration store's client retries for up to an hour; the operator is told within this instead. */
export const CREDENTIAL_TIMEOUT_MS = 20_000;

export interface ReadinessOptions {
  orgId?: string;
  json: boolean;
  fresh: boolean;
}

/** The options, or null when the arguments are not ones this command takes. */
export function parseArgs(args: readonly string[]): ReadinessOptions | null {
  const options: ReadinessOptions = { json: false, fresh: true };
  for (let at = 0; at < args.length; at += 1) {
    const arg = args[at];
    if (arg === '--json') options.json = true;
    else if (arg === '--cached') options.fresh = false;
    else if (arg === '--org') {
      const orgId = args[at + 1];
      if (orgId === undefined || !ORG_ID.test(orgId)) return null;
      options.orgId = orgId;
      at += 1;
    } else return null;
  }
  return options;
}

export interface ReadinessDeps {
  /** The deployment's worker credential; null until the app has provisioned it. */
  credential: () => Promise<string | null>;
  fetchImpl: typeof fetch;
  env: NodeJS.ProcessEnv;
  out: (line: string) => void;
  err: (line: string) => void;
  /** How long to wait for the credential; unset: `CREDENTIAL_TIMEOUT_MS`. */
  credentialTimeoutMs?: number;
}

/** `work`, or a rejection once `ms` pass; the timer does not keep the process alive. */
function within<T>(work: Promise<T>, ms: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error('timed out'));
    }, ms);
    timer.unref();
    work.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error: unknown) => {
        clearTimeout(timer);
        reject(error instanceof Error ? error : new Error('failed'));
      },
    );
  });
}

/** This container's internal listener: on its own address when one is set, else on loopback. */
export function readinessUrl(
  env: NodeJS.ProcessEnv,
  options: ReadinessOptions,
): string {
  const { host, port } = internalListenerConfig(env);
  const local = host === '0.0.0.0' || host === '::' ? '127.0.0.1' : host;
  const query = new URLSearchParams();
  if (options.orgId !== undefined) query.set('orgId', options.orgId);
  if (options.fresh) query.set('fresh', '1');
  const search = query.toString();
  return `http://${local.includes(':') ? `[${local}]` : local}:${String(port)}${AGENT_HARNESS_INTERNAL_PREFIX}${ENGINE_READINESS_PATH}${search === '' ? '' : `?${search}`}`;
}

/** The error code and sentence of a refused answer; never more of its body. */
async function refusalOf(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as {
      error?: { code?: unknown; message?: unknown };
    };
    const code = typeof body.error?.code === 'string' ? body.error.code : '';
    const message =
      typeof body.error?.message === 'string' ? body.error.message : '';
    return [code, message].filter((part) => part !== '').join(': ');
  } catch {
    return '';
  }
}

/** Asks the running app and prints its answer. Returns the process exit code. */
export async function run(
  args: readonly string[],
  deps: ReadinessDeps,
): Promise<number> {
  const options = parseArgs(args);
  if (options === null) {
    deps.err(USAGE);
    return EXIT.usage;
  }
  let credential: string | null;
  try {
    credential = await within(
      deps.credential(),
      deps.credentialTimeoutMs ?? CREDENTIAL_TIMEOUT_MS,
    );
  } catch {
    deps.err(
      'The worker credential could not be read from the configuration store: run this in the app container, with its environment.',
    );
    return EXIT.unreachable;
  }
  if (credential === null) {
    deps.err(
      'The agent harness has no worker credential yet: start the app with AGENT_HARNESS_WORKER_ENABLED=true and try again.',
    );
    return EXIT.unreachable;
  }
  let response: Response;
  try {
    response = await deps.fetchImpl(readinessUrl(deps.env, options), {
      method: 'GET',
      headers: { Authorization: `Bearer ${credential}` },
      signal: AbortSignal.timeout(ASK_TIMEOUT_MS),
    });
  } catch {
    deps.err(
      "The app's internal listener did not answer: is the app running in this container, with the agent harness on?",
    );
    return EXIT.unreachable;
  }
  if (!response.ok) {
    const why = await refusalOf(response);
    deps.err(
      `The app refused the readiness check (HTTP ${String(response.status)})${why === '' ? '' : `: ${why}`}`,
    );
    return EXIT.unreachable;
  }
  const answer = (await response.json()) as EngineReadinessAnswer;
  if (options.json) {
    deps.out(JSON.stringify(answer, null, 2));
  } else {
    deps.out(`Organization ${answer.orgId}`);
    for (const line of setupLines(answer.setup)) deps.out(line);
    const greyed = (answer.engines ?? []).filter((e) => !e.available);
    if (greyed.length > 0) {
      deps.out('Engines that cannot be used now:');
      for (const engine of greyed) {
        deps.out(
          `  ${engine.kind}: ${engine.reason?.code ?? 'UNAVAILABLE'}${engine.reason?.reasonCode !== undefined ? ` (${engine.reason.reasonCode})` : ''}`,
        );
      }
    }
  }
  return answer.setup.ready ? EXIT.ready : EXIT.notReady;
}

/** The worker credential as the app keeps it: in the configuration store, sealed with the app's key. */
async function storedCredential(
  kv: KeyValueStoreService,
): Promise<string | null> {
  await kv.connect();
  const stores = createHarnessAuthorityStores(kv);
  return new WorkerCredentialAuthority(stores.workerCredential).current();
}

if (require.main === module) {
  // stdout is the answer, read as JSON by `install.sh --doctor`.
  Logger.consoleToStderr();
  const kv = KeyValueStoreService.getInstance(loadConfigurationManagerConfig());
  run(process.argv.slice(2), {
    credential: () => storedCredential(kv),
    fetchImpl: fetch,
    env: process.env,
    out: (line) => process.stdout.write(`${line}\n`),
    err: (line) => process.stderr.write(`${line}\n`),
  })
    .then(async (code) => {
      await kv.disconnect().catch(() => undefined);
      await closeAllRedisProviders().catch(() => undefined);
      process.exit(code);
    })
    .catch(() => {
      process.stderr.write(
        'The readiness check failed before it could ask the app.\n',
      );
      process.exit(EXIT.unreachable);
    });
}
