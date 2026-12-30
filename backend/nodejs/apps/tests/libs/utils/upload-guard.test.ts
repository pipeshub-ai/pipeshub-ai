/**
 * F11: an upload that stops arriving is cut after the idle timeout instead of holding its body until the request
 * timeout, and uploads buffered in memory share one budget, past which a new upload is refused with a time to retry.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express, { type Request, type Response } from 'express';
import { EventEmitter } from 'node:events';
import http from 'node:http';
import { AddressInfo } from 'node:net';
import multer from 'multer';
import sinon from 'sinon';

import {
  captureLogRecords,
  newRequestId,
  recordsOf,
  type LogRecord,
} from '../../helpers/log-capture';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { requestContextMiddleware } from '../../../src/libs/middlewares/request.context';
import {
  createMulter,
  meterRequestBytes,
  requestDiskStorage,
} from '../../../src/libs/utils/multer.utils';
import {
  DEFAULT_UPLOAD_IDLE_TIMEOUT_SECONDS,
  DEFAULT_UPLOAD_MEMORY_BUDGET_MB,
  UploadGuard,
  uploadGuardFromEnv,
  UploadMemoryBudget,
} from '../../../src/libs/utils/upload-budget';

const BOUNDARY = 'guard';
const head = `--${BOUNDARY}\r\nContent-Disposition: form-data; name="files"; filename="a.txt"\r\nContent-Type: text/plain\r\n\r\n`;
const tail = `\r\n--${BOUNDARY}--\r\n`;
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Whether `ready()` came to hold within `withinMs`, checked every few milliseconds. An ordering barrier waits on the
 * state itself (a share taken, a share given back), so a slow machine only makes it wait longer, never pass early.
 */
const until = async (ready: () => boolean, withinMs = 5000): Promise<boolean> => {
  const deadline = Date.now() + withinMs;
  while (!ready()) {
    if (Date.now() > deadline) return false;
    await sleep(5);
  }
  return true;
};

const limits = { fileSize: 10 * 1024 * 1024, files: 4 };

