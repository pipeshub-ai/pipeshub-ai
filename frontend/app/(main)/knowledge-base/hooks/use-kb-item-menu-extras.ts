import type { KbItemMenuExtras, TableItem } from '../components/kb-list-view';

const NONE: KbItemMenuExtras = { actions: [], node: null };

/** Extra actions in an item's "…" menu, and anything they open. Editions plug in via config.ts. */
export function useKbItemMenuExtras(_item: TableItem): KbItemMenuExtras {
  return NONE;
}
