'use client';

import { useEffect, useState } from 'react';
import { flushSync } from 'react-dom';

/**
 * True while the browser makes a sheet of paper of the page, whoever asked for it: times are said in full then, and each tile
 * says what it counts. The dark theme would print light letters on white, so the light one stands in for it. The layout is
 * in print.css.
 */
export function usePrinting(): boolean {
  const [printing, setPrinting] = useState(false);
  useEffect(() => {
    let dark: Element[] = [];
    const before = () => {
      dark = [...document.querySelectorAll('.dark')];
      for (const element of dark) element.classList.replace('dark', 'light');
      // The sheet is drawn as soon as this returns.
      flushSync(() => setPrinting(true));
    };
    const after = () => {
      for (const element of dark) element.classList.replace('light', 'dark');
      dark = [];
      setPrinting(false);
    };
    window.addEventListener('beforeprint', before);
    window.addEventListener('afterprint', after);
    return () => {
      window.removeEventListener('beforeprint', before);
      window.removeEventListener('afterprint', after);
      after();
    };
  }, []);
  return printing;
}
