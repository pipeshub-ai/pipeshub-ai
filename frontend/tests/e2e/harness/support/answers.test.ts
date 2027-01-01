/** `answersOf` leaves no answer out: a journey that says "nothing was told" is only as good as this. */
import { EventEmitter } from 'node:events';
import type { Page, Request } from '@playwright/test';
import { describe, expect, it } from 'vitest';
import { answersOf } from './answers';

type Body = string | Error | Promise<string>;

class Browser extends EventEmitter {
  left: string[] = [];
  goto = async (to: string) => void this.left.push(to);
  reload = async () => void this.left.push('again');

  /** The page asks; the answer comes when the test says so. */
  asks(url: string, { status = 200, type = 'application/json', failed = false } = {}) {
    let answer!: (body: Body | null) => void;
    const body = new Promise<Body | null>((done) => (answer = done));
    const request = {
      url: () => url,
      failure: () => (failed ? { errorText: 'net::ERR_ABORTED' } : null),
      response: async () => {
        // The head of an event stream is there at once.
        if (type !== 'text/event-stream' && (await body) === null) return null;
        const text = async () => {
          const given = await body;
          if (given instanceof Error) throw given;
          return given;
        };
        return { status: () => status, headers: () => ({ 'content-type': type }), text };
      },
    };
    this.emit('request', request as unknown as Request);
    return answer;
  }
}

const open = (withinMs?: number) => {
  const browser = new Browser();
  const page = browser as unknown as Page;
  return { browser, page, answers: answersOf(page, withinMs) };
};
const soon = () => new Promise((done) => setTimeout(done, 20));
const list = '/api/v1/artifacts?page=1';

describe('every answer the browser was given', () => {
  it('waits for one whose body is still being read', async () => {
    const { browser, answers } = open();
    const late: Promise<string> = new Promise((done) => setTimeout(() => done('late'), 30));
    browser.asks(list)(late);
    expect(await answers.all()).toEqual([{ url: list, body: 'late' }]);
  });

  it('waits for one that was asked for and has no answer yet, and for what is asked meanwhile', async () => {
    const { browser, answers } = open();
    const first = browser.asks('/api/one');
    const all = answers.all();
    await soon();
    const second = browser.asks('/api/two');
    first('1');
    await soon();
    second('2');
    expect((await all).map((a) => a.body)).toEqual(['1', '2']);
  });

  it('reads a page’s answers before the page is left', async () => {
    const { browser, page, answers } = open();
    const answer = browser.asks(list);
    const leaves = page.goto('/next');
    await soon();
    expect(browser.left).toEqual([]);
    answer('read');
    await leaves;
    expect(browser.left).toEqual(['/next']);
    await page.reload();
    expect(browser.left).toEqual(['/next', 'again']);
    expect((await answers.all())[0]!.body).toBe('read');
  });

  it('says which one could not be read, and which never came', async () => {
    const lost = open();
    lost.browser.asks(list)(new Error('No data found for resource'));
    await expect(lost.answers.all()).rejects.toThrow(/could not be read: \/api\/v1\/artifacts\?page=1.*No data found/);
    const never = open(40);
    never.browser.asks(list);
    await expect(never.answers.all()).rejects.toThrow(/no whole answer from \/api\/v1\/artifacts\?page=1/);
  });

  it('passes over what the page never had: a request it broke off, and a redirect', async () => {
    const { browser, answers } = open();
    browser.asks('/api/broken-off')(null);
    browser.asks('/api/half', { failed: true })(new Error('aborted'));
    browser.asks('/api/moved', { status: 302 })(new Error('no body'));
    browser.asks('/static/logo.svg');
    browser.asks(list)('whole');
    expect((await answers.all()).map((a) => a.url)).toEqual([list]);
  });

  it('does not wait for the stream of a chat, and has it once it has ended', async () => {
    const { browser, answers } = open();
    const end = browser.asks('/api/stream', { type: 'text/event-stream' });
    browser.asks(list)('whole');
    expect((await answers.all()).map((a) => a.url)).toEqual([list]);
    end('event: done');
    await soon();
    expect((await answers.all()).map((a) => a.body)).toEqual(['whole', 'event: done']);
  });
});
