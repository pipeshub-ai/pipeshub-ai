/**
 * The journeys of dashboards say that a word is in no answer the browser was given. In a real browser an answer has its head long
 * before its body, loses its body when its page is left, comes from what the browser kept, or over a stream that never ends: all
 * are looked at the same.
 */
import { createHash } from 'node:crypto';
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import type { Duplex } from 'node:stream';
import { expect, test } from '@playwright/test';
import { answersOf } from '../harness/support/answers';

let server: Server;
let origin: string;
const SLOW_MS = 700;
/** What the server was asked with, address by address. */
const asked: { url: string; known: string | undefined }[] = [];

const PAGES: Record<string, string> = {
  '/first': `fetch('/api/first').then((r) => r.text())`,
  '/same-document': `fetch('/api/held').then((r) => r.text()).then((text) => document.body.append(text)); setTimeout(() => history.pushState({}, '', '/elsewhere'), 50)`,
  '/elsewhere-asked': `fetch('/store/kept.json').then((r) => r.json()).then((said) => document.body.append(said.told)); fetch('/_next/static/build.js')`,
  '/worker': `navigator.serviceWorker.register('/sw.js').then(() => navigator.serviceWorker.ready).then(() => document.body.append('there'))`,
  '/leaving': `addEventListener('beforeunload', () => void fetch('/api/never'))`,
  '/second': `fetch('/api/second').then((r) => r.text())`,
  '/kept': `fetch('/api/kept').then((r) => r.json()).then((said) => document.body.append(said.told))`,
  '/own-copy': `fetch('/api/kept', { cache: 'no-store', headers: { 'If-None-Match': '"1"' } }).then((r) => document.body.append('status ' + r.status))`,
  '/stream': `fetch('/api/stream').then(async (r) => {
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
    for (;;) { const { value, done } = await reader.read(); if (done) break; document.body.append(value); }
  })`,
  '/broken-off': `const stop = new AbortController(); fetch('/api/stream', { signal: stop.signal }).then(async (r) => {
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
    for (let all = ''; ;) { all += (await reader.read()).value; if (all.includes('relaunch')) { stop.abort(); document.body.append('stopped'); break; } }
  })`,
};

function serve(request: IncomingMessage, response: ServerResponse): void {
  const url = request.url!;
  if (url === '/store/kept.json') {
    response.writeHead(200, { 'content-type': 'application/json' });
    return void response.end('{"told":"Ren\\u00e9e \\/ Zo\\u00eb"}');
  }
  if (url.endsWith('.js')) {
    response.writeHead(200, { 'content-type': 'text/javascript' });
    return void response.end('// nothing');
  }
  if (!url.startsWith('/api/')) {
    response.writeHead(200, { 'content-type': 'text/html' });
    return void response.end(`<h1>here</h1><script>${PAGES[url] ?? ''}</script>`);
  }
  asked.push({ url, known: request.headers['if-none-match'] });
  if (url === '/api/never') return;
  if (url === '/api/held') {
    return void setTimeout(() => response.writeHead(200, { 'content-type': 'application/json' }).end('{"told":"secret that took its time"}'), SLOW_MS);
  }
  if (url === '/api/stream') {
    response.writeHead(200, { 'content-type': 'text/event-stream' });
    const pieces = ['event: answer\ndata: {"chunk":"Quasar "}\n\n', 'event: answer\ndata: {"chunk":"relaunch"}\n\n'];
    response.write(pieces[0]!);
    return void setTimeout(() => response.write(pieces[1]!), 100);
  }
  if (url === '/api/kept') {
    const same = request.headers['if-none-match'] === '"1"';
    response.writeHead(same ? 304 : 200, { etag: '"1"', 'content-type': 'application/json' });
    return void response.end(same ? undefined : JSON.stringify({ told: 'a secret that was kept' }));
  }
  response.writeHead(200, { 'content-type': 'application/json' });
  response.flushHeaders();
  setTimeout(() => response.end(JSON.stringify({ told: `secret of ${url}` })), SLOW_MS);
}

