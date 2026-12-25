import type { AgentOptions } from 'https';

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
    (value) => (value ?? '') !== '',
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
