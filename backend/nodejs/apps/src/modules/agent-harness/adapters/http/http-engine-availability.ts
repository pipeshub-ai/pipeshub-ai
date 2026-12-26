import {
  BrokerHealthError,
  EngineAvailability,
} from '../../ports/engine-availability';
import {
  harnessLogMeta,
  type HarnessLogger,
} from '../../application/harness-log';
import { engineModes } from '../../domain/engine-isolation';

/** How long one admission waits for the broker before it admits without the answer. */
export const AVAILABILITY_TIMEOUT_MS = 2_000;
/** An answer serves the admissions after it for this long: images come and go on an admin's schedule. */
export const AVAILABILITY_TTL_MS = 30_000;
/** `BrokerHealth.detail` key the broker reports the engines in (harness_core.sandbox.types). */
export const ENGINES_UNAVAILABLE = 'enginesUnavailable';
/** `BrokerHealth.detail` key: the unavailable engines whose profile no trusted key signed (harness_core.sandbox.types `ENGINES_UNTRUSTED`). */
export const ENGINES_UNTRUSTED = 'enginesUntrusted';
/** `BrokerHealth.detail` key: `missing` when engines have no sandbox here (harness_core.sandbox.types `ENGINE_SANDBOX`). */
export const ENGINE_SANDBOX = 'engineSandbox';
export const ENGINE_SANDBOX_MISSING = 'missing';
/** `BrokerHealth.detail` key: `kind@version=sha256:<hex>` per engine image (harness_core.sandbox.types `ENGINE_IMAGES`). */
export const ENGINE_IMAGES = 'engineImages';
/** `BrokerHealth.detail` key, only while gVisor is offered: `on` or `off` (harness_core.sandbox.types `GVISOR_SYSCALL_FILTER`). */
export const GVISOR_SYSCALL_FILTER = 'gvisorSyscallFilter';
/** `BrokerHealth.detail` key, only while gVisor is offered and its release is recorded: `YYYYMMDD.N` (harness_core.sandbox.types `GVISOR_RELEASE`). */
export const GVISOR_RELEASE = 'gvisorRelease';
const IMAGE_ENTRY = /^([^=,\s]+)=(sha256:[0-9a-f]{64})$/;

/** The broker's `engineImages` field: a malformed entry is dropped, never pinned (a bad pin fails the run). */
export function parseEngineImages(
  raw: unknown,
): ReadonlyMap<string, string> | null {
  if (typeof raw !== 'string') return null;
  const images = new Map<string, string>();
  for (const entry of raw.split(',')) {
    const match = IMAGE_ENTRY.exec(entry);
    if (match !== null) images.set(match[1] as string, match[2] as string);
  }
  return images;
}

/**
 * `EngineAvailability` over the broker's `GET {endpoint}/v1/health`, with the
 * deployment's worker credential, as every broker client authenticates (P5.1).
 * The endpoint and credential are read on every call; an answer is cached.
 * A failed question is logged once per outage (`engine.broker_unreachable`, or
 * `engine.broker_unreadable` for an answer refused or unreadable), and the
 * first answer after it once (`engine.broker_reachable`), whoever asked.
 */
export class HttpEngineAvailability implements EngineAvailability {
  private cached: { at: number; value: BrokerAnswer } | null = null;

  /** One question in flight: a view asks for several fields at once, and they share the one broker call. */
  private asking: Promise<BrokerAnswer> | null = null;

  /** The outage last logged, so it logs once; null while the broker answers. */
  private outage: 'unreachable' | 'unreadable' | null = null;

  constructor(
    private readonly endpoint: () => Promise<string | null>,
    private readonly credential: () => Promise<string | null>,
    private readonly fetchImpl: typeof fetch = fetch,
    private readonly options: {
      ttlMs?: number;
      now?: () => number;
      logger?: HarnessLogger;
      /** Which reader this client serves, in its log lines (each binder holds its own client). */
      reader?: string;
    } = {},
  ) {}

  async unavailable(): Promise<ReadonlySet<string> | null> {
    return (await this.answer()).unavailable;
  }

  async untrusted(): Promise<ReadonlySet<string> | null> {
    return (await this.answer()).untrusted;
  }

  async modes(): Promise<ReadonlySet<string> | null> {
    return (await this.answer()).modes;
  }

  async sandboxMissing(): Promise<boolean> {
    return (await this.answer()).sandboxMissing;
  }

  async imageDigests(): Promise<ReadonlyMap<string, string> | null> {
    return (await this.answer()).images;
  }

  async gvisorSyscallFilter(): Promise<boolean | null> {
    return (await this.answer()).gvisorSyscallFilter;
  }

  async configured(): Promise<boolean> {
    return (await this.answer()).configured;
  }

  forget(): void {
    this.cached = null;
    this.asking = null;
  }

  private async answer(): Promise<BrokerAnswer> {
    const now = (this.options.now ?? Date.now)();
    const ttl = this.options.ttlMs ?? AVAILABILITY_TTL_MS;
    if (this.cached !== null && now - this.cached.at < ttl) {
      return this.cached.value;
    }
    if (this.asking === null) {
      const asking = this.ask().then(
        // A question forget() superseded neither caches nor moves the outage log: only the current one speaks.
        (value) => {
          if (this.asking === asking) {
            this.cached = { at: now, value };
            if (value.configured) this.answered();
          }
          return value;
        },
        (error: unknown) => {
          if (this.asking === asking) this.failed(error);
          throw error;
        },
      );
      const done = (): void => {
        if (this.asking === asking) this.asking = null;
      };
      asking.then(done, done);
      this.asking = asking;
    }
    return this.asking;
  }

