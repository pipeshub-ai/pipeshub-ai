/**
 * Several API processes in one container, behind the same ports: a Node process runs its JavaScript on one CPU, so a
 * machine that has more to give needs more of them (NODEJS_WORKERS, src/cluster.ts). A connection goes to one process,
 * and what a request changes in memory changes there only. Most of the API is ready for that, as several replicas of
 * the app run the same way; what one container could take for granted is here: a settings reload and a change of a
 * watched setting reach every process, and moving folders of local storage is done by one at a time. With one process,
 * the default, the functions a process calls change nothing.
 */
import axios from 'axios';
import cluster, { type Worker } from 'cluster';
import type { RequestHandler } from 'express';
import http from 'http';
import type { AddressInfo } from 'net';
import { injectRequestHeaders } from '../context/request-context';
import { withCause } from '../errors/base.error';
import { ServiceUnavailableError } from '../errors/http.errors';
import { markClientSafe } from '../errors/reader-friendly';
import { Logger } from './logger.service';

const logger = Logger.getInstance({ service: 'API processes' });

/** This process's number, from 1; set by the parent. */
export const API_PROCESS_ENV = 'PIPESHUB_API_PROCESS';

/** A call of the function that `inEveryProcess` knows under `name`. */
interface Run {
  api: 'run';
  name: string;
  value: unknown;
}
type ToParent =
  | { api: 'others'; id: number; port?: number }
  | { api: 'lock' | 'unlock'; key: string }
  | Run;
type ToProcess =
  | { api: 'others'; id: number; ports: number[] }
  | { api: 'locked'; key: string }
  | Run;

/** Whether this process does what a container does once: the start-up migrations, the metrics port. */
export function isFirstApiProcess(
  env: NodeJS.ProcessEnv = process.env,
): boolean {
  return (env[API_PROCESS_ENV] ?? '1') === '1';
}

// Both: another tool's cluster has no parent that answers, and a child of this process inherits its environment.
export const isOneOfSeveral = (): boolean =>
  cluster.isWorker && process.env[API_PROCESS_ENV] !== undefined;

const tellParent = (message: ToParent): void => {
  process.send?.(message);
};

const messageOf = (error: unknown): string =>
  error instanceof Error ? error.message : String(error);

const granted = new Map<string, () => void>();

/**
 * Runs `fn` while no other API process of this container runs one for the same key. Within its own process the caller
 * asks for a key once at a time. The parent grants the key, and takes it back when the process that holds it dies.
 */
export async function aloneAmongProcesses<T>(
  key: string,
  fn: () => Promise<T>,
): Promise<T> {
  if (!isOneOfSeveral()) return fn();
  await new Promise<void>((resolve) => {
    granted.set(key, resolve);
    tellParent({ api: 'lock', key });
  });
  try {
    return await fn();
  } finally {
    tellParent({ api: 'unlock', key });
  }
}

/** What `inEveryProcess` runs in this process, by name. */
const shared = new Map<string, Array<(value: never) => void>>();

/**
 * Returns `fn` so that a call in one API process runs it in every one of this container: for what each holds in its own
 * memory. The others get `value` as JSON and run whatever they know under `name`, so with several functions of one name
 * one may run more than once.
 */
export function inEveryProcess<T>(
  name: string,
  fn: (value: T) => void,
): (value: T) => void {
  shared.set(name, [...(shared.get(name) ?? []), fn]);
  return (value) => {
    if (isOneOfSeveral()) tellParent({ api: 'run', name, value });
    fn(value);
  };
}

const runHere = ({ name, value }: Run): void => {
  for (const fn of shared.get(name) ?? []) {
    try {
      fn(value as never);
    } catch (error) {
      logger.error('What another API process asked for failed', {
        name,
        error: messageOf(error),
      });
    }
  }
};

/** The routes that put saved settings into effect in the process that answers (ConfigService calls them after a save), as Express matches them. */
const RELOAD_PATH = /\/update(?:App|Smtp)Config\/?$/i;
/** Longer than a process takes to start: a reload waits for one that is starting. */
const RELOAD_TIMEOUT_MS = 60_000;

