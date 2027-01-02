import { expect, type Locator, type Page } from '@playwright/test';
import { injectAxe } from '../../author-filters/support/axe';

/** Longer than anything of the app takes to come in. */
const SETTLES_WITHIN = 10_000;
const ICONS = '24px "Material Symbols Outlined"';

/** What still moves or fades in what is measured, or around it. What never ends, such as a spinner, is no reason to wait. */
const stillMoving = (measured: Locator): Promise<string[]> =>
  measured.evaluateAll((all) =>
    document.getAnimations()
      .filter((a) => a.playState === 'running' && a.effect?.getComputedTiming().endTime !== Infinity)
      .filter((a) => {
        const target = (a.effect as KeyframeEffect | null)?.target;
        return target && all.some((el) => el.contains(target) || target.contains(el));
      })
      .map((a) => (a as CSSAnimation).animationName ?? (a as CSSTransition).transitionProperty ?? a.id));

/** No violation of any rule inside `within`, but for the elements of `but`, whose reason stands where they are named. */
export async function expectAccessible(page: Page, within: string | Locator = 'main', but: string[] = []): Promise<void> {
  const measured = typeof within === 'string' ? page.locator(within) : within;
  await expect(measured, 'something to measure').not.toHaveCount(0);
  // An icon is a word in the icon font: until that font is there, the word counts as visible text of its button.
  await page.evaluate((font) => document.fonts.load(font), ICONS);
  await injectAxe(page);
  // What fades in is visible from its first frame, and its text is pale until the last one.
  await expect.poll(() => stillMoving(measured), { message: 'what is measured came to rest', timeout: SETTLES_WITHIN }).toEqual([]);
  const violations = await measured.evaluateAll(async (include, [exclude, font]) => {
    // Once more in the same step: styles that came in the meantime make the browser load the font anew.
    await document.fonts.load(font);
    const { axe } = window as unknown as { axe: { run: (ctx: unknown) => Promise<{ violations: { id: string; nodes: { html: string; failureSummary?: string }[] }[] }> } };
    const found = await axe.run({ include, exclude });
    return found.violations.map((v) => ({ id: v.id, nodes: v.nodes.map((n) => `${n.html.slice(0, 160)} ${n.failureSummary ?? ''}`) }));
  }, [but, ICONS] as const);
  expect(violations).toEqual([]);
}

/** Every animation of the page from here on takes `times` as long, those that start later too. */
export async function slowDown(page: Page, times: number): Promise<void> {
  const session = await page.context().newCDPSession(page);
  await session.send('Animation.enable');
  await session.send('Animation.setPlaybackRate', { playbackRate: 1 / times });
}
