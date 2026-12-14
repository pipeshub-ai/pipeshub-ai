import * as config from '@/config';

/**
 * The fields the build adds to a chat or search request body, or none when its config has no such hook.
 * Reading it through the namespace keeps a config without the hook working as it did before the hook existed.
 */
export function requestExtrasOf(): Record<string, unknown> {
  return 'requestExtras' in config ? config.requestExtras() : {};
}
