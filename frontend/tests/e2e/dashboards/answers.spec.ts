/**
 * The journeys of dashboards say that a word is in no answer the browser was given. In a real browser an answer has its head long
 * before its body, and loses its body when its page is left: both are looked at all the same.
 */
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { expect, test } from '@playwright/test';
import { answersOf } from '../harness/support/answers';

let server: Server;
let origin: string;
const SLOW_MS = 700;

test.beforeAll(async () => {
  server = createServer((request, response) => {
    if (!request.url!.startsWith('/api/')) {
      response.writeHead(200, { 'content-type': 'text/html' });
      const ask = request.url === '/second' ? '/api/second' : '/api/first';
      return void response.end(`<h1>here</h1><script>fetch('${ask}').then((r) => r.text())</script>`);
    }
    response.writeHead(200, { 'content-type': 'application/json' });
    response.flushHeaders();
    setTimeout(() => response.end(JSON.stringify({ told: `secret of ${request.url}` })), SLOW_MS);
  });
  await new Promise<void>((done) => server.listen(0, '127.0.0.1', done));
  origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});
test.afterAll(() => new Promise((done) => server.close(done)));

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
