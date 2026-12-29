'use client';

import { type CSSProperties, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';

export interface NodeMenuItem {
  key: string;
  icon: string;
  label: string;
  onClick: () => void;
  /** Part of the item above it. */
  indent?: boolean;
}

/**
 * The menu a right click opens on a node, here and in the data explorer: what can be done with this node now. It sits at the
 * pointer (kept inside the picture) and closes on a click elsewhere, on Escape, and after an item is chosen.
 */
export function NodeMenu({ x, y, label, items, onClose }: { x: number; y: number; label: string; items: NodeMenuItem[]; onClose: () => void }) {
  const ref = useRef<HTMLDivElement>(null);
  const [at, setAt] = useState({ left: x, top: y });

  // Kept inside the picture: it opens up or left of the pointer when there is no room below or right of it.
  useLayoutEffect(() => {
    const el = ref.current;
    const box = el?.parentElement;
    if (!el || !box) return;
    const left = x + el.offsetWidth > box.clientWidth - 8 ? Math.max(8, x - el.offsetWidth) : x;
    const top = y + el.offsetHeight > box.clientHeight - 8 ? Math.max(8, y - el.offsetHeight) : y;
    setAt({ left, top });
  }, [x, y, items.length]);

  useEffect(() => {
    const away = (e: MouseEvent) => {
      if (!ref.current?.contains(e.target as Node)) onClose();
    };
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onClose();
      }
    };
    window.addEventListener('mousedown', away);
    window.addEventListener('keydown', key, true);
    ref.current?.querySelector('button')?.focus({ preventScroll: true });
    return () => {
      window.removeEventListener('mousedown', away);
      window.removeEventListener('keydown', key, true);
    };
  }, [onClose]);

  return (
    <Card
      ref={ref}
      padding="none"
      role="menu"
      className="menu-in"
      aria-label={label}
      style={{ ...({ '--menu-origin': 'top left' } as CSSProperties), position: 'absolute', left: at.left, top: at.top, minWidth: 200, maxWidth: 320, zIndex: 6, boxShadow: 'var(--shadow-4)' }}
    >
      <Flex direction="column" p="1">
        {items.map((item) => (
          <Button
            key={item.key}
            type="button"
            role="menuitem"
            intent="quiet"
            icon={item.icon}
            onClick={item.onClick}
            style={{ justifyContent: 'flex-start', width: '100%', ...(item.indent ? { paddingLeft: 'var(--space-5)' } : {}) }}
          >
            <Text truncate>{item.label}</Text>
          </Button>
        ))}
      </Flex>
    </Card>
  );
}
