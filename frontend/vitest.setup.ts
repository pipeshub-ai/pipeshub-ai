import { cleanup, configure } from '@testing-library/react';
import { afterEach, vi } from 'vitest';

// How long `findBy…` and `waitFor` look for what they expect. They return as soon as it is there, so only a failing test
// waits this long. The default, one second, failed tests that render a few pages of a list on a busy CI runner.
// Kept under vitest.config.ts's `testTimeout`, so a failure still says what was missing.
configure({ asyncUtilTimeout: 5_000 });

// With `globals: false` Testing Library cannot register its own cleanup, so a test that forgets
// to unmount leaves components (and their timers) alive past jsdom teardown.
afterEach(() => {
  cleanup();
});

// jsdom sends a relative URL to its own origin (http://localhost:3000), where a real server may be listening. A
// request there that no test mocked fails as it would with nothing listening, without opening a socket.
if (typeof XMLHttpRequest !== 'undefined') {
  const { open, send } = XMLHttpRequest.prototype;
  // Taken before any test fakes the timers, which must not hold the failure back.
  const later = globalThis.setTimeout.bind(globalThis);
  const offline = new WeakSet<XMLHttpRequest>();
  XMLHttpRequest.prototype.open = function (this: XMLHttpRequest, method: string, url: string | URL, ...rest: unknown[]) {
    const base = window.location.href;
    if (URL.canParse(url, base) && new URL(url, base).origin === window.location.origin) offline.add(this);
    else offline.delete(this);
    return (open as (...args: unknown[]) => void).call(this, method, url, ...rest);
  } as typeof open;
  XMLHttpRequest.prototype.send = function (this: XMLHttpRequest, body?: Document | XMLHttpRequestBodyInit | null) {
    if (!offline.has(this)) return send.call(this, body);
    later(() => ['error', 'loadend'].forEach((type) => this.dispatchEvent(new ProgressEvent(type))));
  };
}

/**
 * The one browser style a unit test's accessibility tree needs (CJ14-FU-3): a Radix Themes tab trigger renders a
 * second, sizing-only copy of its label that Radix's stylesheet hides with `visibility: hidden`. jsdom loads no
 * stylesheet, so a tab was named twice ("Jobs Jobs") and tests matched names by prefix. With the rule, testing
 * library names a tab as a browser does.
 */
if (typeof document !== 'undefined') {
  const style = document.createElement('style');
  style.textContent = '.rt-BaseTabListTriggerInnerHidden { visibility: hidden; }';
  document.head.appendChild(style);
}

// A Radix Themes Select (the Labs language picker) mounts a scroll area that observes its size; jsdom has no
// ResizeObserver, so every test that renders such a page would otherwise polyfill it on its own.
if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
}

// Radix Select brings the current item into view as its list opens; jsdom has no layout and no scrollIntoView.
if (typeof Element !== 'undefined') Element.prototype.scrollIntoView ??= () => {};
// The upload gates ask the server first; a test that is not about that answers "ready" at once, as a set-up install does.
vi.mock('@/lib/api/upload-readiness', () => ({
  checkUploadReady: vi.fn(async () => true),
  uploadKnownReady: vi.fn(() => true),
  refusedPictures: vi.fn(async () => []),
}));
