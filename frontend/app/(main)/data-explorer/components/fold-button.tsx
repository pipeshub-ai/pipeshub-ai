'use client';

import type { Ref } from 'react';
import { Flex, Kbd, Tooltip } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';

/**
 * Folds a side panel to its edge strip (or opens it from there), shown in the panel's own header. The shortcut is
 * [ for the collections and ] for the details.
 */
export function FoldButton({ side, open, label, onClick }: { side: 'left' | 'right'; open: boolean; label: string; onClick: () => void }) {
  return (
    <Tooltip content={<>{label} <Kbd>{side === 'left' ? '[' : ']'}</Kbd></>} side={side === 'left' ? 'right' : 'left'}>
      <IconButton size={open ? 'sm' : 'md'} icon={`${side}_panel_${open ? 'close' : 'open'}`} aria-label={label} onClick={onClick} />
    </Tooltip>
  );
}

/**
 * What is left of a folded panel: a thin strip at the edge that opens it again. The details strip shows a dot while
 * something is selected, so a selection made with the panel folded is not missed.
 */
export function PanelRail({ side, label, marked, onOpen, buttonWrap }: {
  side: 'left' | 'right';
  label: string;
  marked?: boolean;
  onOpen: () => void;
  /** The box around the button, for a page that gives the focus back to it. */
  buttonWrap?: Ref<HTMLSpanElement>;
}) {
  return (
    <Flex
      direction="column"
      align="center"
      gap="2"
      py="2"
      style={{ width: 40, flexShrink: 0, background: 'var(--color-panel-solid)', [side === 'left' ? 'borderRight' : 'borderLeft']: '1px solid var(--gray-a4)' }}
    >
      <span ref={buttonWrap} style={{ display: 'inline-flex' }}>
        <FoldButton side={side} open={false} label={label} onClick={onOpen} />
      </span>
      {marked ? <span aria-hidden="true" className="pop-in" style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--accent-9)' }} /> : null}
    </Flex>
  );
}
