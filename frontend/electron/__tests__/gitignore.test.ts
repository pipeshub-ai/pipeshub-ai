import test from 'node:test';
import * as assert from 'node:assert/strict';
import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { ignoreRule } from '../local-repos/gitignore';

const PATTERNS = [
  '[Ss]ecret.txt', 'cache/**/private.txt', '**/deep.txt', 'logs/**', 'a/**/b/**/c.txt', '*.log', '/only-here.txt', 'src/*.key', 'build/',
  '[!a-c]x', '[^a-c]y', '[]]z', '[a-]q', '[[:digit:]]*.dat', 'file?.txt', '\\#hash', '\\!bang', 'sp\\ ', 'trail   ', 'a**b', '*/one', 'x\\*y',
  '[unclosed', '**', '/**/k.txt', 'dir/**/', '*.t[xm][tl]', '[\\]]w', 'src', 'd*r/f*.c', '日*.txt', '[[:constructor:]]*', '[[:__proto__:]]*',
];
const PATHS = [
  'Secret.txt', 'secret.txt', 'sub/Secret.txt', 'cache/private.txt', 'cache/a/private.txt', 'cache/a/b/private.txt', 'deep.txt', 'q/w/deep.txt',
  'logs/x', 'logs/y/z', 'a/b/c.txt', 'a/1/b/2/3/c.txt', 'a/c.txt', 'run.log', 'src/run.log', 'only-here.txt', 'src/only-here.txt', 'src/k.key',
  'src/sub/k.key', 'build/out', 'src/build/out', 'ax', 'dx', 'dy', 'by', ']z', '-q', 'aq', 'bq', '1.dat', 'x1.dat', 'file1.txt', 'file12.txt',
  '#hash', '!bang', 'sp ', 'trail', 'ab', 'aXYb', 'p/one', 'one', 'p/q/one', 'x*y', 'xzy', '[unclosed', 'k.txt', 'm/k.txt', 'dir/e/f', ']w',
  'page.html', 'page.tml', 'dir/foo.c', 'door/f.c', '日本.txt',
];

test('a rule ignores exactly what git ignores', (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'ph-ignore-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const git = (...args: string[]) => spawnSync('git', args, {
    cwd: root, encoding: 'utf8', input: PATHS.join('\0') + '\0', env: { ...process.env, GIT_CONFIG_GLOBAL: os.devNull, GIT_CONFIG_NOSYSTEM: '1' },
  });
  assert.equal(git('init', '-q').status, 0);
  git('config', 'core.ignorecase', 'false');
  for (const pattern of PATTERNS) {
    fs.writeFileSync(path.join(root, '.gitignore'), `${pattern}\n`);
    const checked = git('check-ignore', '--no-index', '-z', '--stdin');
    assert.ok(checked.status === 0 || checked.status === 1, checked.stderr);
    const rule = ignoreRule(pattern);
    // As the walk does: a file is out when its folder is, or when the rule names it.
    const ours = PATHS.filter((file) => {
      const parts = file.split('/');
      return parts.some((_, i) => rule?.(parts.slice(0, i + 1).join('/'), i < parts.length - 1));
    });
    assert.deepEqual(ours, checked.stdout.split('\0').filter(Boolean), pattern);
  }
});

test('comments, blank lines and negations are no rules, and a Windows line end is not part of one', () => {
  for (const line of ['', '   ', '# note', '!keep.txt', '\r']) assert.equal(ignoreRule(line), null, JSON.stringify(line));
  assert.equal(ignoreRule('a.txt\r')?.('a.txt', false), true);
});

test('no pattern takes long, whatever the names are', () => {
  const started = Date.now();
  const name = `${'a'.repeat(250)}.txt`;
  assert.equal(ignoreRule(`${'a*'.repeat(100)}b`)?.(name, false), false);
  assert.equal(ignoreRule(`${'**/a*/'.repeat(100)}b`)?.(Array(200).fill('a').join('/'), false), false);
  assert.equal(ignoreRule(`${'x'.repeat(1000)}${' '.repeat(100_000)}`)?.(name, false), false);
  assert.ok(Date.now() - started < 1000, `${Date.now() - started} ms`);
});