/** A socket that says these three and then nothing more: the least of a WebSocket server, each text a frame of its own. */
function push(request: IncomingMessage, socket: Duplex): void {
  const accept = createHash('sha1').update(`${request.headers['sec-websocket-key']}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`).digest('base64');
  socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`);
  for (const text of ['42["notification",{"title":"Kept for"}]', '42["notification",{"title":" one"}]', 'heard']) {
    socket.write(Buffer.concat([Buffer.from([0x81, text.length]), Buffer.from(text)]));
  }
  socket.on('error', () => undefined);
  sockets.push(socket);
}
const sockets: Duplex[] = [];

test.beforeAll(async () => {
  server = createServer(serve).on('upgrade', push);
  await new Promise<void>((done) => server.listen(0, '127.0.0.1', done));
  origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});
test.afterAll(async () => {
  for (const socket of sockets) socket.destroy();
  server.closeAllConnections();
  await new Promise((done) => server.close(done));
});

test('an answer that is still being read, and those of a page that was left, are looked at too', async ({ page }) => {
  const answers = answersOf(page);
  const headOfFirst = page.waitForResponse(`${origin}/api/first`);
  await page.goto(`${origin}/first`);
  await headOfFirst;
  await page.goto(`${origin}/second`);
  await expect(page.getByRole('heading', { name: 'here' })).toBeVisible();
  await expect.poll(async () => (await answers.all()).map((a) => JSON.parse(a.body))).toEqual([
    { told: 'secret of /api/first' },
    { told: 'secret of /api/second' },
  ]);
});

test('what a page asked for as it was left, and never had, is not waited for', async ({ page }) => {
  const answers = answersOf(page, 2_000);
  await page.goto(`${origin}/leaving`);
  asked.length = 0;
  await page.goto(`${origin}/second`);
  expect((await answers.all()).map((a) => JSON.parse(a.body))).toEqual([{ told: 'secret of /api/second' }]);
  expect(asked.map(({ url }) => url), 'it was asked for').toContain('/api/never');
});

test('one that has not begun is waited for when only the address of its page changes', async ({ page }) => {
  const answers = answersOf(page);
  await page.goto(`${origin}/same-document`);
  await page.waitForURL('**/elsewhere');
  expect((await answers.all()).map((a) => a.body)).toEqual(['{"told":"secret that took its time"}']);
});

test('an answer the browser had kept, and only asked whether it still holds, is looked at as it was shown', async ({ page }) => {
  await page.goto(`${origin}/kept`);
  await expect(page.getByText('a secret that was kept')).toBeVisible();
  const answers = answersOf(page);
  asked.length = 0;
  await page.goto(`${origin}/kept`);
  await expect(page.getByText('a secret that was kept')).toBeVisible();
  expect(asked, 'the server was asked by its mark, and sent nothing').toEqual([{ url: '/api/kept', known: '"1"' }]);
  expect((await answers.all()).map((a) => a.body)).toEqual(['{"told":"a secret that was kept"}']);
});

test('one the page kept by itself is named as not read', async ({ page }) => {
  const answers = answersOf(page);
  await page.goto(`${origin}/own-copy`);
  await expect(page.getByText('status 304')).toBeVisible();
  await expect(answers.all()).rejects.toThrow(`${origin}/api/kept: Error: the page was told to take what it has`);
});

test('a stream that is still open is looked at, a word in pieces too, and stays when its page is left', async ({ page }) => {
  const answers = answersOf(page);
  const said = async () => (await answers.all()).map((a) => a.text.includes('Quasar relaunch'));
  await page.goto(`${origin}/stream`);
  await expect(page.getByText('relaunch')).toBeVisible();
  expect(await said()).toEqual([true]);
  await page.goto(`${origin}/`);
  expect(await said()).toEqual([true]);
});

test('a stream the page broke off is looked at: it had what came before', async ({ page }) => {
  const answers = answersOf(page);
  await page.goto(`${origin}/broken-off`);
  await expect(page.getByText('stopped')).toBeVisible();
  expect((await answers.all()).map((a) => a.text.includes('Quasar relaunch'))).toEqual([true]);
});

test('what the page asked another address than the API is looked at, a word in signs for its letters too', async ({ page }) => {
  const answers = answersOf(page);
  await page.goto(`${origin}/elsewhere-asked`);
  await expect(page.getByText('Renée / Zoë')).toBeVisible();
  expect((await answers.all()).map((a) => [a.url, a.text.includes('Renée / Zoë')])).toEqual([[`${origin}/store/kept.json`, true]]);
});

test('a service worker, which could answer unseen, is named', async ({ page }) => {
  const answers = answersOf(page);
  await page.goto(`${origin}/worker`);
  await expect(page.getByText('there')).toBeVisible();
  await expect(answers.all()).rejects.toThrow(`${origin}/sw.js: a service worker`);
});

test('what the live-update socket was told is looked at', async ({ page }) => {
  const answers = answersOf(page);
  await page.goto(`${origin}/`);
  await page.evaluate((url) => new Promise<void>((done) => {
    const socket = new WebSocket(url);
    socket.onmessage = ({ data }) => { if (data === 'heard') done(); };
  }), `${origin.replace('http', 'ws')}/socket.io/?transport=websocket`);
  expect((await answers.all()).map((a) => a.text.includes('Kept for one'))).toEqual([true]);
});
