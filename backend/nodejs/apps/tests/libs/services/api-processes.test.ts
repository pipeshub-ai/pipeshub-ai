import { expect } from 'chai';
import { spawn, type ChildProcess } from 'child_process';
import http from 'http';
import type { AddressInfo } from 'net';
import path from 'path';
import {
  aloneAmongProcesses,
  answerOtherProcesses,
  isFirstApiProcess,
} from '../../../src/libs/services/api-processes';

interface State {
  me: string;
  pid: number;
  first: boolean;
  reloads: string[];
  setting: string[];
}

const RELOAD = '/api/v1/mail/updateSmtpConfig';

const freePort = async (): Promise<number> => {
  const server = http.createServer().listen(0, '127.0.0.1');
  await new Promise((resolve) => server.once('listening', resolve));
  const { port } = server.address() as AddressInfo;
  await new Promise((resolve) => server.close(resolve));
  return port;
};

// Real processes: the parent, and the two it starts (api-processes.child.ts), behind one port.
describe('several API processes behind one port', function () {
  this.timeout(90_000);

  let parent: ChildProcess;
  let port = 0;
  let output = '';
  let exitCode: Promise<number | null>;

  const run = async (env: NodeJS.ProcessEnv = {}): Promise<void> => {
    port = await freePort();
    output = '';
    parent = spawn(
      process.execPath,
      [
        '-r',
        'ts-node/register',
        path.join(__dirname, 'api-processes.parent.ts'),
      ],
      {
        env: {
          ...process.env,
          TS_NODE_TRANSPILE_ONLY: 'true',
          TEST_PORT: String(port),
          TEST_SLOW_START_MS: '0',
          ...env,
        },
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    );
    for (const stream of [parent.stdout, parent.stderr])
      stream?.on('data', (data: Buffer) => {
        output += data.toString();
      });
    exitCode = new Promise((resolve) => parent.once('exit', resolve));
  };

  const said = (line: string): number =>
    output.split('\n').filter((l) => l === line).length;

  const until = async (
    done: () => boolean | Promise<boolean>,
  ): Promise<void> => {
    const deadline = Date.now() + 60_000;
    while (!(await done())) {
      if (Date.now() > deadline || parent.exitCode !== null)
        throw new Error(`it did not happen:\n${output}`);
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
  };

  // A connection of its own per call: which process answers is decided when a connection opens.
  const call = (
    method: string,
    url: string,
    headers: http.OutgoingHttpHeaders = {},
  ): Promise<string> =>
    new Promise((resolve, reject) => {
      http
        .request(
          { host: '127.0.0.1', port, method, path: url, headers, agent: false },
          (res) => {
            let body = '';
            res.on('data', (data: Buffer) => {
              body += data.toString();
            });
            res.on('end', () => {
              resolve(body);
            });
            res.on('error', reject);
          },
        )
        .on('error', reject)
        .end();
    });

  const states = async (): Promise<Record<string, State>> => {
    const seen: Record<string, State> = {};
    await until(async () => {
      const state = JSON.parse(await call('GET', '/state')) as State;
      seen[state.me] = state;
      return Object.keys(seen).length === 2;
    });
    return seen;
  };

  afterEach(async () => {
    parent.kill('SIGTERM');
    await exitCode;
  });

  it('starts the second once the first serves, and both answer', async () => {
    await run();
    await until(() => said('serving 2') === 1);
    const { 1: one, 2: two } = await states();
    expect(output.indexOf('serving 1'))
      .to.be.lessThan(output.indexOf('starting 2'))
      .and.greaterThan(-1);
    expect(one!.pid).to.not.equal(two!.pid);
    expect([one!.first, two!.first]).to.deep.equal([true, false]);
  });

  it('a settings reload reaches both, once each and as the same caller, whichever answers it', async () => {
    await run();
    await until(() => said('serving 2') === 1);
    const callers = ['Bearer a', 'Bearer b', 'Bearer c'];
    const paths = [RELOAD, `${RELOAD}/`, RELOAD.toLowerCase()];
    for (const [i, authorization] of callers.entries())
      await call('POST', paths[i]!, { authorization });
    const { 1: one, 2: two } = await states();
    expect(one!.reloads).to.deep.equal(callers);
    expect(two!.reloads).to.deep.equal(callers);
  });

  it('a settings reload whose token is refused stays with the process that answers it', async () => {
    await run();
    await until(() => said('serving 2') === 1);
    await call('POST', RELOAD, { authorization: 'Bearer refused' });
    const { 1: one, 2: two } = await states();
    expect([...one!.reloads, ...two!.reloads]).to.deep.equal([
      'Bearer refused',
    ]);
  });

  it('a settings reload that fails in one process fails for the caller, whichever answers it', async () => {
    await run({ TEST_FAIL_RELOAD: '2' });
    await until(() => said('serving 2') === 1);
    await until(async () =>
      (await call('POST', RELOAD, { authorization: 'Bearer a' })).includes(
        'not in use everywhere yet',
      ),
    );
  });

  it('a settings reload does not go through the proxy of the container', async () => {
    const asked: (string | undefined)[] = [];
    const proxy = http
      .createServer((req, res) => {
        asked.push(req.url);
        res.writeHead(502).end();
      })
      .listen(0, '127.0.0.1');
    await new Promise((resolve) => proxy.once('listening', resolve));
    const { port: at } = proxy.address() as AddressInfo;
    const url = `http://127.0.0.1:${String(at)}`;
    try {
      await run({
        HTTP_PROXY: url,
        http_proxy: url,
        NO_PROXY: '',
        no_proxy: '',
      });
      await until(() => said('serving 2') === 1);
      await call('POST', RELOAD, { authorization: 'Bearer a' });
      const { 1: one, 2: two } = await states();
      expect(asked).to.deep.equal([]);
      expect([one!.reloads, two!.reloads]).to.deep.equal([
        ['Bearer a'],
        ['Bearer a'],
      ]);
    } finally {
      proxy.close();
    }
  });

  it('a settings reload waits for a process that is starting', async () => {
    await run({ TEST_SLOW_START_MS: '1500' });
    await until(() => said('starting 2') === 1);
    await call('POST', RELOAD, { authorization: 'Bearer a' });
    expect(said('serving 2'), output).to.equal(1);
    expect((await states())[2]!.reloads).to.deep.equal(['Bearer a']);
  });

  it('a changed setting reaches the watches of both, whichever wrote it, past one that fails', async () => {
    await run({ TEST_SETTING: '/services/endpoints' });
    await until(() => said('serving 2') === 1);
    for (const value of ['a', 'b', 'c'])
      await call('POST', `/setting/${value}`);
    await until(async () =>
      Object.values(await states()).every(
        ({ setting }) => new Set(setting).size === 3,
      ),
    );
    const { 1: one, 2: two } = await states();
    expect(one!.setting).to.include.members(['a', 'b', 'c']);
    expect(two!.setting).to.include.members(['a', 'b', 'c']);
    expect([said('serving 1'), said('serving 2')]).to.deep.equal([1, 1]);
  });

  it('one process at a time works under a key, and another key does not wait for it', async () => {
    await run();
    await until(() => said('serving 2') === 1);
    await Promise.all([
      ...Array.from({ length: 8 }, () => call('POST', '/alone/a')),
      call('POST', '/alone/b'),
    ]);
    const steps = output
      .split('\n')
      .filter((line) => /^(enter|leave) /.test(line));
    const ofA = steps.filter((line) => line.includes(' a '));
    expect(ofA).to.have.length(16);
    ofA.forEach((line, i) => {
      expect(
        line.startsWith(i % 2 === 0 ? 'enter' : 'leave'),
        ofA.join('\n'),
      ).to.equal(true);
    });
    expect(
      new Set(ofA.map((line) => line.slice(-1))).size,
      'both processes had the key',
    ).to.equal(2);
    const b = steps.findIndex((line) => line.startsWith('enter b'));
    expect(
      steps.slice(0, b).filter((line) => line.startsWith('leave a')),
      'b did not wait for all of a',
    ).to.have.length.lessThan(4);
  });

  it('a process that dies gives its key back and starts again; the other goes on', async () => {
    await run();
    await until(() => said('serving 2') === 1);
    await call('POST', '/alone/a?die').catch(() => undefined);
    const died = /enter a (\d)/.exec(output)![1]!;
    await call('POST', '/alone/a');
    expect(said(`leave a ${died === '1' ? '2' : '1'}`), output).to.equal(1);
    await until(() => said(`serving ${died}`) === 2);
    expect(Object.keys(await states())).to.have.length(2);
  });

  it('goes on when the second process cannot be started, and starts it later', async () => {
    await run({ TEST_REFUSE_SECOND: '1' });
    await until(() => said('serving 2') === 1);
    expect(output).to.include('ENOENT').and.include('refused by an exception');
    expect(Object.keys(await states())).to.have.length(2);
    expect(said('serving 1'), output).to.equal(1);
  });

  it('goes on when a message to a process cannot be sent', async () => {
    await run();
    await until(() => said('serving 2') === 1);
    const before = await states();
    parent.kill('SIGUSR2');
    await until(() => output.split('write EPIPE').length > 2);
    const after = await states();
    expect([after[1]!.pid, after[2]!.pid]).to.deep.equal([
      before[1]!.pid,
      before[2]!.pid,
    ]);
  });

  it('a stop reaches both, and the parent ends after them', async () => {
    await run();
    await until(() => said('serving 2') === 1);
    parent.kill('SIGTERM');
    expect(await exitCode).to.equal(0);
    expect([said('stopping 1'), said('stopping 2')]).to.deep.equal([1, 1]);
  });

  it('ends with the exit code of the first process when that cannot start', async () => {
    await run({ TEST_FAIL_AT_START: '1' });
    expect(await exitCode).to.equal(4);
  });
});

describe('the only API process', () => {
  it('does everything itself and waits for nobody', async () => {
    expect(isFirstApiProcess()).to.equal(true);
    expect(await aloneAmongProcesses('a', () => Promise.resolve(5))).to.equal(
      5,
    );
    (await answerOtherProcesses(() => undefined))();
  });
});
