/** What a journey looks through to say that somebody was told nothing: every answer the browser was given. */
import type { Page, Request } from '@playwright/test';

export interface Answer {
  url: string;
  body: string;
}

export interface Answers {
  /** Every answer so far, whole. What is still asked for or being read is waited for; one that can't be read is an error. */
  all(): Promise<Answer[]>;
}

/** How long something that was asked for may take. */
const WITHIN_MS = 60_000;

/**
 * The answers of the API from now on. One that is not looked at could hold the very word a journey says is in none, so none is
 * left out silently but: a redirect, which holds nothing; one the page broke off, and so never had; and a stream of a chat,
 * which can stay open as long as its page and is here only once it has ended.
 */
export function answersOf(page: Page, withinMs = WITHIN_MS): Answers {
  const whole: Answer[] = [];
  const unread: string[] = [];
  const open = new Map<Request, Promise<void>>();

  async function read(request: Request): Promise<void> {
    const response = await request.response();
    if (!response || (response.status() >= 300 && response.status() < 400)) return;
    const given = response.text().then((body) => void whole.push({ url: request.url(), body }));
    if ((response.headers()['content-type'] ?? '').startsWith('text/event-stream')) return void given.catch(() => undefined);
    await given.catch((error: unknown) => {
      if (!request.failure()) throw error;
    });
  }

  page.on('request', (request) => {
    if (!request.url().includes('/api/')) return;
    const reading = read(request)
      .catch((error: unknown) => void unread.push(`${request.url()}: ${String(error)}`))
      .finally(() => open.delete(request));
    open.set(request, reading);
  });

  /** Whether nothing was asked for or being read any more, in the time there was. */
  async function settled(): Promise<boolean> {
    const until = Date.now() + withinMs;
    while (open.size > 0 && Date.now() < until) {
      let timer: NodeJS.Timeout | undefined;
      const late = new Promise<void>((done) => (timer = setTimeout(done, until - Date.now())));
      await Promise.race([Promise.all(open.values()), late]);
      clearTimeout(timer);
    }
    return open.size === 0;
  }

  // The browser forgets the answers of a page that is left: they are read before.
  const [goto, reload] = [page.goto.bind(page), page.reload.bind(page)];
  page.goto = async (...to) => {
    await settled();
    return goto(...to);
  };
  page.reload = async (...how) => {
    await settled();
    return reload(...how);
  };

  return {
    async all() {
      if (!(await settled())) throw new Error(`still no whole answer from ${[...open.keys()].map((r) => r.url()).join(', ')}`);
      if (unread.length > 0) throw new Error(`answers that could not be read: ${unread.join('; ')}`);
      return [...whole];
    },
  };
}
