import test from 'node:test';
import * as assert from 'node:assert/strict';
import { quitAfter } from '../quit';

test('every quit is held back until the cleanup is done, also a second one while it runs', async () => {
  let done: () => void = () => {};
  let cleanups = 0;
  let exits = 0;
  const onQuit = quitAfter(() => {
    cleanups += 1;
    return new Promise<void>((resolve) => { done = resolve; });
  }, () => { exits += 1; });
  let held = 0;
  const event = { preventDefault: () => { held += 1; } };
  onQuit(event);
  onQuit(event);
  assert.deepEqual([held, cleanups, exits], [2, 1, 0]);
  done();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(exits, 1);
});