/**
 * For the admin who saved settings that a reload then answered 503 for: by one of these processes, or by the route.
 * Whoever handles it logs it, with its cause.
 */
export const notInUseEverywhere = (cause: unknown): ServiceUnavailableError =>
  withCause(
    markClientSafe(
      new ServiceUnavailableError(
        'The settings are saved, but not in use everywhere yet. Save them again in a minute; if that does not help, restart the server.',
      ),
    ),
    cause,
  );

/** The parent only looks up a list. */
const ANSWER_TIMEOUT_MS = 10_000;
let questions = 0;
const answers = new Map<number, (ports: number[]) => void>();

/**
 * The ports of the other API processes, from the parent, which first adds `port` as this one's. A process is on that
 * list before it reads its first setting, and a reload asks for the list after the save: it reads the new setting or
 * gets the reload.
 */
const others = (port?: number): Promise<number[]> =>
  new Promise((resolve, reject) => {
    questions += 1;
    const id = questions;
    const timer = setTimeout(() => {
      answers.delete(id);
      reject(new Error('The parent of the API processes did not answer'));
    }, ANSWER_TIMEOUT_MS);
    answers.set(id, (ports) => {
      clearTimeout(timer);
      answers.delete(id);
      resolve(ports);
    });
    tellParent({ api: 'others', id, port });
  });

const fromAnotherProcess = new WeakSet<http.IncomingMessage>();

const repeatReload = async (
  path: string,
  authorization: string,
): Promise<void> => {
  try {
    const repeats = (await others()).map((port) =>
      axios.post(`http://127.0.0.1:${String(port)}${path}`, undefined, {
        headers: injectRequestHeaders({ authorization }),
        timeout: RELOAD_TIMEOUT_MS,
        // An HTTP_PROXY of the container cannot reach this address, and would be shown the token.
        proxy: false,
      }),
    );
    await Promise.all(repeats);
  } catch (error) {
    throw notInUseEverywhere(error);
  }
};

/**
 * Repeats a settings reload in the container's other API processes, then lets this one do it. `verify` rejects a token
 * the route would refuse: the others see every repeat come from one address, and anyone could use up its request limit.
 * When another could not do it the caller gets an error, and this one keeps its settings until the reload is asked again.
 */
export const reloadInOtherProcesses = (
  verify: (token: string) => Promise<unknown>,
): RequestHandler =>
  // Named, so that the order of the app's middleware can be checked.
  function reloadOtherApiProcesses(req, _res, next): void {
    if (
      !isOneOfSeveral() ||
      req.method !== 'POST' ||
      !RELOAD_PATH.test(req.path) ||
      fromAnotherProcess.has(req)
    ) {
      next();
      return;
    }
    const { authorization = '' } = req.headers;
    void verify(authorization.split(' ')[1] ?? '')
      .then(
        () => repeatReload(req.path, authorization),
        // The route answers a refused token.
        () => undefined,
      )
      .then(() => {
        next();
      }, next);
  };

/**
 * Opens a port of this process's own on which the others repeat a settings reload. Called before the first setting is
 * read: a reload that comes while this process starts is held until the returned function is called, so none is missed.
 */
export async function answerOtherProcesses(
  handle: http.RequestListener,
): Promise<() => void> {
  if (!isOneOfSeveral()) return () => undefined;
  let start!: () => void;
  const started = new Promise<void>((resolve) => {
    start = resolve;
  });
  process.on('message', (message: ToProcess) => {
    if (message.api === 'others') answers.get(message.id)?.(message.ports);
    else if (message.api === 'locked') {
      granted.get(message.key)?.();
      granted.delete(message.key);
    } else runHere(message);
  });
  const server = http.createServer((req, res) => {
    if (!RELOAD_PATH.test(req.url ?? '')) {
      res.writeHead(404).end();
      return;
    }
    fromAnotherProcess.add(req);
    void started.then(() => {
      handle(req, res);
    });
  });
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    // exclusive: this process's own, not shared as the API's ports are.
    server.listen({ port: 0, host: '127.0.0.1', exclusive: true }, resolve);
  });
  await others((server.address() as AddressInfo).port);
  return start;
}

