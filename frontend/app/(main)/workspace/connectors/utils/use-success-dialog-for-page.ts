import { useEffect } from 'react';
import { useConnectorsStore } from '../store';
import { normalizeConnectorTypeKey } from './resolve-connector-type-param';

const keyOf = (type: string | null) => normalizeConnectorTypeKey(type ?? '');

/**
 * Whether the page of this `?connectorType=` shows the dialog of the connector just saved. It belongs to that
 * connector's own page: a save can end while another one is open, and leaving its page, however that is done,
 * drops the dialog.
 */
export function useSuccessDialogForPage(connectorTypeParam: string | null): boolean {
  const pageKey = keyOf(connectorTypeParam);
  const shown = useConnectorsStore((s) => s.showConfigSuccessDialog);
  const savedKey = useConnectorsStore((s) => keyOf(s.newlyConfiguredConnectorType));

  useEffect(() => {
    if (!pageKey) return;
    return () => {
      const store = useConnectorsStore.getState();
      // Another type was saved meanwhile: its dialog waits for its own page.
      if (store.newlyConfiguredConnectorType && keyOf(store.newlyConfiguredConnectorType) !== pageKey) return;
      store.setShowConfigSuccessDialog(false);
      store.setNewlyConfiguredConnectorId(null);
    };
  }, [pageKey]);

  return shown && (!savedKey || savedKey === pageKey);
}
