// Express matches routes case-insensitively, so /API/v1/... reaches the same
// handlers as /api/v1/...; anything that singles out API traffic must too.
export const isApiPath = (path: string): boolean =>
  path.toLowerCase().startsWith('/api/');

// Service-to-service routes (Python services calling Node) sit under an
// `internal` path segment; background sweeps hit them hundreds of times a minute.
export const isInternalApiPath = (path: string): boolean =>
  isApiPath(path) && path.toLowerCase().split('/').includes('internal');

// Polled by the container healthcheck and the process monitor every few seconds.
const isHealthPath = (path: string): boolean => {
  const lower = path.toLowerCase();
  return lower === '/api/v1/health' || lower.startsWith('/api/v1/health/');
};

// The readiness route answers 503 by design while the pod's services start:
// one line per probe then, which is not a fault.
const isReadinessPath = (path: string): boolean =>
  path.toLowerCase().replace(/\/+$/, '') === '/api/v1/health/ready';

// The access line's level. Successful internal calls and health polls drop to
// debug so they do not bury user traffic, and so does the readiness route's
// starting answer (503). Any other 5xx is a warning: the error middleware's own
// line says why, at ERROR when the fault is ours.
export const accessLogLevel = (
  path: string,
  statusCode: number,
): 'warn' | 'info' | 'debug' | null => {
  if (!isApiPath(path)) return null;
  if (statusCode === 503 && isReadinessPath(path)) return 'debug';
  if (statusCode >= 500) return 'warn';
  if (statusCode < 400 && (isInternalApiPath(path) || isHealthPath(path))) {
    return 'debug';
  }
  return 'info';
};