/** Who holds each key and who waits for it, in the order they asked. */
class KeyQueues {
  private readonly queues = new Map<
    string,
    Array<{ process: number; grant: () => void }>
  >();

  ask(key: string, process: number, grant: () => void): void {
    const queue = this.queues.get(key);
    if (queue) {
      queue.push({ process, grant });
      return;
    }
    this.queues.set(key, [{ process, grant }]);
    grant();
  }

  leave(key: string, process: number): void {
    const queue = this.queues.get(key) ?? [];
    const left = queue.filter((entry) => entry.process !== process);
    const next = left[0];
    if (!next) {
      this.queues.delete(key);
      return;
    }
    this.queues.set(key, left);
    if (next !== queue[0]) next.grant();
  }

  leaveAll(process: number): void {
    for (const key of [...this.queues.keys()]) this.leave(key, process);
  }
}

/** A process that was serving starts again at once; one that ended before it served would most likely end so again. */
const RESTART_MS = 1_000;
const RETRY_MS = 20_000;

/**
 * The parent's side: starts `count` processes of `exec`, and one again when it dies. The first starts alone and the
 * others once it serves, as what it prepares at its start is prepared once. The parent ends when no process is left,
 * with the exit code the single process would have given, so whoever started it sees no difference. SIGTERM and SIGINT
 * are passed on, and each process ends its own work first.
 */
export function startApiProcesses(count: number, exec: string): void {
  const running = new Map<number, Worker>();
  const ports = new Map<number, number>();
  const keys = new KeyQueues();
  let serving = false;
  let stopping = false;
  let exitCode = 0;

  const send = (child: Worker, message: ToProcess): void => {
    if (child.isConnected()) child.send(message);
  };

  const start = (number: number): void => {
    let served = false;
    const ended = (code: number | null, signal: string | null): void => {
      running.delete(number);
      ports.delete(number);
      keys.leaveAll(number);
      // While stopping, the first that did not end well decides.
      exitCode = stopping && exitCode !== 0 ? exitCode : (code ?? 1);
      if (running.size === 0) process.exit(exitCode);
      if (stopping) return;
      const inMs = served ? RESTART_MS : RETRY_MS;
      logger.error(
        'An API process ended; the others go on and it starts again',
        {
          number,
          code,
          signal,
          inMs,
        },
      );
      setTimeout(() => {
        if (!stopping) start(number);
      }, inMs);
    };
    const failed = (error: unknown): void => {
      logger.error('An API process could not be started, or not be reached', {
        number,
        error: messageOf(error),
      });
    };
    let child: Worker;
    try {
      child = cluster.fork({ [API_PROCESS_ENV]: String(number) });
    } catch (error) {
      failed(error);
      ended(null, null);
      return;
    }
    running.set(number, child);
    child.on('error', (error) => {
      failed(error);
      // Never started, and no 'exit' says so. A process that could not be sent a message goes on, or its 'exit' follows.
      if (child.process.pid === undefined) ended(null, null);
    });
    child.on('listening', () => {
      served = true;
      if (serving || stopping) return;
      serving = true;
      for (let other = 2; other <= count; other += 1) start(other);
    });
    child.on('message', (message: ToParent) => {
      if (message.api === 'others') {
        const { id, port } = message;
        if (port !== undefined) ports.set(number, port);
        const rest = [...ports].filter(([other]) => other !== number);
        send(child, { api: 'others', id, ports: rest.map(([, at]) => at) });
      } else if (message.api === 'lock') {
        keys.ask(message.key, number, () => {
          send(child, { api: 'locked', key: message.key });
        });
      } else if (message.api === 'run') {
        for (const [other, to] of running) {
          if (other !== number) send(to, message);
        }
      } else keys.leave(message.key, number);
    });
    child.on('exit', ended);
  };

  for (const signal of ['SIGTERM', 'SIGINT'] as const) {
    process.on(signal, () => {
      stopping = true;
      exitCode = 0;
      for (const child of running.values()) child.process.kill(signal);
    });
  }
  cluster.setupPrimary({ exec });
  start(1);
}
