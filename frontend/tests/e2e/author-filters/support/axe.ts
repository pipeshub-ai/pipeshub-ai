/**
 * Puts axe-core on the page the way the other a11y specs do: its source is evaluated in the page through the
 * browser's debugging protocol. `page.addScriptTag` adds an inline script element instead, which the
 * Content-Security-Policy of the served app (script-src without 'unsafe-inline') refuses. The policy stays as it is.
 */
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import type { Page } from '@playwright/test';

const AXE_SOURCE = readFileSync(createRequire(__filename).resolve('axe-core/axe.min.js'), 'utf8');

export async function injectAxe(page: Page): Promise<void> {
  if (!(await page.evaluate(() => 'axe' in window))) await page.evaluate(AXE_SOURCE);
}