const listen = async (app: express.Express) => {
  const server = http.createServer((req, res) => {
    app(req, res);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  return {
    port: (server.address() as AddressInfo).port,
    close: () =>
      new Promise<void>((resolve) => {
        server.closeAllConnections();
        server.close(() => resolve());
      }),
  };
};

/**
 * An app sharing `guard` across: an in-memory upload route (`/mem`, answering after `handlerDelayMs`), a disk one
 * (`/disk`), one with a 2000-byte cap (`/capped`), one whose files may hold 100 bytes (`/one`), and one whose handler
 * fails (`/throws`).
 */
const serve = async (guard: UploadGuard, handlerDelayMs = 0) => {
  const app = express();
  app.use(requestContextMiddleware);
  app.post(
    '/mem',
    createMulter({ storage: multer.memoryStorage(), limits, guard }).array(
      'files',
      4,
    ),
    async (req, res) => {
      await sleep(handlerDelayMs);
      res.json({
        files: ((req.files ?? []) as Express.Multer.File[]).map((f) =>
          f.buffer.toString(),
        ),
      });
    },
  );
  app.post(
    '/disk',
    createMulter({ storage: requestDiskStorage(), limits, guard }).array(
      'files',
      4,
    ),
    (req, res) => {
      res.json({ files: ((req.files ?? []) as Express.Multer.File[]).length });
    },
  );
  app.post(
    '/capped',
    createMulter({
      storage: multer.memoryStorage(),
      maxRequestBytes: 2000,
      guard,
    }).array('files', 4),
    (_req, res) => {
      res.json({});
    },
  );
  app.post(
    '/one',
    createMulter({
      storage: multer.memoryStorage(),
      limits: { fileSize: 100, files: 1 },
      guard,
    }).array('files', 1),
    (_req, res) => {
      res.json({});
    },
  );
  app.post(
    '/throws',
    createMulter({ storage: multer.memoryStorage(), limits, guard }).array(
      'files',
      4,
    ),
    (_req, _res, next) => {
      next(new Error('the handler failed'));
    },
  );
  app.use(ErrorMiddleware.handleError());
  return listen(app);
};

interface Answer {
  status: number;
  body: string;
  retryAfter?: string;
  ms: number;
}

/**
 * Starts an upload to `path`. The body is `head + content + tail`; with `declare` its length is sent up front,
 * otherwise it goes chunked. Only `head` is written at once: the caller sends the rest with `send` and `finish`, or
 * never, as a dropped connection does. `answer` settles with the response, or with status 0 when the socket closed
 * without one.
 */
const startUpload = (
  port: number,
  path: string,
  content: string,
  declare: boolean,
  requestId?: string,
) => {
  const t0 = Date.now();
  const total = Buffer.byteLength(head + content + tail);
  const req = http.request({
    hostname: '127.0.0.1',
    port,
    path,
    method: 'POST',
    headers: {
      'content-type': `multipart/form-data; boundary=${BOUNDARY}`,
      ...(requestId !== undefined && { 'x-request-id': requestId }),
      ...(declare
        ? { 'content-length': String(total) }
        : { 'transfer-encoding': 'chunked' }),
    },
  });
  const answer = new Promise<Answer>((resolve) => {
    req.on('response', (res) => {
      let body = '';
      res.on('data', (d: Buffer) => (body += d.toString()));
      res.on('end', () =>
        resolve({
          status: res.statusCode ?? 0,
          body,
          retryAfter: res.headers['retry-after'] as string | undefined,
          ms: Date.now() - t0,
        }),
      );
      res.on('error', () =>
        resolve({ status: res.statusCode ?? 0, body, ms: Date.now() - t0 }),
      );
    });
    req.on('error', () =>
      resolve({ status: 0, body: '', ms: Date.now() - t0 }),
    );
  });
  req.flushHeaders();
  req.write(head);
  return {
    answer,
    send: (text: string) => req.write(text),
    finish: (text = content) => req.end(text + tail),
    /** The client leaves: its socket is destroyed mid-body. */
    abort: () => req.destroy(),
  };
};

const guardOf = (idleTimeoutMs: number, budgetBytes: number): UploadGuard => ({
  idleTimeoutMs,
  budget: new UploadMemoryBudget(budgetBytes),
});

describe('F11: an upload that stops arriving is cut', () => {
  it('a stalled upload gets a 408 after the idle timeout, and its share of the budget is given back', async () => {
    const guard = guardOf(300, 1024 * 1024);
    const s = await serve(guard);
    try {
      const up = startUpload(s.port, '/mem', 'x'.repeat(1000), true);
      up.send('partial');
      const got = await up.answer;
      expect(got.status).to.equal(408);
      expect(got.body).to.include('nothing arrived for');
      expect(await until(() => guard.budget.holderCount === 0)).to.equal(true);
      expect(guard.budget.bytesInUse).to.equal(0);
    } finally {
      await s.close();
    }
  });

  it('a slow upload that keeps sending is never cut, however long it takes in all', async () => {
    // Sends every 100 ms against a 1 s cutoff: only an event-loop stall of most of a second could cut it.
    const s = await serve(guardOf(1000, 1024 * 1024));
    try {
      const up = startUpload(s.port, '/mem', '', false);
      for (let i = 0; i < 12; i += 1) {
        up.send('ab');
        await sleep(100);
      }
      up.finish('');
      const got = await up.answer;
      expect(got.status).to.equal(200);
      expect(got.ms).to.be.greaterThan(1000);
      expect(JSON.parse(got.body).files).to.deep.equal(['ab'.repeat(12)]);
    } finally {
      await s.close();
    }
  });

  it('the cutoff covers only the body: a handler slower than the timeout still answers', async () => {
    const s = await serve(guardOf(200, 1024 * 1024), 600);
    try {
      const up = startUpload(s.port, '/mem', 'hello', true);
      up.finish();
      const got = await up.answer;
      expect(got.status).to.equal(200);
      expect(JSON.parse(got.body).files).to.deep.equal(['hello']);
    } finally {
      await s.close();
    }
  });

  it('a stalled upload streaming to disk is cut too', async () => {
    const s = await serve(guardOf(300, 1024 * 1024));
    try {
      const up = startUpload(s.port, '/disk', 'x'.repeat(1000), true);
      up.send('partial');
      expect((await up.answer).status).to.equal(408);
    } finally {
      await s.close();
    }
  });

  it('a reader that resumes after pausing the request gives the client a full interval again', () => {
    const clock = sinon.useFakeTimers();
    try {
      let paused = true;
      const req = Object.assign(new EventEmitter(), {
        headers: {},
        isPaused: () => paused,
        pause: () => undefined,
        unpipe: () => undefined,
        destroy: () => undefined,
      });
      const res = Object.assign(new EventEmitter(), {
        destroyed: false,
        setHeader: () => undefined,
      });
      let refusal: { statusCode?: number } | undefined;
      void meterRequestBytes(
        () => undefined,
        Number.POSITIVE_INFINITY,
        undefined,
        { idleTimeoutMs: 1000 },
      )(req as unknown as Request, res as unknown as Response, (error) => {
        refusal = error as { statusCode?: number };
      });
      // Paused by the reader at the first tick, so the cutoff waits another interval.
      clock.tick(1999);
      paused = false;
      req.emit('resume');
      clock.tick(999);
      expect(refusal, 'cut before a full interval after resuming').to.equal(
        undefined,
      );
      clock.tick(1);
      expect(refusal?.statusCode).to.equal(408);
    } finally {
      clock.restore();
    }
  });
});

describe('F11: uploads held in memory share one budget', () => {
  const content = 'y'.repeat(4000);

  it('a second upload that does not fit beside the first is refused with 503 and Retry-After; once the first is done the next is admitted', async () => {
    const guard = guardOf(60_000, 6000);
    const s = await serve(guard);
    try {
      const first = startUpload(s.port, '/mem', content, true);
      expect(await until(() => guard.budget.holderCount === 1)).to.equal(true);
      const second = startUpload(s.port, '/mem', content, true);
      const refused = await second.answer;
      expect(refused.status).to.equal(503);
      expect(refused.retryAfter).to.equal('30');
      expect(refused.body).to.include('receiving other large uploads');
      // The refused upload took no share.
      expect(guard.budget.holderCount).to.equal(1);

      first.finish();
      expect((await first.answer).status).to.equal(200);
      expect(await until(() => guard.budget.holderCount === 0)).to.equal(true);
      expect(guard.budget.bytesInUse).to.equal(0);

      const third = startUpload(s.port, '/mem', content, true);
      third.finish();
      expect((await third.answer).status).to.equal(200);
    } finally {
      await s.close();
    }
  });

  it('an upload alone is admitted even when it is larger than the budget', async () => {
    const s = await serve(guardOf(60_000, 100));
    try {
      const up = startUpload(s.port, '/mem', content, true);
      up.finish();
      expect((await up.answer).status).to.equal(200);
    } finally {
      await s.close();
    }
  });

  it('an upload of undeclared length is refused once its bytes no longer fit beside another', async () => {
    const guard = guardOf(60_000, 6000);
    const s = await serve(guard);
    try {
      const first = startUpload(s.port, '/mem', content, true);
      expect(await until(() => guard.budget.holderCount === 1)).to.equal(true);
      const firstShare = guard.budget.bytesInUse;
      const chunked = startUpload(s.port, '/mem', '', false);
      chunked.send('z'.repeat(1000));
      expect(
        await until(() => guard.budget.bytesInUse > firstShare),
        'the undeclared upload grew its share',
      ).to.equal(true);
      chunked.send('z'.repeat(2000));
      const refused = await chunked.answer;
      expect(refused.status).to.equal(503);
      first.finish();
      expect((await first.answer).status).to.equal(200);
      expect(await until(() => guard.budget.holderCount === 0)).to.equal(true);
      expect(guard.budget.bytesInUse).to.equal(0);
    } finally {
      await s.close();
    }
  });

  it('an upload streaming to disk takes no share: it is admitted while the budget is full', async () => {
    const guard = guardOf(60_000, 6000);
    const s = await serve(guard);
    try {
      const first = startUpload(s.port, '/mem', content, true);
      expect(await until(() => guard.budget.holderCount === 1)).to.equal(true);
      const disk = startUpload(s.port, '/disk', content, true);
      disk.finish();
      expect((await disk.answer).status).to.equal(200);
      first.finish();
      expect((await first.answer).status).to.equal(200);
    } finally {
      await s.close();
    }
  });
});

describe('F11: a share of the budget is given back on every way an upload ends', () => {
  const content = 'y'.repeat(4000);

  it('a client that left while an earlier step ran (auth, a limit lookup) takes no share, and so leaves none behind', async () => {
    const guard = guardOf(60_000, 6000);
    let entered!: () => void;
    const reachedGate = new Promise<void>((resolve) => (entered = resolve));
    let metered!: () => void;
    const meterRan = new Promise<void>((resolve) => (metered = resolve));
    const app = express();
    app.post(
      '/gated',
      async (_req, res, next) => {
        const closed = new Promise((resolve) => res.once('close', resolve));
        entered();
        // As an awaited store read would be: the client leaves before it returns.
        await closed;
        next();
        metered();
      },
      createMulter({ storage: multer.memoryStorage(), limits, guard }).array(
        'files',
        4,
      ),
      (_req, res) => {
        res.json({});
      },
    );
    app.use(ErrorMiddleware.handleError());
    const s = await listen(app);
    try {
      const up = startUpload(s.port, '/gated', content, true);
      up.send('partial');
      await reachedGate;
      up.abort();
      await meterRan;
      expect(guard.budget.holderCount).to.equal(0);
      expect(guard.budget.bytesInUse).to.equal(0);
      // A held share would refuse this one for good; none is held, so it is admitted.
      const next = guard.budget.tryReserve(guard.budget.limitBytes + 1);
      expect(next).to.not.equal(null);
      next?.release();
    } finally {
      await s.close();
    }
  });

  it('a response already destroyed when the reader starts takes no share and starts no timer', () => {
    const guard = guardOf(60_000, 6000);
    const req = Object.assign(new EventEmitter(), {
      headers: { 'content-length': '4000' },
      destroyed: true,
    });
    const res = Object.assign(new EventEmitter(), {
      destroyed: true,
      setHeader: () => undefined,
    });
    let uploadRan = false;
    let nextCalls = 0;
    void meterRequestBytes(
      () => {
        uploadRan = true;
      },
      Number.POSITIVE_INFINITY,
      undefined,
      guard,
    )(req as unknown as Request, res as unknown as Response, () => {
      nextCalls += 1;
    });
    expect([uploadRan, nextCalls]).to.deep.equal([false, 0]);
    expect(guard.budget.holderCount).to.equal(0);
  });

  it('a body that is not multipart takes no share: multer passes over it, so it is answered while the budget is full', async () => {
    const guard = guardOf(60_000, 6000);
    const held = guard.budget.tryReserve(6000);
    const app = express();
    app.use(express.json());
    app.post(
      '/json',
      createMulter({ storage: multer.memoryStorage(), limits, guard }).single(
        'file',
      ),
      (_req, res) => {
        res.json({ handled: true });
      },
    );
    app.use(ErrorMiddleware.handleError());
    const s = await listen(app);
    try {
      const answer = await fetch(`http://127.0.0.1:${String(s.port)}/json`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ name: 'x' }),
        signal: AbortSignal.timeout(3000),
      }).then((r) => r.status);
      expect(answer).to.equal(200);
      expect(guard.budget.holderCount).to.equal(1);
    } finally {
      held?.release();
      await s.close();
    }
  });

  for (const [name, options] of [
    [
      'an explicit memory storage beside `dest`',
      { storage: multer.memoryStorage(), dest: 'uploads' },
    ],
    ['an empty `dest`, which multer keeps in memory', { dest: '' }],
  ] as const) {
    it(`${name} takes a share, as multer holds the files in memory`, () => {
      const guard = guardOf(60_000, 6000);
      const held = guard.budget.tryReserve(6000);
      const req = Object.assign(new EventEmitter(), {
        headers: {
          'content-type': `multipart/form-data; boundary=${BOUNDARY}`,
          'content-length': '4000',
        },
      });
      const res = Object.assign(new EventEmitter(), {
        destroyed: false,
        setHeader: () => undefined,
      });
      let refusal: { statusCode?: number } | undefined;
      void createMulter({ ...options, limits, guard }).single('file')(
        req as unknown as Request,
        res as unknown as Response,
        (error?: unknown) => {
          refusal = error as { statusCode?: number };
        },
      );
      expect(refusal?.statusCode).to.equal(503);
      held?.release();
    });
  }

  it('a body a parser already read still gets its answer: the request is destroyed but the client is waiting', async () => {
    const guard = guardOf(60_000, 6000);
    const app = express();
    app.use(express.json());
    app.post(
      '/json',
      async (req, _res, next) => {
        // As an awaited sign-in check would: by the time it returns, Node has destroyed the fully read request.
        await until(() => req.destroyed);
        next();
      },
      createMulter({ storage: multer.memoryStorage(), limits, guard }).single(
        'file',
      ),
      (req, res) => {
        res.json({ handled: true, file: req.file !== undefined });
      },
    );
    app.use(ErrorMiddleware.handleError());
    const s = await listen(app);
    try {
      const answer = await fetch(`http://127.0.0.1:${String(s.port)}/json`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ name: 'x' }),
        signal: AbortSignal.timeout(3000),
      }).then(
        async (r) => ({ status: r.status, body: await r.text() }),
        () => ({ status: 0, body: 'no answer within 3 s' }),
      );
      expect(answer).to.deep.equal({
        status: 200,
        body: JSON.stringify({ handled: true, file: false }),
      });
      expect(await until(() => guard.budget.holderCount === 0)).to.equal(true);
    } finally {
      await s.close();
    }
  });

  it('a client that leaves mid-body gives its share back', async () => {
    const guard = guardOf(60_000, 1024 * 1024);
    const s = await serve(guard);
    try {
      const up = startUpload(s.port, '/mem', content, true);
      up.send('partial');
      expect(await until(() => guard.budget.holderCount === 1)).to.equal(true);
      up.abort();
      expect(await until(() => guard.budget.holderCount === 0)).to.equal(true);
      expect(guard.budget.bytesInUse).to.equal(0);
    } finally {
      await s.close();
    }
  });

  const refusals = [
    {
      name: 'past the byte cap (413, metered as it arrives)',
      path: '/capped',
      body: 'x'.repeat(3000),
      declare: false,
      status: 413,
    },
    {
      name: "past multer's file-size limit (413)",
      path: '/one',
      body: content,
      declare: true,
      status: 413,
    },
    {
      name: 'answered by the error middleware after the handler failed (500)',
      path: '/throws',
      body: content,
      declare: true,
      status: 500,
    },
    {
      name: 'answered by the handler (200)',
      path: '/mem',
      body: content,
      declare: true,
      status: 200,
    },
  ];
  for (const r of refusals) {
    it(`an upload ${r.name} gives its share back`, async () => {
      const guard = guardOf(60_000, 1024 * 1024);
      const s = await serve(guard);
      try {
        const up = startUpload(s.port, r.path, r.body, r.declare);
        up.finish();
        expect((await up.answer).status).to.equal(r.status);
        expect(await until(() => guard.budget.holderCount === 0)).to.equal(
          true,
        );
        expect(guard.budget.bytesInUse).to.equal(0);
      } finally {
        await s.close();
      }
    });
  }
});

