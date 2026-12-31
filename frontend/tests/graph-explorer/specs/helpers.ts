import { expect, type Page } from '@playwright/test';
import en from '../../../lib/i18n/locales/en-US.json';

type Fake = {
  persona: 'owner' | 'bob';
  revoked: Set<number>;
  outage: boolean;
  latencyMs: number;
  searchReadCap: number;
  status: string;
  incomplete: boolean;
  hubs: string[];
  fileOf: (id: string) => number | undefined;
  visibleNeighbours: (id: string, direction?: string, includeTests?: boolean, types?: string[]) => string[];
  canSeeId: (id: string, includeTests?: boolean) => boolean;
  idsInFile: (file: number) => number[] | string[];
};

/** Open the explorer at `path` with the fake backend fast, and any errors from the page collected. */
export async function openExplorer(
  page: Page,
  path = '/',
  init: { latencyMs?: number; persona?: 'owner' | 'bob'; outage?: boolean; dense?: boolean; status?: string } = {},
) {
  const errors: string[] = [];
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
  page.on('console', (m) => {
    // The font and icon CDN are not reachable in CI; nothing else may be an error.
    if (m.type() === 'error' && !/Failed to load resource/.test(m.text())) errors.push(m.text());
  });
  // The fake starts in this state, before the explorer's first request, so a link that resolves on load sees it.
  await page.addInitScript((state) => ((window as unknown as { __fakeInit: unknown }).__fakeInit = state), init);
  await page.goto(path);
  return { errors };
}

/** Run `fn` in the page with the fake backend (and one JSON-able argument). */
export const fake = <T, A = undefined>(page: Page, fn: (f: Fake, arg: A) => T, arg?: A): Promise<T> =>
  page.evaluate(`(${fn.toString()})(window.__fake, ${JSON.stringify(arg ?? null)})`) as Promise<T>;

/** The file (0 to 79) a block id belongs to: 25 blocks a file. */
export const fileOfId = (id: string) => Math.floor(Number(id.replace('block:b', '')) / 25);

/** The name the fake gives a function's block id. */
export const nameOfId = (id: string) => `fn_${Number(id.replace('block:b', ''))}`;

/** The badge on the centre row, read from the product's own English strings so a rewording cannot break the specs. */
export const FOCUS_BADGE: string = en.graph.ui.table.focus;
/** The explorer's own words for its controls, so a rewording cannot break the specs. */
export const UI = {
  title: en.graph.knowledgeTitle,
  open: en.graph.ui.open,
  expand: en.graph.ui.expand,
  more: en.graph.ui.loadMore,
  findCode: en.graph.code.searchTitle,
  showList: en.graph.ui.showTable,
  showGraph: en.graph.ui.showGraph,
  zoomOut: en.dataExplorer.canvas.zoomOut,
  showDetails: en.graph.ui.showDetails,
  caption: en.graph.ui.table.caption,
  notAvailable: en.graph.error.notAvailable,
  usedBy: en.graph.ui.direction.inbound,
  uses: en.graph.ui.direction.outbound,
};
/** What the harness's Sigma wrapper (harness/stubs/sigma.ts) tells about the picture on screen. */
type Picture = {
  created: () => number;
  nodeIds: () => string[];
  edgeTypes: () => string[];
  selected: () => string[];
  nodePoint: (id: string) => { x: number; y: number } | null;
  edgePoint: (type: string) => { x: number; y: number; id: string } | null;
  zoom: () => number;
};

/** Ask the picture, once one was drawn: before that an empty answer would say nothing. */
async function picture<K extends Exclude<keyof Picture, 'created'>>(page: Page, what: K, ...args: Parameters<Picture[K]>): Promise<ReturnType<Picture[K]>> {
  await expect.poll(() => page.evaluate(() => (window as unknown as { __picture?: Picture }).__picture?.created() ?? 0), { message: 'a picture was drawn' }).toBeGreaterThan(0);
  return page.evaluate(
    ([name, given]) => (window as unknown as { __picture: Record<string, (...a: string[]) => unknown> }).__picture[name](...given),
    [what, args] as [string, string[]],
  ) as Promise<ReturnType<Picture[K]>>;
}

export const drawnNodeIds = (page: Page) => picture(page, 'nodeIds');

/** The edge types drawn, one entry per edge. */
export const drawnEdgeTypes = (page: Page) => picture(page, 'edgeTypes');

/** The node drawn as selected. */
export const drawnSelected = (page: Page) => picture(page, 'selected');

export const drawnZoom = (page: Page) => picture(page, 'zoom');

/** A place in the picture once it stopped moving: new nodes spring into place and the camera glides after them. */
async function settled<T extends { x: number; y: number } | null>(page: Page, read: () => Promise<T>): Promise<T> {
  let last = await read();
  await expect.poll(async () => {
    const before = last;
    await page.waitForTimeout(150);
    last = await read();
    return before && last ? Math.hypot(before.x - last.x, before.y - last.y) : before === last ? 0 : Infinity;
  }, { message: 'the picture came to rest', timeout: 15_000 }).toBeLessThan(0.5);
  return last;
}

/** Where a node is drawn, in page pixels, for clicking exactly on it. */
export const nodePoint = (page: Page, id: string) => settled(page, () => picture(page, 'nodePoint', id));

/** Where an edge of `type` is drawn (its middle), in page pixels. */
export const edgePoint = (page: Page, type: string) => settled(page, () => picture(page, 'edgePoint', type));

export const urlParams = (page: Page) => new URL(page.url()).searchParams;

/** Wait until the picture holds at least `n` nodes. */
export const waitForNodes = (page: Page, n = 1) => expect.poll(async () => (await drawnNodeIds(page)).length, { timeout: 15_000 }).toBeGreaterThanOrEqual(n);

/** The labels listed in the table view (switch to it first): each row's name, without its badge or file. */
export async function tableLabels(page: Page): Promise<string[]> {
  return page.getByRole('rowheader').evaluateAll((els) => els.map((e) => (e.querySelector('span')?.textContent ?? '').trim()));
}

/** A table row's name (without its badge or file). */
export const rowName = async (row: import('@playwright/test').Locator) => ((await row.getByRole('rowheader').locator('span').first().textContent()) ?? '').trim();

export const notices = (page: Page) => page.locator('[role=status], [role=alert]').allInnerTexts();

/** The direction control is a segmented control whose items read "Used by", "Both", "Uses", in that order. */
export const direction = (page: Page, which: 'any' | 'inbound' | 'outbound') =>
  page.locator('button[role=radio]').nth(['inbound', 'any', 'outbound'].indexOf(which));

/** No call is in flight: the picture's container is not marked busy. */
export const idle = (page: Page) => expect(page.locator('[aria-busy=true]')).toHaveCount(0);
