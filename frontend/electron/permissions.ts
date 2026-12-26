/**
 * What a page in the desktop app may ask the browser for. Chromium shows no prompt of its own here, so whatever is
 * granted is granted silently: only what the app uses, and only to the app's own page.
 */
import { isAppUrl } from './navigation';

export interface PermissionAsk {
  permission: string;
  requestingUrl: string | undefined;
  isMainFrame: boolean;
  /** For `media`: what is asked for. */
  media?: readonly string[];
}

// Copying text and images, the desktop notices, and reaching a server on this computer or on the person's own network,
// which Chromium asks about since version 142.
const APP_PERMISSIONS = new Set([
  'clipboard-sanitized-write',
  'notifications',
  'local-network',
  'local-network-access',
  'loopback-network',
]);

export function mayGrant(ask: PermissionAsk, scheme: string): boolean {
  // A video or document in a frame of a preview may fill the screen; Escape leaves it.
  if (ask.permission === 'fullscreen') return true;
  if (!ask.isMainFrame || !ask.requestingUrl || !isAppUrl(ask.requestingUrl, scheme)) return false;
  // Voice input records sound; nothing in the app uses the camera.
  if (ask.permission === 'media') return !!ask.media?.length && ask.media.every((kind) => kind === 'audio');
  return APP_PERMISSIONS.has(ask.permission);
}
