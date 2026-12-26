// The parent of api-processes.test.ts: two of the processes in api-processes.child.ts.
import cluster from 'cluster';
import path from 'path';
import { startApiProcesses } from '../../../src/libs/services/api-processes';

if (process.env.TEST_REFUSE_SECOND) {
  // A machine with no room for one more process says so in two ways: an 'error' and no 'exit', or an exception.
  const fork = cluster.fork.bind(cluster);
  let starts = 0;
  cluster.fork = (env) => {
    starts += 1;
    if (starts === 3) throw new Error('refused by an exception');
    cluster.setupPrimary({ cwd: starts === 2 ? '/no/such/folder' : undefined });
    return fork(env);
  };
  // The wait before the next try.
  const later = global.setTimeout;
  global.setTimeout = ((fn: () => void, ms: number) =>
    later(fn, Math.min(ms, 100))) as never;
}
// What Node emits when a message could not be written to a process.
process.on('SIGUSR2', () => {
  for (const child of Object.values(cluster.workers ?? {}))
    child?.process.emit('error', new Error('write EPIPE'));
});

startApiProcesses(2, path.join(__dirname, 'api-processes.child.ts'));
