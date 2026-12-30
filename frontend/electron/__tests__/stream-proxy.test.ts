import test from 'node:test';
import * as assert from 'node:assert/strict';
import { proxyStream } from '../stream-proxy';

async function run(url: string) {
  const sent: Array<[string, any]> = [];
  const asked: string[] = [];
  const streams = new Map<string, AbortController>();
  await proxyStream({ streamId: 's1', url }, streams, (channel, data) => sent.push([channel, data]), async (target) => {
    asked.push(target);
    return new Response('hello', { status: 200 });
  });
  return { sent, asked, left: streams.size };
}

test('only web addresses are fetched for the page', async () => {
  for (const url of ['file:///etc/passwd', 'FILE:///etc/passwd', 'app://./index.html', 'data:text/plain,x', 'blob:app://./1', 'nonsense']) {
    const { sent, asked, left } = await run(url);
    assert.deepEqual([asked, sent.map(([channel]) => channel), left], [[], ['stream/error'], 0], url);
  }
});

test('an answer of the server is streamed back whole', async () => {
  const { sent, asked, left } = await run('http://192.168.1.4:3000/api/v1/chat/stream');
  assert.equal(asked.length, 1);
  assert.deepEqual(sent.map(([channel]) => channel), ['stream/headers', 'stream/chunk', 'stream/end']);
  assert.equal(Buffer.from(sent[1][1].chunk).toString(), 'hello');
  assert.equal(left, 0);
});
