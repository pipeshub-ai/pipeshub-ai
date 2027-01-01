/** `answersOf` leaves no answer out: a journey that says "nothing was told" is only as good as this. */
import { EventEmitter } from 'node:events';
import type { Page, Request } from '@playwright/test';
import { describe, expect, it } from 'vitest';
import { answersOf } from './answers';

type Body = string | Error | Promise<string>;

/** The browser's own protocol: a stream, by its id. */
class Protocol extends EventEmitter {
  held = new Map<string, string | Error>();
  send = async (method: string, { requestId }: { requestId?: string } = {}) => {
    if (method.endsWith('.enable')) return {};
    const held = this.held.get(requestId!)!;
    if (method === 'Network.streamResourceContent') {
      if (held instanceof Error || held.endsWith('END')) throw new Error('already finished loading');
      return { bufferedData: Buffer.from(held).toString('base64') };
    }
    if (held instanceof Error) throw held;
    return { body: held, base64Encoded: false };
  };
}

class Browser extends EventEmitter {
  left: string[] = [];
  protocol = new Protocol();
  workers: { url: () => string }[] = [];
  around = new EventEmitter();
  context = () => Object.assign(this.around, { newCDPSession: async () => this.protocol as unknown, serviceWorkers: () => this.workers });
  goto = async (to: string) => void this.left.push(to);
  reload = async () => void this.left.push('again');

  /** The page asks; the answer comes when the test says so, or has `begun`: its head is there, its body is not. */
  asks(url: string, { status = 200, type = 'application/json', failed = false, begun = false, by = 'fetch' } = {}) {
    let answer!: (body: Body | null) => void;
    const body = new Promise<Body | null>((done) => (answer = done));
    const request = { url: () => url, isNavigationRequest: () => false, resourceType: () => by, failure: () => (failed ? { errorText: 'net::ERR_ABORTED' } : null), response: async () => ((await body) === null ? null : response) };
    const response = {
      url: () => url, status: () => status, request: () => request, headers: () => ({ 'content-type': type }),
      text: async () => {
        const given = await body;
        if (given instanceof Error) throw given;
        return given;
      },
    };
    this.emit('request', request as unknown as Request);
    if (begun) this.emit('response', response);
    else void body.then((given) => given !== null && this.emit('response', response));
    return answer;
  }

  /** Another document is there, in the page or in a frame of it. */
  shows(parentId?: string) {
    this.protocol.emit('Page.frameNavigated', { frame: { id: 'f', parentId } });
  }

  /** A stream is open, with `held` so far; what is returned says more over it. `followed`: the protocol tells of it. */
  streams(url: string, held: string | Error, { followed = true } = {}) {
    this.asks(url, { type: 'text/event-stream; charset=utf-8' })('');
    const requestId = `${url} ${this.protocol.held.size}`;
    this.protocol.held.set(requestId, held);
    if (followed) this.protocol.emit('Network.responseReceived', { requestId, response: { url, mimeType: 'text/event-stream' } });
    return (more: string) => void this.protocol.emit('Network.dataReceived', { requestId, data: Buffer.from(more).toString('base64') });
  }

  socket(url: string) {
    const socket = Object.assign(new EventEmitter(), { url: () => url });
    this.emit('websocket', socket);
    return (payload: string | Buffer) => void socket.emit('framereceived', { payload });
  }
}

const soon = () => new Promise((done) => setTimeout(done, 20));
const open = async (withinMs?: number) => {
  const browser = new Browser();
  const page = browser as unknown as Page;
  const answers = answersOf(page, withinMs);
  await soon();
  return { browser, page, answers };
};
const list = '/api/v1/artifacts?page=1';
const chat = '/api/v1/conversations/stream';
const wire = 'ws://127.0.0.1/socket.io/?transport=websocket';

