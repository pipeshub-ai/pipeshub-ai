/**
 * Icons stay empty boxes until their font has loaded, never their ligature's letters: the inline script marks each
 * icon font ready on <html> once the browser reports it loaded, and marks both when the browser has no font API.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import { IconFontScript } from '../icon-font-script';

type Face = { family: string; status: string };

function run(fonts: unknown) {
  const html = renderToStaticMarkup(<IconFontScript />);
  const source = html.replace(/^<script>/, '').replace(/<\/script>$/, '');
  Object.defineProperty(document, 'fonts', { value: fonts, configurable: true });
  new Function(source)();
}

function fakeFonts(faces: Face[]) {
  const listeners: Array<{ type: string; fn: () => void }> = [];
  let settle = () => {};
  const fonts = {
    faces,
    forEach: (fn: (face: Face) => void) => faces.forEach(fn),
    addEventListener: (type: string, fn: () => void) => listeners.push({ type, fn }),
    ready: new Promise<void>(() => undefined),
    fire: (type = 'loadingdone') => listeners.filter((l) => l.type === type).forEach((l) => l.fn()),
    // As the browser does: while fonts load, `ready` is a new promise that settles once they have.
    startLoading: () => {
      fonts.ready = new Promise<void>((resolve) => (settle = resolve));
      fonts.fire('loading');
    },
    settle: () => settle(),
  };
  return fonts;
}

const classes = () => [...document.documentElement.classList].filter((c) => c.startsWith('icons-')).sort();

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  document.documentElement.classList.remove('icons-outlined-ready', 'icons-filled-ready');
});

describe('IconFontScript', () => {
  it('marks a font ready only once it has loaded, including after a later load', () => {
    const fonts = fakeFonts([
      { family: '"Material Symbols Outlined"', status: 'loading' },
      { family: 'Material Icons', status: 'loaded' },
      { family: 'Inter', status: 'loaded' },
    ]);
    run(fonts);
    expect(classes()).toEqual(['icons-filled-ready']);
    fonts.faces[0]!.status = 'loaded';
    fonts.fire();
    expect(classes()).toEqual(['icons-filled-ready', 'icons-outlined-ready']);
  });

  it('marks a font ready once `ready` settles after a `loading` event, with no `loadingdone` (WebKit)', async () => {
    const fonts = fakeFonts([{ family: 'Material Symbols Outlined', status: 'unloaded' }]);
    run(fonts);
    fonts.startLoading();
    fonts.faces[0]!.status = 'loaded';
    fonts.settle();
    await Promise.resolve();
    expect(classes()).toEqual(['icons-outlined-ready']);
  });

  it('marks both ready after 3 s when a font never reports loaded, so icons never stay invisible', () => {
    const fonts = fakeFonts([{ family: 'Material Symbols Outlined', status: 'loading' }]);
    run(fonts);
    vi.advanceTimersByTime(2999);
    expect(classes()).toEqual([]);
    vi.advanceTimersByTime(1);
    expect(classes()).toEqual(['icons-filled-ready', 'icons-outlined-ready']);
  });

  it('marks both ready where the browser has no font loading API', () => {
    run(undefined);
    expect(classes()).toEqual(['icons-filled-ready', 'icons-outlined-ready']);
  });
});
