import type { Page } from '@playwright/test';
import path from 'node:path';

/**
 * Evidence screenshots, only when AF_SHOTS_DIR is set (a review run), named by surface, theme and width.
 * The theme comes from the project's colour scheme (AF_THEME=dark runs the same journeys in dark).
 */
export async function shoot(page: Page, name: string): Promise<void> {
  const dir = process.env.AF_SHOTS_DIR;
  if (!dir) return;
  const theme = process.env.AF_THEME === 'dark' ? 'dark' : 'light';
  const width = page.viewportSize()?.width ?? 0;
  await page.screenshot({ path: path.join(dir, `${name}-${theme}-${width}.png`) });
}
