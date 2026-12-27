import type { Page } from '@playwright/test';

/**
 * Makes the page's screen a touch screen, as on a phone: controls grow to 44px by `pointer: coarse` (globals.css
 * `.touch-size`), not by the window's width. For a spec that picks its look inside the test, where `hasTouch` can no
 * longer be set.
 */
export async function emulateTouchScreen(page: Page): Promise<void> {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 5 });
}