describe('F11: each refusal is logged once, by the error middleware', () => {
  beforeEach(() => {
    records = captureLogRecords();
  });
  afterEach(() => {
    sinon.restore();
  });
  let records: LogRecord[] = [];
  /** The request's one failure line: the error middleware's, carrying the refusal's sizes on the error. */
  const failureLine = (requestId: string): LogRecord => {
    const lines = recordsOf(records, requestId);
    expect(lines.map((l) => l.message)).to.deep.equal(['http.request.error']);
    return lines[0] as LogRecord;
  };
  const refusalOf = (line: LogRecord): Record<string, unknown> =>
    ((line.error ?? line.metadata?.error) as { metadata: Record<string, unknown> }).metadata;

  it('a 503 for a full budget and a 408 for a stalled upload each write one line, with the route and sizes', async () => {
    // The cutoff is long enough that the 503 always comes first, even on a slow machine.
    const guard = guardOf(2000, 6000);
    const s = await serve(guard);
    try {
      const firstId = newRequestId('upload-stalls');
      const secondId = newRequestId('upload-busy');
      const first = startUpload(s.port, '/mem', 'y'.repeat(4000), true, firstId);
      expect(await until(() => guard.budget.holderCount === 1)).to.equal(true);
      const second = startUpload(s.port, '/mem', 'y'.repeat(4000), true, secondId);
      expect((await second.answer).status).to.equal(503);
      expect((await first.answer).status).to.equal(408);

      const busy = failureLine(secondId);
      expect([busy.method, busy.route, busy.status]).to.deep.equal(['POST', '/mem', 503]);
      expect(refusalOf(busy)).to.include({ reason: 'upload_busy', budget_holders: 1, budget_limit_bytes: 6000 });
      expect(refusalOf(busy).declared_bytes).to.be.a('number');

      const idle = failureLine(firstId);
      expect([idle.method, idle.route, idle.status]).to.deep.equal(['POST', '/mem', 408]);
      expect(refusalOf(idle)).to.include({ reason: 'upload_idle', idle_timeout_ms: 2000 });
    } finally {
      await s.close();
    }
  });
});

