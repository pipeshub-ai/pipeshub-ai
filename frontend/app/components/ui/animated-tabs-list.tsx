'use client';

import React, { forwardRef, useLayoutEffect, useRef } from 'react';
import { Tabs } from '@radix-ui/themes';

type TabsListProps = React.ComponentPropsWithoutRef<typeof Tabs.List>;

/**
 * Radix `Tabs.List` whose active-tab underline slides to the newly selected tab instead of
 * jumping. The underline is one element drawn by globals.css (`.tabs-slide`) from the
 * `--tab-left` / `--tab-top` / `--tab-width` variables measured here from the active trigger,
 * so a list that wraps onto a second row or scrolls sideways still puts it under the right tab.
 * Takes every `Tabs.List` prop, so it drops in for one.
 */
export const AnimatedTabsList = forwardRef<HTMLDivElement, TabsListProps>(function AnimatedTabsList(
  { className, children, ...rest },
  forwardedRef
) {
  const ref = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const list = ref.current;
    if (!list) return;
    const place = () => {
      const active = list.querySelector<HTMLElement>('[role="tab"][data-state="active"]');
      if (!active) {
        list.style.setProperty('--tab-width', '0px');
        return;
      }
      const l = list.getBoundingClientRect();
      const a = active.getBoundingClientRect();
      list.style.setProperty('--tab-left', `${a.left - l.left + list.scrollLeft}px`);
      list.style.setProperty('--tab-top', `${a.bottom - l.top + list.scrollTop - 2}px`);
      list.style.setProperty('--tab-width', `${a.width}px`);
    };
    place();
    // The first placement must not animate in from nothing
    const raf = requestAnimationFrame(() => list.setAttribute('data-ready', ''));
    const mo = new MutationObserver(place);
    mo.observe(list, { attributes: true, attributeFilter: ['data-state'], childList: true, subtree: true });
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(place) : null;
    ro?.observe(list);
    list.querySelectorAll('[role="tab"]').forEach((b) => ro?.observe(b));
    return () => {
      cancelAnimationFrame(raf);
      mo.disconnect();
      ro?.disconnect();
    };
  }, []);

  const setRefs = (node: HTMLDivElement | null) => {
    ref.current = node;
    if (typeof forwardedRef === 'function') forwardedRef(node);
    else if (forwardedRef) forwardedRef.current = node;
  };

  return (
    <Tabs.List ref={setRefs} className={className ? `tabs-slide ${className}` : 'tabs-slide'} {...rest}>
      {children}
    </Tabs.List>
  );
});
