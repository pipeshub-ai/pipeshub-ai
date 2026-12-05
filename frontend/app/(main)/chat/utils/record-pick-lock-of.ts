import * as config from '@/config';

/**
 * Why picking files is off right now, or null when it is on, from the build's hook. A config without the hook
 * behaves exactly like one whose hook answers null.
 */
export function useRecordPickLockOf(): string | null {
  const pickLock = 'useRecordPickLock' in config ? config.useRecordPickLock : null;
  return pickLock ? pickLock() : null;
}
