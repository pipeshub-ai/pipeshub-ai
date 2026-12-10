'use client';

import { IconButton, Kbd, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/**
 * Folds a side panel to its edge strip (or opens it from there), shown in the panel's own header. The shortcut is
 * [ for the collections and ] for the details.
 */
export function FoldButton({ side, open, label, onClick }: { side: 'left' | 'right'; open: boolean; label: string; onClick: () => void }) {
  return (
    <Tooltip content={<>{label} <Kbd>{side === 'left' ? '[' : ']'}</Kbd></>} side={side === 'left' ? 'right' : 'left'}>
      <IconButton size="1" variant="ghost" color="gray" aria-label={label} onClick={onClick}>
        <MaterialIcon name={`${side}_panel_${open ? 'close' : 'open'}`} size={16} />
      </IconButton>
    </Tooltip>
  );
}