describe('UploadMemoryBudget', () => {
  it('admits the only upload past the limit, then refuses one that does not fit beside it', () => {
    const budget = new UploadMemoryBudget(100);
    const big = budget.tryReserve(500);
    expect(big).to.not.equal(null);
    expect(budget.tryReserve(1)).to.equal(null);
    big?.release();
    expect(budget.bytesInUse).to.equal(0);
  });

  it('admits uploads while they fit, and a release makes room again', () => {
    const budget = new UploadMemoryBudget(100);
    const a = budget.tryReserve(60);
    const b = budget.tryReserve(40);
    expect([a === null, b === null]).to.deep.equal([false, false]);
    expect(budget.tryReserve(1)).to.equal(null);
    a?.release();
    expect(budget.tryReserve(60)).to.not.equal(null);
  });

  it('a release counts once, however often it is called', () => {
    const budget = new UploadMemoryBudget(100);
    const a = budget.tryReserve(30);
    budget.tryReserve(20);
    a?.release();
    a?.release();
    expect(budget.bytesInUse).to.equal(20);
  });

  it('a reservation grows past the limit while alone, and not beside one holding over half the budget', () => {
    const budget = new UploadMemoryBudget(100);
    const a = budget.tryReserve(0);
    expect(a?.grow(150)).to.equal(true);
    a?.release();
    const b = budget.tryReserve(0);
    budget.tryReserve(60);
    expect(b?.grow(40)).to.equal(true);
    expect(b?.grow(20)).to.equal(false);
    expect(budget.bytesInUse).to.equal(100);
  });

  it('admits an upload past the limit beside small ones in flight, as the web app sends its batches', () => {
    const budget = new UploadMemoryBudget(512);
    const batches = [50, 50, 50, 50].map((n) => budget.tryReserve(n));
    expect(batches.every((b) => b !== null)).to.equal(true);
    const big = budget.tryReserve(600);
    expect(big).to.not.equal(null);
    // A second large upload beside it is still refused: two large bodies at once is what got Node killed.
    expect(budget.tryReserve(600)).to.equal(null);
    expect(budget.holderCount).to.equal(5);
  });

  it('an empty share (a request whose length is not yet known) never blocks a large upload', () => {
    const budget = new UploadMemoryBudget(100);
    expect(budget.tryReserve(0)).to.not.equal(null);
    expect(budget.tryReserve(500)).to.not.equal(null);
  });

  it('refuses an upload past the limit once the others hold more than half the budget', () => {
    const budget = new UploadMemoryBudget(100);
    budget.tryReserve(51);
    expect(budget.tryReserve(50)).to.equal(null);
    expect(budget.tryReserve(49)).to.not.equal(null);
  });
});

