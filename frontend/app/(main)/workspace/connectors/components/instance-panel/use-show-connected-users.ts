import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import type { ConnectorConfig, ConnectorInstance } from '../../types';
import { isPerUserAccess } from '../../utils/user-access-mode';

/** Whether the overview lists the people who connected their accounts: for an admin, on a team connector in per-user mode
 * (the roster answers 404 for any other). A build with its own rule plugs in via config.ts. */
export function useShowConnectedUsers(
  instance: Pick<ConnectorInstance, '_key' | 'scope'>,
  config?: ConnectorConfig | null,
): boolean {
  const isAdmin = useUserStore(selectIsAdmin);
  return isAdmin === true && Boolean(instance._key) && instance.scope === 'team' && isPerUserAccess(config);
}
