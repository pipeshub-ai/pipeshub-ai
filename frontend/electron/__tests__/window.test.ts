import test from 'node:test';
import * as assert from 'node:assert/strict';
import type { BrowserWindow } from 'electron';
import { revealWindow } from '../window';

function fakeWindow(over: Partial<Record<'visible' | 'minimized' | 'destroyed', boolean>> = {}) {
  const calls: string[] = [];
  const win = {
    isDestroyed: () => over.destroyed ?? false,
    isMinimized: () => over.minimized ?? false,
    isVisible: () => over.visible ?? true,
    restore: () => calls.push('restore'),
    show: () => calls.push('show'),
    focus: () => calls.push('focus'),
  } as unknown as BrowserWindow;
  return { win, calls };
}

test('a window hidden to the tray is shown again', () => {
  const { win, calls } = fakeWindow({ visible: false });
  assert.equal(revealWindow(win), true);
  assert.deepEqual(calls, ['show', 'focus']);
});

test('a visible or minimized window is brought to the front', () => {
  const visible = fakeWindow();
  revealWindow(visible.win);
  assert.deepEqual(visible.calls, ['focus']);
  const minimized = fakeWindow({ minimized: true });
  revealWindow(minimized.win);
  assert.deepEqual(minimized.calls, ['restore', 'focus']);
});

test('with no window left the caller is told, so it opens one', () => {
  assert.equal(revealWindow(null), false);
  const { win, calls } = fakeWindow({ destroyed: true });
  assert.equal(revealWindow(win), false);
  assert.deepEqual(calls, []);
});
