import { expect } from 'chai';
import http from 'http';
import { AddressInfo } from 'net';
import { trackRequests } from '../../../src/libs/services/http-drain';

interface Answer {
  status: number;
  body: string;
}

/** A request whose answer the test releases, an event stream, and a request that is never answered. */
const serve = async () => {
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  const arrived = new Map<string, () => void>();
  // The answers' own event streams, which the test ends as a finished or stopped run would.
  const answers: http.ServerResponse[] = [];
  const seen = (path: string): Promise<void> =>
    new Promise((resolve) => {
      arrived.set(path, resolve);
    });
  const server = http.createServer((request, response) => {
    arrived.get(request.url ?? '')?.();
    if (request.url === '/held') {
      void held.then(() => response.end('answered'));
    } else if (request.url === '/stream') {
      response.writeHead(200, { 'content-type': 'text/event-stream' });
      response.write('data: 1\n\n');
    } else if (request.url === '/stream-with-stored-headers') {
      response.setHeader('Content-Type', 'text/event-stream; charset=utf-8');
      response.write('data: 1\n\n');
    } else if (request.url === '/answer') {
      response.writeHead(200, { 'content-type': 'text/event-stream' });
      response.write('data: 1\n\n');
      answers.push(response);
    } else if (request.url === '/becomes-a-stream') {
      void held.then(() => {
        response.writeHead(200, { 'content-type': 'text/event-stream' });
        response.write('data: 1\n\n');
      });
    }
  });
  const drain = trackRequests(server);
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as AddressInfo;
  const get = (path: string): Promise<Answer> =>
    new Promise((resolve, reject) => {
      http
        .get({ host: '127.0.0.1', port, path, agent: false }, (response) => {
          let body = '';
          response.on('data', (chunk: Buffer) => (body += chunk.toString()));
          response.on('end', () =>
            resolve({ status: response.statusCode ?? 0, body }),
          );
          response.on('error', reject);
        })
        .on('error', reject);
    });
  /** Ends every answer stream with its last frame, as `end()` in turn-stream.ts does. */
  const endAnswers = (frame: string): void => {
    for (const response of answers) response.end(frame);
  };
  return { server, drain, get, seen, release, endAnswers };
};

/** A promise the test settles: the answers' runs ending (or failing to). */
const runs = () => {
  let end: () => void = () => undefined;
  let fail: (error: Error) => void = () => undefined;
  const ended = new Promise<void>((resolve, reject) => {
    end = resolve;
    fail = reject;
  });
  return { ended, end, fail };
};

/** What a client saw of a stream the server ended: the data it got, or how the connection broke. */
const streamed = (
  port: (path: string) => Promise<Answer>,
  path: string,
): Promise<string> =>
  port(path).then(
    (answer) => answer.body,
    (error: NodeJS.ErrnoException) => error.code ?? error.message,
  );

// Far longer than any case takes: a drain that ends only at its deadline fails the test's own timeout.
const NEVER_MS = 600_000;

