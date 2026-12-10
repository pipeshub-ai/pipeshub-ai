/** Same exports as `telemetry-impl.ts`; every one does nothing. */
export {
  clientTags,
  domainFromEmail,
  normalizeOrgId,
  signupSource,
} from './identity';

type Labels = Record<string, string | number>;

export const telemetryOffMessage = 'Telemetry disabled';

export const isTelemetryEnabled = (): boolean => false;

export const isCollecting = (): boolean => false;

export const setCollectionConsent = (_given: boolean): void => {};

export const recordEvent = (
  _event: string,
  _props?: Record<string, unknown>,
): void => {};

export const recordServiceActivity = (
  _activityName: string,
  _labels: { status?: string; org?: string; domain?: string } = {},
): void => {};

export const setMetricCollectionEnabled = (
  _org: string,
  _enabled: boolean,
): void => {};

export const setMongoMissingIndexes = (_count: number): void => {};

export const recordRateLimitStoreFallback = (_prefix: string): void => {};

const instrument = {
  inc(_labels?: Labels, _value?: number): void {},
  set(_labels: Labels, _value: number): void {},
  observe(_labels: Labels, _value: number): void {},
  reset(): void {},
};

export const metricsBackend = {
  createCounter: (_def: unknown): typeof instrument => instrument,
  createGauge: (_def: unknown): typeof instrument => instrument,
  createHistogram: (_def: unknown): typeof instrument => instrument,
  serialize: (): Promise<string> => Promise.resolve(''),
};

export type AuthAttemptMethod = string;

type AuthAttemptOutcome = 'success' | 'failure' | 'error';

export const recordAuthAttempt = (
  _method: string,
  _outcome: AuthAttemptOutcome,
): void => {};

export const refusalOutcome = (_error: unknown): AuthAttemptOutcome => 'error';

export const signInMethod = (_raw: unknown): AuthAttemptMethod => 'other';

export const janitorMetrics = {
  run(_task: string, _outcome: string): void {},
  items(_task: string, _result: string, _n: number, _dryRun: boolean): void {},
  batch(_task: string, _seconds: number): void {},
  backlog(_task: string, _n: number): void {},
};
