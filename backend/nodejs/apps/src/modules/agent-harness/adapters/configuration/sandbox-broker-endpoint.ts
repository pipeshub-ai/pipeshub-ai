import { configPaths } from '../../../configuration_manager/paths/paths';
import { parseKvObject } from '../../../../libs/utils/kv-object.utils';

/** What reads the deployment's endpoints document (the key-value store). */
export interface EndpointsSource {
  get<T>(key: string): Promise<T | null>;
}

/**
 * Whether the deployment says that it runs no sandbox broker: the variable is
 * set but empty. Unset says nothing: Python then asks a broker on localhost.
 */
export function runsNoSandboxBroker(
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean {
  return env['SANDBOX_BROKER_BACKEND'] === '';
}

/**
 * Where the sandbox broker answers: `/services/endpoints` `sandboxBroker.endpoint`
 * (what every Python process reads), else `SANDBOX_BROKER_BACKEND`; null when
 * neither names one, or when the deployment runs none (`runsNoSandboxBroker`),
 * whatever address an earlier version stored. Null alone is not "no broker".
 * Read on every call, so a moved broker needs no restart. Rejects when the
 * address cannot be read and the variable names none.
 */
export async function sandboxBrokerEndpoint(
  store: EndpointsSource,
  env: NodeJS.ProcessEnv = process.env,
): Promise<string | null> {
  if (runsNoSandboxBroker(env)) return null;
  const fromEnv = env['SANDBOX_BROKER_BACKEND'];
  let configured: unknown;
  try {
    const raw = await store.get<string>(configPaths.endpoint);
    configured =
      raw === null
        ? null
        : (parseKvObject(raw) as Record<string, unknown>)['sandboxBroker'];
  } catch (error) {
    // Unread is not "no broker": a caller would take the sandboxes for gone.
    if (fromEnv === undefined) throw error;
    configured = null;
  }
  const endpoint =
    configured !== null && typeof configured === 'object'
      ? (configured as Record<string, unknown>)['endpoint']
      : undefined;
  if (typeof endpoint === 'string' && endpoint.length > 0) return endpoint;
  return fromEnv ?? null;
}