  private failed(error: unknown): void {
    const known = error instanceof BrokerHealthError ? error : null;
    const outage = known?.unreachable === true ? 'unreachable' : 'unreadable';
    if (this.outage === outage) return;
    this.outage = outage;
    const event = `engine.broker_${outage}`;
    const cause = known?.cause ?? error;
    this.options.logger?.warn(
      event,
      harnessLogMeta(event, {
        reader: this.options.reader,
        errorCode: known?.code ?? 'unknown',
        errorType: cause instanceof Error ? cause.name : typeof cause,
      }),
    );
  }

  private answered(): void {
    if (this.outage === null) return;
    this.outage = null;
    this.options.logger?.info(
      'engine.broker_reachable',
      harnessLogMeta('engine.broker_reachable', {
        reader: this.options.reader,
      }),
    );
  }

  private async ask(): Promise<BrokerAnswer> {
    const [endpoint, credential] = await Promise.all([
      this.endpoint(),
      this.credential(),
    ]);
    if (endpoint === null) {
      return {
        configured: false,
        unavailable: null,
        untrusted: null,
        modes: null,
        sandboxMissing: false,
        images: null,
        gvisorSyscallFilter: null,
      };
    }
    if (credential === null) {
      throw new BrokerHealthError(
        'credential_missing',
        false,
        'worker credential not provisioned',
      );
    }
    let response: Response;
    try {
      response = await this.fetchImpl(
        `${endpoint.replace(/\/+$/, '')}/v1/health`,
        {
          method: 'GET',
          headers: { Authorization: `Bearer ${credential}` },
          signal: AbortSignal.timeout(AVAILABILITY_TIMEOUT_MS),
        },
      );
    } catch (error) {
      const code = unreachableCode(error);
      throw new BrokerHealthError(
        code,
        true,
        `sandbox broker unreachable: ${code}`,
        { cause: error },
      );
    }
    if (!response.ok) {
      throw new BrokerHealthError(
        `http_${String(response.status)}`,
        false,
        `sandbox broker health: HTTP ${response.status}`,
      );
    }
    let body: unknown;
    try {
      body = (await response.json()) as unknown;
    } catch (error) {
      throw new BrokerHealthError(
        'malformed',
        false,
        'malformed broker health',
        {
          cause: error,
        },
      );
    }
    if (body === null || typeof body !== 'object' || Array.isArray(body)) {
      throw new BrokerHealthError(
        'malformed',
        false,
        'malformed broker health',
      );
    }
    const record = body as Record<string, unknown>;
    const detail = record['detail'];
    const fields =
      detail !== null && typeof detail === 'object'
        ? (detail as Record<string, unknown>)
        : {};
    const modes = record['modes'];
    const filter = fields[GVISOR_SYSCALL_FILTER];
    return {
      configured: true,
      unavailable: engineSet(fields[ENGINES_UNAVAILABLE]),
      untrusted: engineSet(fields[ENGINES_UNTRUSTED]),
      // The runtimes engines may use: a gVisor whose release the floor refuses, or does not know, is not one of them.
      modes: Array.isArray(modes)
        ? engineModes(
            new Set(
              modes.filter((mode): mode is string => typeof mode === 'string'),
            ),
            fields[GVISOR_RELEASE],
          )
        : null,
      sandboxMissing: fields[ENGINE_SANDBOX] === ENGINE_SANDBOX_MISSING,
      images: parseEngineImages(fields[ENGINE_IMAGES]),
      gvisorSyscallFilter:
        filter === 'on' ? true : filter === 'off' ? false : null,
    };
  }
}

/** A failed fetch's code: `timeout` (AbortSignal.timeout), the socket's own (`ENOTFOUND`, ...), else `network`. */
function unreachableCode(error: unknown): string {
  if (error instanceof Error && error.name === 'TimeoutError') return 'timeout';
  const cause =
    error instanceof Error
      ? (error.cause as { code?: unknown } | undefined)
      : undefined;
  const code = cause?.code;
  return typeof code === 'string' && /^[A-Z][A-Z0-9_]{0,63}$/.test(code)
    ? code
    : 'network';
}

/** A comma-separated engine list of the broker's health; null when it does not say. */
function engineSet(raw: unknown): ReadonlySet<string> | null {
  return typeof raw === 'string'
    ? new Set(raw.split(',').filter((engine) => engine.length > 0))
    : null;
}

/** One broker health answer: unrunnable engines (and those of them with an untrusted profile), offered runtimes (null when not said), whether engines have no sandbox, their image digests, and whether gVisor filters its guests' syscalls (null when not said). */
interface BrokerAnswer {
  /** False when no broker address is configured: nothing was asked. */
  configured: boolean;
  unavailable: ReadonlySet<string> | null;
  untrusted: ReadonlySet<string> | null;
  modes: ReadonlySet<string> | null;
  sandboxMissing: boolean;
  images: ReadonlyMap<string, string> | null;
  gvisorSyscallFilter: boolean | null;
}
