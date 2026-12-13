/**
 * Coding engines' sandbox floor (`policy/release.json` `engineIsolation`),
 * as Python's `harness_core.engines.isolation`.
 * The release floor is gVisor: a production install whose broker offers no
 * runtime at or above it refuses engines with the admin's sentence naming the
 * install guide. The documented dev/test override (its variable exactly
 * `true`) lowers the floor; admins then see a persistent warning.
 * The floor is a release too (`engineIsolation.gvisor`): a runsc below
 * `minRelease`, inside a `knownBad` range or of an unknown release is not
 * gVisor for engines (`engineModes`). Unknown is not none (ADR-CAP-01).
 */
import {
  POLICY_DIMENSIONS,
  RELEASE_DEFAULTS,
} from '../contracts/generated/core/policy-data';

const ISOLATION = RELEASE_DEFAULTS.engineIsolation;

export type IsolationMode = typeof RELEASE_DEFAULTS.engineProfile.isolationMin;

/** The variable that turns the dev/test override on. */
export const ENGINES_WITHOUT_GVISOR_ENV = ISOLATION.devOverride.env;
export const GVISOR_INSTALL_GUIDE = ISOLATION.installGuide;
const GVISOR = ISOLATION.gvisor;
/** The oldest gVisor release coding engines run on (`YYYYMMDD.N`). */
export const GVISOR_MIN_RELEASE = GVISOR.minRelease;
/** One sentence for no gVisor and for a gVisor below the release floor: the admin's fix is the same page. */
export const GVISOR_REQUIRED_MESSAGE = `Coding engines need the gVisor sandbox runtime, release ${GVISOR_MIN_RELEASE} or later, on this server — install guide: ${GVISOR_INSTALL_GUIDE}`;

export type GvisorReleaseVerdict =
  | 'ok'
  | 'unknown'
  | 'known_bad'
  | 'below_minimum';

const RELEASE = /^(?:release-)?([0-9]{8})(?:\.([0-9]{1,4}))?$/;

/** `release-YYYYMMDD.N`, `YYYYMMDD.N` or `YYYYMMDD` (its `.0`) as one comparable number; null otherwise. */
export function parseGvisorRelease(raw: unknown): number | null {
  if (typeof raw !== 'string') return null;
  const match = RELEASE.exec(raw.trim());
  if (match === null) return null;
  return Number(match[1]) * 10_000 + Number(match[2] ?? '0');
}

function known(raw: string): number {
  const release = parseGvisorRelease(raw);
  if (release === null) throw new Error(`policy data: ${raw} is not a gVisor release`);
  return release;
}

const MIN_RELEASE = known(GVISOR.minRelease);
const KNOWN_BAD: ReadonlyArray<readonly [number, number]> = GVISOR.knownBad.map(
  (range) => [known(range.first), known(range.last)] as const,
);

/** Whether engines may run on gVisor `raw`: a known-bad range is named before the minimum, the sharper reason. */
export function gvisorReleaseVerdict(raw: unknown): GvisorReleaseVerdict {
  const release = parseGvisorRelease(raw);
  if (release === null) return 'unknown';
  if (KNOWN_BAD.some(([first, last]) => first <= release && release <= last)) {
    return 'known_bad';
  }
  return release >= MIN_RELEASE ? 'ok' : 'below_minimum';
}

/**
 * The runtimes coding engines may use from `offered`: gVisor only at a release
 * the floor admits. `run_code` sandboxes do not go through this.
 */
export function engineModes(
  offered: ReadonlySet<string>,
  gvisorRelease: unknown,
): ReadonlySet<string> {
  if (!offered.has('gvisor') || gvisorReleaseVerdict(gvisorRelease) === 'ok') {
    return offered;
  }
  return new Set([...offered].filter((mode) => mode !== 'gvisor'));
}

/** Whether `env` turns the override on: exactly `true` (any case), so a typo stays production. */
export function enginesWithoutGvisor(
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean {
  return env[ENGINES_WITHOUT_GVISOR_ENV]?.trim().toLowerCase() === 'true';
}

/** The release's floor, before any override: gVisor. */
export const RELEASE_ISOLATION_FLOOR: IsolationMode =
  RELEASE_DEFAULTS.engineProfile.isolationMin;

/** The floor every release engine profile carries on this install. */
export function releaseIsolationFloor(
  env: Readonly<Record<string, string | undefined>> = process.env,
): IsolationMode {
  return enginesWithoutGvisor(env)
    ? ISOLATION.devOverride.isolationMin
    : RELEASE_DEFAULTS.engineProfile.isolationMin;
}

const ISOLATION_RANKS: ReadonlyMap<string, number> = (() => {
  const row = POLICY_DIMENSIONS.dimensions.find(
    (d) => d.path === 'engineProfile.isolationMin',
  );
  const ranks = new Map<string, number>();
  (row?.order?.ranks ?? []).forEach((group, index) => {
    for (const mode of group) ranks.set(mode, index);
  });
  return ranks;
})();

/**
 * Whether a broker offering `offered` can run an engine whose floor is
 * `floor`: some offered runtime ranks at or above it (never a weaker one).
 */
export function offersFloor(
  offered: ReadonlySet<string>,
  floor: string,
): boolean {
  const needed = ISOLATION_RANKS.get(floor);
  if (needed === undefined) return false;
  return [...offered].some(
    (mode) => (ISOLATION_RANKS.get(mode) ?? -1) >= needed,
  );
}
