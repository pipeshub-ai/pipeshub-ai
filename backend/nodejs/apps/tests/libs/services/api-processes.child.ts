// One API process of api-processes.test.ts: the module's functions behind a small app that says what it does.
import { Mutex } from 'async-mutex';
import express from 'express';
import rateLimit from 'express-rate-limit';
import type { AddressInfo } from 'net';
import {
  aloneAmongProcesses,
  answerOtherProcesses,
  API_PROCESS_ENV,
  isFirstApiProcess,
  reloadInOtherProcesses,
} from '../../../src/libs/services/api-processes';

const me = process.env[API_PROCESS_ENV] ?? '';
const say = (line: string): void => {
  process.stdout.write(`${line} ${me}\n`);
};
const wait = (ms: number): Promise<void> =>
  new Promise((resolve) => setTimeout(resolve, ms));

const reloads: (string | undefined)[] = [];
const setting: string[] = [];
const held = new Map<string, Mutex>();
const app = express();
// As the real app does before anything that checks a token; the limit is far above what the test sends.
app.use(rateLimit({ windowMs: 60_000, limit: 10_000 }));
app.use(
  reloadInOtherProcesses((token) =>
    token === 'refused'
      ? Promise.reject(new Error('refused'))
      : Promise.resolve(),
  ),
);
app.get('/state', (_req, res) => {
  const first = isFirstApiProcess();
  res.json({ me, pid: process.pid, first, reloads, setting });
});
app.post('/api/v1/mail/updateSmtpConfig', (req, res) => {
  reloads.push(req.headers.authorization);
  res.status(process.env.TEST_FAIL_RELOAD === me ? 500 : 200).end();
});
app.post('/alone/:key', (req, res) => {
  const { key } = req.params;
  const mine = held.get(key) ?? new Mutex();
  held.set(key, mine);
  void mine
    .runExclusive(() =>
      aloneAmongProcesses(key, async () => {
        say(`enter ${key}`);
        if (req.query.die !== undefined) process.exit(3);
        await wait(200);
        say(`leave ${key}`);
      }),
    )
    .then(() => res.end());
});

/** The real service on a store that, as Redis and PostgreSQL do, runs a watch only in the process that wrote. */
const watchSetting = async (key: string): Promise<void> => {
  const { KeyValueStoreFactory } =
    await import('../../../src/libs/keyValueStore/keyValueStoreFactory');
  const { KeyValueStoreService } =
    await import('../../../src/libs/services/keyValueStore.service');
  const watches: ((value: string) => void)[] = [];
  KeyValueStoreFactory.createStore = () =>
    ({
      healthCheck: () => Promise.resolve(true),
      createKey: (_key: string, value: string) => {
        for (const watch of watches) {
          try {
            watch(value);
          } catch {
            // As those stores do: the other watches still run.
          }
        }
        return Promise.resolve();
      },
      watchKey: (_key: string, watch: (value: string) => void) => {
        watches.push(watch);
        return Promise.resolve();
      },
    }) as never;
  const kv = KeyValueStoreService.getInstance({ storeType: 'redis' } as never);
  await kv.watchKey(key, () => {
    throw new Error('a watch that fails');
  });
  await kv.watchKey<string>(key, (value) => {
    setting.push(value ?? '');
  });
  app.post('/setting/:value', (req, res) => {
    void kv.set(key, req.params.value).then(() => res.end());
  });
};

process.on('SIGTERM', () => {
  say('stopping');
  process.exit(0);
});

void (async () => {
  if (process.env.TEST_FAIL_AT_START) process.exit(4);
  const started = await answerOtherProcesses((req, res) => void app(req, res));
  say('starting');
  if (process.env.TEST_SETTING) await watchSetting(process.env.TEST_SETTING);
  if (!isFirstApiProcess()) await wait(Number(process.env.TEST_SLOW_START_MS));
  // Port 0 in a cluster: every process gets the same port, and keeps it while one of them listens.
  const server = app.listen(0, '127.0.0.1', () => {
    say(`port ${String((server.address() as AddressInfo).port)}`);
    started();
    say('serving');
  });
})();
