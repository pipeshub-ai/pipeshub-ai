import type { Locator, Page } from '@playwright/test';

/**
 * Makes the page's screen a touch screen, as on a phone: controls grow to 44px by `pointer: coarse` (globals.css
 * `.touch-size`), not by the window's width. For a spec that picks its look inside the test, where `hasTouch` can no
 * longer be set.
 */
export async function emulateTouchScreen(page: Page): Promise<void> {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 5 });
}

/**
 * A measured side to a hundredth of a pixel: a 44px control that sits at a fraction of a pixel can come back a
 * float's rounding short (43.9999924).
 */
export function toHundredths(px: number): number {
  return Math.round(px * 100) / 100;
}

/** A control's box for a touch size check, each side to a hundredth of a pixel; 0 by 0 when it is not drawn. */
export async function touchBox(control: Locator): Promise<{ width: number; height: number }> {
  const box = await control.boundingBox();
  return { width: toHundredths(box?.width ?? 0), height: toHundredths(box?.height ?? 0) };
}
