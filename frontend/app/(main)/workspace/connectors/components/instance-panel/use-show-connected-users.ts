import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import type { ConnectorConfig, ConnectorInstance } from '../../types';

/** Whether the overview lists the people who connected their accounts: for an admin, on a team connector. A build that keeps
 * that list for some access modes only plugs in via config.ts. */
export function useShowConnectedUsers(
  instance: Pick<ConnectorInstance, '_key' | 'scope'>,
  _config?: ConnectorConfig | null,
): boolean {
  const isAdmin = useUserStore(selectIsAdmin);
  return isAdmin === true && Boolean(instance._key) && instance.scope === 'team';
}
