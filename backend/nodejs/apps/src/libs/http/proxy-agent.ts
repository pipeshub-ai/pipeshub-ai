import type { AgentOptions } from 'https';

// Node reads it only when it starts. Read here, before any .env is loaded: import this module first.
const USE_ENV_PROXY_AT_START = process.env.NODE_USE_ENV_PROXY;

const PROXY_VARIABLES = [
  'HTTP_PROXY',
  'HTTPS_PROXY',
  'NO_PROXY',
  'http_proxy',
  'https_proxy',
  'no_proxy',
];

/**
 * Node applies HTTP(S)_PROXY and NO_PROXY (with NODE_USE_ENV_PROXY=1) to fetch and the global
 * agents only: an Agent built here needs them passed to it. Only the proxy variables are passed,
 * since a serialised agent (inside a request error, say) carries whatever it was given.
 * Nothing without a PIPESHUB_* proxy: standard variables alone route what they always did.
 */
export function envProxyAgentOptions(
  env: NodeJS.ProcessEnv = process.env,
): AgentOptions & { proxyEnv?: NodeJS.ProcessEnv } {
  const managed = [env.PIPESHUB_HTTP_PROXY, env.PIPESHUB_HTTPS_PROXY].some(
    // Trimmed, as the Python settings read it.
    (value) => (value ?? '').trim() !== '',
  );
  if (!managed || env.NODE_USE_ENV_PROXY !== '1') return {};
  return {
    proxyEnv: Object.fromEntries(
      PROXY_VARIABLES.filter((name) => env[name] !== undefined).map((name) => [
        name,
        env[name],
      ]),
    ),
  };
}

/**
 * Agents take `proxyEnv` from Node 22.21 and 24.5. An older release ignores it and connects
 * directly, past the proxy the operator set, so the start stops there instead.
 */
export function assertNativeProxySupport(
  env: NodeJS.ProcessEnv = process.env,
  version: string = process.versions.node,
  atStart: string | undefined = USE_ENV_PROXY_AT_START,
): void {
  if (!envProxyAgentOptions({ ...env, NODE_USE_ENV_PROXY: '1' }).proxyEnv) {
    return;
  }
  if (atStart !== '1') {
    throw new Error(
      'PIPESHUB_HTTP_PROXY / PIPESHUB_HTTPS_PROXY need NODE_USE_ENV_PROXY=1 in the environment Node starts in.',
    );
  }
  const [major = 0, minor = 0] = version.split('.').map(Number);
  if (
    (major === 22 && minor >= 21) ||
    (major === 24 && minor >= 5) ||
    major >= 25
  ) {
    return;
  }
  throw new Error(
    `PIPESHUB_HTTP_PROXY / PIPESHUB_HTTPS_PROXY need Node 22.21 or a later 22, or 24.5 or later; this is Node ${version}.`,
  );
}
