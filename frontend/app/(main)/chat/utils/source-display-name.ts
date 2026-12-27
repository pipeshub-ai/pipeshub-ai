import type { TFunction } from 'i18next';
import type { CollectionMeta } from '@/chat/types';

/**
 * The name a chip or a panel row gives a source. One the person can't open says so whatever name was known before
 * (seen while they could open it, or saved with a project): that name is not shown again. One with no name yet is
 * loading, never its id. `noMeta` is what a source with no cache entry at all shows instead of "Loading…".
 */
export function sourceDisplayName(t: TFunction, name: string | undefined, meta: CollectionMeta | undefined, noMeta?: string): string {
  if (meta?.unavailable) return t('chat.sourceUnavailable', { defaultValue: "A source you can't open" });
  if (name) return name;
  if (!meta && noMeta !== undefined) return noMeta;
  return t('chat.sourceLoading', { defaultValue: 'Loading…' });
}
