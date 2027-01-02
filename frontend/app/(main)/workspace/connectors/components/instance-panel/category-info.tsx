'use client';

import { useRef, useState } from 'react';
import { Flex, Popover, Text } from '@radix-ui/themes';

/**
 * An info button listing what a count takes in. A mouse opens it by hovering; a tap, click, Enter or Space opens
 * it too, and Escape or an outside tap closes it, since a hover-only tooltip shows nothing on touch. It sits beside
 * the count's button, never inside it, so tapping it cannot open the records list.
 */
export function CategoryInfo({ label, categories }: { label: string; categories: string[] }) {
  const [open, setOpen] = useState(false);
  const pointer = useRef<string | null>(null);
  const closedByHover = useRef(false);
  // A finger has no hover: its enter and leave come with the tap, which toggles it instead.
  const hover = (next: boolean) => (e: React.PointerEvent) => {
    // Leaving after Escape closed it is not a close, and must not mark the next one as the hover's.
    if (e.pointerType === 'touch' || next === open) return;
    closedByHover.current = !next;
    setOpen(next);
  };
  return (
    <Popover.Root open={open} onOpenChange={setOpen}>
      <Popover.Trigger>
        <button
          type="button"
          aria-label={label}
          className="touch-size"
          onPointerEnter={hover(true)}
          onPointerLeave={hover(false)}
          onPointerDown={(e) => { pointer.current = e.pointerType; }}
          onClick={(e) => {
            // Hovering already opened it: a click must not toggle it shut under the pointer. Closed, it opens.
            if (open && pointer.current && pointer.current !== 'touch') e.preventDefault();
            pointer.current = null;
          }}
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            flexShrink: 0,
            padding: 2,
            background: 'none',
            border: 'none',
            cursor: 'pointer',
            color: 'var(--gray-11)',
            borderRadius: 'var(--radius-full)',
          }}
        >
          {/* An SVG, not an icon-font ligature, whose text would differ from the aria-label (WCAG 2.5.3). */}
          <svg aria-hidden="true" focusable="false" width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
            <path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm1 15h-2v-6h2v6zm0-8h-2V7h2v2z" />
          </svg>
        </button>
      </Popover.Trigger>
      <Popover.Content
        size="1"
        style={{ maxWidth: 'min(280px, calc(100vw - 32px))' }}
        // Opened by hovering, it must not pull focus away from where the reader is.
        onOpenAutoFocus={(e) => e.preventDefault()}
        // Nor closed by the pointer leaving; Escape still hands focus back to the button.
        onCloseAutoFocus={(e) => {
          if (closedByHover.current) e.preventDefault();
          closedByHover.current = false;
        }}
      >
        <Flex direction="column" gap="1">
          {categories.map((c) => (
            <Text key={c} size="2" style={{ color: 'var(--gray-12)' }}>{c}</Text>
          ))}
        </Flex>
      </Popover.Content>
    </Popover.Root>
  );
}
