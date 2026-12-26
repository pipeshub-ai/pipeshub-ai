import type { BrowserWindow } from 'electron';

/** Brings the window to the front, also when "keep running in the tray" hid it: focus() alone leaves it hidden. */
export function revealWindow(win: BrowserWindow | null): boolean {
  if (!win || win.isDestroyed()) return false;
  if (win.isMinimized()) win.restore();
  if (!win.isVisible()) win.show();
  win.focus();
  return true;
}