describe('every answer the browser was given', () => {
  it('waits for one whose body is still being read', async () => {
    const { browser, answers } = await open();
    const late: Promise<string> = new Promise((done) => setTimeout(() => done('late'), 30));
    browser.asks(list)(late);
    expect(await answers.all()).toEqual([{ url: list, body: 'late', text: 'late' }]);
  });

  it('waits for one that was asked for and has no answer yet, and for what is asked meanwhile', async () => {
    const { browser, answers } = await open();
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
    const { browser, page, answers } = await open();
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
    const lost = await open();
    lost.browser.asks(list)(new Error('No data found for resource'));
    await expect(lost.answers.all()).rejects.toThrow(/could not be read: \/api\/v1\/artifacts\?page=1.*No data found/);
    const never = await open(40);
    never.browser.asks(list);
    await expect(never.answers.all()).rejects.toThrow(/no whole answer from \/api\/v1\/artifacts\?page=1/);
  });

  it.each(['goto', 'reload'] as const)('names one that was still open when its page was left by %s, also once it is broken off', async (how) => {
    const { browser, page, answers } = await open(40);
    const answer = browser.asks(list, { failed: true });
    await page[how]('/next' as never);
    answer(new Error('aborted'));
    await expect(answers.all()).rejects.toThrow('/api/v1/artifacts?page=1: still open when its page was left');
  });

  it('does not wait for what a page that is gone had no word of, and for everything else', async () => {
    const { browser, answers } = await open(40);
    browser.asks('/api/never');
    const all = answers.all();
    await soon();
    browser.shows();
    expect(await all).toEqual([]);
    browser.asks(list);
    browser.shows('the page');
    await expect(answers.all(), 'only a frame of the page is another').rejects.toThrow(`no whole answer from ${list}`);
    const other = await open(40);
    other.browser.asks(list, { begun: true });
    other.browser.shows();
    await expect(other.answers.all(), 'its answer had begun').rejects.toThrow(`no whole answer from ${list}`);
  });

  it('passes over what the page never had: a request it broke off, and a redirect', async () => {
    const { browser, answers } = await open();
    browser.asks('/api/broken-off')(null);
    browser.asks('/api/half', { failed: true })(new Error('aborted'));
    for (const status of [301, 302, 303, 307, 308]) browser.asks('/api/moved', { status })(new Error('no body'));
    browser.asks('/static/logo.svg', { by: 'image' });
    browser.asks('/_next/static/chunks/page.js');
    browser.asks('/chat/index.txt?_rsc=1x2y3');
    browser.asks(list)('whole');
    expect((await answers.all()).map((a) => a.url)).toEqual([list]);
  });

  it.each([304, 300])('does not pass over a %i, which stands for something the page has', async (status) => {
    const { browser, answers } = await open();
    browser.asks(list, { status })(new Error('no body'));
    await expect(answers.all()).rejects.toThrow(/could not be read: \/api\/v1\/artifacts\?page=1/);
  });
});

describe('a word, however it was written', () => {
  it.each([
    ['as a sign for its letter', '{"told":"Ren\\u00e9e \\/ Zo\\u00eb"}', 'Renée / Zoë'],
    ['between quote marks', '[{"a":["the \\"Quasar\\" plan"]}]', 'the "Quasar" plan'],
    ['as the name of a field', '{"Ren\\u00e9e":1}', 'Renée'],
    ['as the whole answer', '"Ren\\u00e9e"', 'Renée'],
  ])('is found %s', async (_how, body, word) => {
    const { browser, answers } = await open();
    browser.asks(list)(body);
    expect((await answers.all())[0]!.text).toContain(word);
    expect((await answers.all())[0]!.body, 'and the answer is there as it came').toBe(body);
  });

  it('is not made of two that stand in different places of one answer', async () => {
    const { browser, answers } = await open();
    browser.asks(list)('{"items":["Qua","sar"]}');
    expect((await answers.all())[0]!.text).not.toContain('Quasar');
  });

  it.each([
    ['plain', 'data: Qua\n\ndata: sar\n\n'],
    ['texts in quote marks', 'data: "Qua"\n\ndata: "sar"\n\n'],
    ['beside other events', 'event: answer\ndata: Qua\n\nevent: status\ndata: busy\n\nevent: answer\ndata: sar\n\n'],
  ])('is found in pieces of a stream that are %s', async (_how, held) => {
    const { browser, answers } = await open();
    browser.streams(chat, held);
    await soon();
    expect((await answers.all())[0]!.text).toContain('Quasar');
  });
});

