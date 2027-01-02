'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import type { Tiles } from './refresh';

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

export interface Printing {
  /** The rest of the tables is being read. */
  waiting: boolean;
  print: () => void;
  /** With the rows that are here by now. */
  printNow: () => void;
  cancel: () => void;
}

/**
 * Our own Print: first the rows that the tables do not show yet. The browser's print command waits for nothing, and `readForPaper` has
 * its limits: where rows are missing, the table says so on paper (`onPaper` of a tile).
 */
export function usePrint(tiles: Tiles): Printing {
  const [waiting, setWaiting] = useState(false);
  const going = useRef<AbortController | null>(null);
  const delayed = useRef<ReturnType<typeof setTimeout>>(undefined);
  const cancel = useCallback(() => {
    clearTimeout(delayed.current);
    going.current?.abort();
    going.current = null;
    setWaiting(false);
  }, []);
  useEffect(() => cancel, [cancel]);

  const print = async () => {
    if (going.current) return;
    const mine = new AbortController();
    const reading = tiles.readForPaper(mine.signal);
    if (reading) {
      going.current = mine;
      setWaiting(true);
      const isThere = await reading;
      if (going.current !== mine) return;
      cancel();
      // Its values are gone: it was refused, or somebody saved another version.
      if (!isThere) return;
    }
    // Once the menu or the dialog is gone.
    clearTimeout(delayed.current);
    delayed.current = setTimeout(() => window.print(), 100);
  };
  return { waiting, print: () => void print(), printNow: () => going.current?.abort(), cancel };
}
