'use client';

import React, { useLayoutEffect, useRef } from 'react';
import { Tabs } from '@radix-ui/themes';

/**
 * Radix `Tabs.List` whose active-tab underline slides to the newly selected tab instead of
 * jumping. The underline is one element drawn by globals.css (`.tabs-slide`) from the
 * `--tab-left` / `--tab-width` variables measured here from the active trigger.
 */
export function AnimatedTabsList({
  children,
  style,
  size,
}: {
  children: React.ReactNode;
  style?: React.CSSProperties;
  size?: React.ComponentProps<typeof Tabs.List>['size'];
}) {
  const ref = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const list = ref.current;
    if (!list) return;
    const place = () => {
      const active = list.querySelector<HTMLElement>('[data-state="active"]');
      if (!active) return;
      const l = list.getBoundingClientRect();
      const a = active.getBoundingClientRect();
      list.style.setProperty('--tab-left', `${a.left - l.left + list.scrollLeft}px`);
      list.style.setProperty('--tab-width', `${a.width}px`);
    };
    place();
    // The first placement must not animate in from nothing
    const raf = requestAnimationFrame(() => list.setAttribute('data-ready', ''));
    const mo = new MutationObserver(place);
    mo.observe(list, { attributes: true, attributeFilter: ['data-state'], childList: true, subtree: true });
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(place) : null;
    ro?.observe(list);
    list.querySelectorAll('button').forEach((b) => ro?.observe(b));
    return () => {
      cancelAnimationFrame(raf);
      mo.disconnect();
      ro?.disconnect();
    };
  }, []);

  return (
    <Tabs.List ref={ref} size={size} className="tabs-slide" style={style}>
      {children}
    </Tabs.List>
  );
}
