'use client';

import { type CSSProperties, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Card, Flex } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

export interface NodeMenuItem {
  key: string;
  icon: string;
  label: string;
  onClick: () => void;
}

/**
 * The menu a right click opens on a node, as the data explorer has: what can be done with this node now. It sits at the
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
    <Card ref={ref} size="1" role="menu" className="menu-in" aria-label={label} style={{ ...({ '--menu-origin': 'top left' } as CSSProperties), position: 'absolute', left: at.left, top: at.top, minWidth: 200, maxWidth: 320, padding: 4, zIndex: 6, boxShadow: 'var(--shadow-4)' }}>
      <Flex direction="column">
        {items.map((item) => (
          <MenuButton key={item.key} item={item} />
        ))}
      </Flex>
    </Card>
  );
}

function MenuButton({ item }: { item: NodeMenuItem }) {
  const [hover, setHover] = useState(false);
  return (
    <button
      type="button"
      role="menuitem"
      onClick={item.onClick}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      onFocus={() => setHover(true)}
      onBlur={() => setHover(false)}
      style={{
        all: 'unset', boxSizing: 'border-box', display: 'flex', alignItems: 'center', gap: 8, minHeight: 32, padding: '4px 8px',
        borderRadius: 'var(--radius-2)', cursor: 'pointer', background: hover ? 'var(--accent-a3)' : 'transparent',
        fontSize: 'var(--font-size-2)', color: 'var(--gray-12)',
      }}
    >
      <MaterialIcon name={item.icon} size={16} color="var(--gray-11)" />
      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{item.label}</span>
    </button>
  );
}
