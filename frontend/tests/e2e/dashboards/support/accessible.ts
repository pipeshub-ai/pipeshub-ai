import { expect, type Page } from '@playwright/test';
import { injectAxe } from '../../author-filters/support/axe';

/** No violation of any rule inside `within`, but for the elements of `but`, whose reason stands where they are named. */
export async function expectAccessible(page: Page, within = 'main', but: string[] = []): Promise<void> {
  // An icon is a word in the icon font: until that font is there, the word counts as visible text of its button.
  await page.evaluate(() => document.fonts.load('24px "Material Symbols Outlined"'));
  await injectAxe(page);
  const violations = await page.evaluate(async ([root, ...exclude]) => {
    const { axe } = window as unknown as { axe: { run: (ctx: unknown) => Promise<{ violations: { id: string; nodes: { html: string; failureSummary?: string }[] }[] }> } };
    const found = await axe.run({ include: [root], exclude });
    return found.violations.map((v) => ({ id: v.id, nodes: v.nodes.map((n) => `${n.html.slice(0, 160)} ${n.failureSummary ?? ''}`) }));
  }, [within, ...but]);
  expect(violations).toEqual([]);
}