describe('uploadGuardFromEnv', () => {
  it('defaults to 60 s and 512 MiB', () => {
    const guard = uploadGuardFromEnv({});
    expect(DEFAULT_UPLOAD_IDLE_TIMEOUT_SECONDS).to.equal(60);
    expect(DEFAULT_UPLOAD_MEMORY_BUDGET_MB).to.equal(512);
    expect(guard.idleTimeoutMs).to.equal(60_000);
    expect(guard.budget.limitBytes).to.equal(512 * 1024 * 1024);
  });

  it('reads both settings, and keeps the default for a malformed one', () => {
    const guard = uploadGuardFromEnv({
      UPLOAD_IDLE_TIMEOUT_SECONDS: '90',
      UPLOAD_MEMORY_BUDGET_MB: '1e3',
    });
    expect(guard.idleTimeoutMs).to.equal(90_000);
    expect(guard.budget.limitBytes).to.equal(512 * 1024 * 1024);
  });

  it('takes a blank value, as compose passes an unset one, for the default', () => {
    const guard = uploadGuardFromEnv({
      UPLOAD_IDLE_TIMEOUT_SECONDS: '',
      UPLOAD_MEMORY_BUDGET_MB: ' ',
    });
    expect(guard.idleTimeoutMs).to.equal(60_000);
    expect(guard.budget.limitBytes).to.equal(512 * 1024 * 1024);
  });

  it("clamps an idle timeout past setTimeout's limit, which would otherwise fire at once and cut every upload", () => {
    const guard = uploadGuardFromEnv({
      UPLOAD_IDLE_TIMEOUT_SECONDS: '99999999',
    });
    expect(guard.idleTimeoutMs).to.equal(2 ** 31 - 1);
  });
});
