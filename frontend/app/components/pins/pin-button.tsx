'use client';

import { IconButton } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { isPinned, usePinnedItems, usePinsEnabled, useTogglePin, type Pinnable } from './use-pins';

/**
 * Pins the item of a page, or unpins it. A page only places it: it asks for the pins itself, and is not there while pins are off.
 * Until they are known it can't be pressed, and keeps its place so that the buttons beside it don't move. Its name says what a
 * press does, so it has no pressed state beside it.
 */
export function PinButton({ item }: { item: Pinnable }) {
  const { t } = useTranslation();
  const enabled = usePinsEnabled();
  const { items } = usePinnedItems();
  const toggle = useTogglePin();
  if (!enabled) return null;
  const pinned = isPinned(items, item);
  const label = t(pinned ? 'pins.unpinNamed' : 'pins.pinNamed', { name: item.title });
  return (
    <IconButton
      type="button"
      variant="ghost"
      size="2"
      color={pinned ? undefined : 'gray'}
      disabled={items === null}
      className="touch-hit"
      style={{ margin: 0 }}
      aria-label={label}
      title={pinned ? t('pins.unpin') : t('pins.pin')}
      onClick={() => void toggle(item)}
    >
      <MaterialIcon name={pinned ? 'keep_off' : 'keep'} size={18} />
    </IconButton>
  );
}
