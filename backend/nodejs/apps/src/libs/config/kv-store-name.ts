/**
 * `KV_STORE_TYPE` as the services read it, for the app's configuration and the store record alike: lower case, not
 * trimmed, blank is redis, and any other value is etcd. The Python services do the same (encrypted_store.py); the cases
 * are in contracts/deployment/store-settings.json.
 */
export function kvStoreName(
  env: NodeJS.ProcessEnv,
): 'redis' | 'postgres' | 'etcd' {
  const v = env.KV_STORE_TYPE?.toLowerCase() || 'redis';
  return v === 'redis' || v === 'postgres' ? v : 'etcd';
}
