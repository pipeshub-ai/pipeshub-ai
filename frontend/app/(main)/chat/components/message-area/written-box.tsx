'use client';

import React, { useContext, useEffect, useRef } from 'react';
import { Box } from '@radix-ui/themes';
import { goesAlong } from './keep-on-screen';

/** The answer around is being written. */
export const WritingContext = React.createContext(false);

/**
 * A box no taller than its style allows (code, a table), which scrolls inside. While the chat goes along with an answer
 * being written, the box goes along with its own newest line: past its height the rest was written out of sight, and
 * the page stood still. The reader's own way up, in the box or in the chat, ends that; back at its end, it goes on.
 */
export function WrittenBox({ children, ...props }: React.ComponentProps<typeof Box>) {
  const ref = useRef<HTMLDivElement>(null);
  const writing = useContext(WritingContext);
  useEffect(() => {
    const box = ref.current;
    const inside = box?.firstElementChild;
    if (!writing || !box || !inside || typeof ResizeObserver === 'undefined') return undefined;
    const atEnd = () => box.scrollHeight - box.clientHeight - box.scrollTop <= 1;
    let top = box.scrollTop;
    let along = atEnd();
    const onScroll = () => {
      if (box.scrollTop < top - 0.5) along = false;
      else if (atEnd()) along = true;
      top = box.scrollTop;
    };
    const observer = new ResizeObserver(() => {
      if (!along || !goesAlong(box)) return;
      box.scrollTop = box.scrollHeight;
      top = box.scrollTop;
    });
    observer.observe(inside);
    box.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      observer.disconnect();
      box.removeEventListener('scroll', onScroll);
    };
  }, [writing]);
  return (
    <Box ref={ref} {...props}>
      {children}
    </Box>
  );
}
