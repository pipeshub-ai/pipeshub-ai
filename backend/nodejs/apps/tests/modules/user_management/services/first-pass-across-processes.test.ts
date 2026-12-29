import { expect } from 'chai';
import { spawn, type ChildProcess } from 'child_process';
import path from 'path';

// Real processes: the parent, and the two it starts (first-pass.child.ts).
describe('the first pass over older changes, with several API processes', function () {
  this.timeout(90_000);
  let parent: ChildProcess | undefined;

  afterEach(() => {
    parent?.kill('SIGTERM');
  });

  const secondProcess = async (env: NodeJS.ProcessEnv = {}): Promise<void> => {
    parent = spawn(
      process.execPath,
      ['-r', 'ts-node/register', path.join(__dirname, 'first-pass.parent.ts')],
      {
        env: { ...process.env, TS_NODE_TRANSPILE_ONLY: 'true', ...env },
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    );
    let output = '';
    const said = await new Promise<string>((resolve) => {
      const late = setTimeout(() => resolve('still refused'), 60_000);
      for (const stream of [parent!.stdout, parent!.stderr])
        stream!.on('data', (chunk: Buffer) => {
          output += chunk.toString();
          const found = /open(ed after it was refused| at once)/.exec(output);
          if (!found) return;
          clearTimeout(late);
          resolve(found[0]);
        });
    });
    expect(said, output).to.equal('opened after it was refused');
  };

  it('is seen as done by the processes that do not run it, and not before', () =>
    secondProcess());

  it('is seen as done by a process that started after it had ended', () =>
    secondProcess({ TEST_PASS_ENDS_FIRST: '1' }));
});