describe('an address that is not the API’s', () => {
  const store = 'https://files.example/report.json';
  it.each(['fetch', 'xhr'])('is looked at when the page’s code asked for it (%s)', async (by) => {
    const { browser, answers } = await open();
    browser.asks(store, { by })('kept');
    browser.asks('/api/v1/thumbnail', { by: 'image' })('of the API, whoever asked');
    expect((await answers.all()).map((a) => a.url)).toEqual([store, '/api/v1/thumbnail']);
  });

  it('is named when a service worker could have answered', async () => {
    const before = new Browser();
    before.workers = [{ url: () => '/early.js' }];
    await expect(answersOf(before as unknown as Page).all()).rejects.toThrow('/early.js: a service worker');
    const { browser, answers } = await open();
    expect(await answers.all()).toEqual([]);
    browser.around.emit('serviceworker', { url: () => '/sw.js' });
    await expect(answers.all()).rejects.toThrow('/sw.js: a service worker');
  });
});

describe('what is pushed to the page', () => {
  it('has what came over a stream that is still open, and a word that came in pieces', async () => {
    const { browser, page, answers } = await open();
    const more = browser.streams(chat, 'event: answer\ndata: {"chunk":"Quas"}\n\n');
    await soon();
    more('event: status\ndata: {"chunk":"working"}\n\nevent: answer\nda');
    more('ta: {"chunk":"ar relaunch"}\n\n');
    const [now] = await answers.all();
    expect(now!.url).toBe(chat);
    expect(now!.text).toContain('Quasar relaunch');
    await page.goto('/next');
    expect((await answers.all())[0]!.text, 'also once its page was left').toContain('Quasar relaunch');
  });

  it('has one that was over at once, and every one of the same address', async () => {
    const { browser, answers } = await open();
    browser.streams(chat, 'data: {"text":"first"}\n\nEND');
    browser.streams(chat, 'data: {"text":"second"}\n\n');
    await soon();
    const bodies = (await answers.all()).map((a) => a.body);
    expect([bodies.length, bodies[0]!.includes('first'), bodies[1]!.includes('second')]).toEqual([2, true, true]);
  });

  it('names a stream it could not read, and one the browser’s protocol did not tell of', async () => {
    const lost = await open();
    lost.browser.streams(chat, new Error('No data found'));
    await expect(lost.answers.all()).rejects.toThrow(/could not be read: \/api\/v1\/conversations\/stream.*No data found/);
    const alone = await open();
    alone.browser.streams(chat, 'data: {}\n\n', { followed: false });
    await expect(alone.answers.all()).rejects.toThrow(/conversations\/stream.*not followed/);
  });

  it('has the frames of the live-update socket, and a word in pieces of them', async () => {
    const { browser, answers } = await open();
    const says = browser.socket(wire);
    says('0{"sid":"a"}');
    says('42["notification",{"title":"Kept for","n":1}]');
    says('42["other",{"title":"!"}]');
    says(Buffer.from('42["notification",{"title":" one"}]'));
    const [now] = await answers.all();
    expect([now!.url, now!.text.includes('Kept for one')]).toEqual([wire, true]);
  });

  it('has what the socket is told where it has to ask again and again, and does not wait for the one that is held', async () => {
    const { browser, answers } = await open(40);
    const poll = 'http://127.0.0.1/socket.io/?transport=polling';
    browser.asks(poll)('42["notification",{"title":"Kept"}]');
    browser.asks(poll);
    await soon();
    expect((await answers.all()).map((a) => a.url)).toEqual([poll]);
  });

  it('is no answer at all where streams cannot be followed', async () => {
    const browser = new Browser();
    const { context } = browser;
    browser.context = () => Object.assign(context(), { newCDPSession: async () => Promise.reject(new Error('CDP session is only available in Chromium')) });
    const answers = answersOf(browser as unknown as Page);
    await expect(answers.all()).rejects.toThrow(/only available in Chromium/);
    await expect((browser as unknown as Page).goto('/next')).rejects.toThrow(/only available in Chromium/);
  });
});