/** Lets the event loop go round, timers included: a drain that did not wait has cut its connections by then. */
const loopTurns = async (turns = 5): Promise<void> => {
  for (let turn = 0; turn < turns; turn += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
};

describe('http drain (OPS1-1-8)', function () {
  this.timeout(10_000);

  it('answers the request it accepted, then refuses new connections', async () => {
    const { drain, get, seen, release } = await serve();
    const arrived = seen('/held');
    const inFlight = get('/held');
    await arrived;
    const drained = drain.drain(NEVER_MS);
    await loopTurns();
    release();
    expect(await inFlight).to.deep.equal({ status: 200, body: 'answered' });
    await drained;
    expect(await streamed(get, '/held')).to.equal('ECONNREFUSED');
  });

  it('ends an open event stream once the requests are answered, and never waits for the stream', async () => {
    const { drain, get, seen, release } = await serve();
    const streaming = seen('/stream');
    const stream = streamed(get, '/stream');
    const arrived = seen('/held');
    const inFlight = get('/held');
    await Promise.all([streaming, arrived]);
    const drained = drain.drain(NEVER_MS);
    await loopTurns();
    release();
    expect((await inFlight).body).to.equal('answered');
    await drained;
    expect(await stream).to.be.oneOf(['data: 1\n\n', 'ECONNRESET', 'aborted']);
  });

  it('knows an event stream whichever way its headers were set', async () => {
    const { drain, get, seen } = await serve();
    const arrived = seen('/stream-with-stored-headers');
    const stream = streamed(get, '/stream-with-stored-headers');
    await arrived;
    await drain.drain(NEVER_MS);
    expect(await stream).to.be.oneOf(['data: 1\n\n', 'ECONNRESET', 'aborted']);
  });

  it('a request that turns into an event stream after the drain began stops holding it', async () => {
    const { drain, get, seen, release } = await serve();
    const arrived = seen('/becomes-a-stream');
    const stream = streamed(get, '/becomes-a-stream');
    await arrived;
    const drained = drain.drain(NEVER_MS);
    release();
    await drained;
    expect(await stream).to.be.oneOf(['data: 1\n\n', 'ECONNRESET', 'aborted']);
  });

  it('cuts a request that outlives the deadline', async () => {
    const { drain, get, seen } = await serve();
    const arrived = seen('/never');
    const stuck = streamed(get, '/never');
    await arrived;
    await drain.drain(20);
    expect(await stuck).to.be.oneOf(['ECONNRESET', 'socket hang up']);
  });

  describe('answers still streaming (j16: SIGTERM finishes or stops each run on its own stream)', () => {
    it('keeps an answer stream open until the runs end, so it gets its last frame', async () => {
      const { drain, get, seen, endAnswers } = await serve();
      const arrived = seen('/answer');
      const answer = streamed(get, '/answer');
      await arrived;
      const run = runs();
      const drained = drain.drain(NEVER_MS, run.ended);
      await loopTurns();
      // As app.ts: the run writes its last frame and ends its stream, then the runs count as ended.
      endAnswers('data: RUN_ERROR shutdown\n\n');
      run.end();
      await drained;
      expect(await answer).to.equal('data: 1\n\ndata: RUN_ERROR shutdown\n\n');
    });

    it('still waits for a request mid-answer after the runs ended', async () => {
      const { drain, get, seen, release } = await serve();
      const arrived = seen('/held');
      const inFlight = get('/held');
      await arrived;
      const run = runs();
      let done = false;
      const drained = drain.drain(NEVER_MS, run.ended).then(() => {
        done = true;
      });
      run.end();
      await loopTurns();
      expect(done, 'the drain waited for the answer it owes').to.equal(false);
      release();
      expect(await inFlight).to.deep.equal({ status: 200, body: 'answered' });
      await drained;
    });

    it('cuts any other event stream once the runs ended', async () => {
      const { drain, get, seen } = await serve();
      const arrived = seen('/stream');
      const stream = streamed(get, '/stream');
      await arrived;
      const run = runs();
      let done = false;
      const drained = drain.drain(NEVER_MS, run.ended).then(() => {
        done = true;
      });
      await loopTurns();
      expect(
        done,
        'streams are held while runs may still write to them',
      ).to.equal(false);
      run.end();
      await drained;
      expect(await stream).to.be.oneOf([
        'data: 1\n\n',
        'ECONNRESET',
        'aborted',
      ]);
    });

    it('runs that fail to end cleanly release the drain all the same', async () => {
      const { drain, get, seen } = await serve();
      const arrived = seen('/stream');
      const stream = streamed(get, '/stream');
      await arrived;
      const run = runs();
      const drained = drain.drain(NEVER_MS, run.ended);
      run.fail(new Error('a save failed'));
      await drained;
      expect(await stream).to.be.oneOf([
        'data: 1\n\n',
        'ECONNRESET',
        'aborted',
      ]);
    });

    it('a stream whose runs never end is still cut at the deadline, so a shutdown cannot hang', async () => {
      const { drain, get, seen } = await serve();
      const arrived = seen('/answer');
      const answer = streamed(get, '/answer');
      await arrived;
      await drain.drain(20, new Promise<void>(() => undefined));
      expect(await answer).to.be.oneOf([
        'data: 1\n\n',
        'ECONNRESET',
        'aborted',
      ]);
    });

    it('a client that leaves during the drain no longer holds it', async () => {
      const { drain, seen, server } = await serve();
      const arrived = seen('/answer');
      const { port } = server.address() as AddressInfo;
      const request = http.get(
        { host: '127.0.0.1', port, path: '/answer', agent: false },
        (response) => {
          response.resume();
        },
      );
      request.on('error', () => undefined);
      await arrived;
      const drained = drain.drain(NEVER_MS, new Promise<void>(() => undefined));
      await loopTurns();
      request.destroy();
      // Nothing is left to deliver: the drain ends without waiting for the runs or the deadline.
      await drained;
    });
  });

  it('a server that never listened drains at once', async () => {
    await trackRequests(http.createServer()).drain(NEVER_MS);
  });
});
