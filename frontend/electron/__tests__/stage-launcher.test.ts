import test, { type TestContext } from 'node:test';
import * as assert from 'node:assert/strict';
import { spawn, spawnSync } from 'child_process';
import { createHash } from 'crypto';
import * as fs from 'fs';
import * as http from 'http';
import type { AddressInfo } from 'net';
import * as os from 'os';
import * as path from 'path';

const SCRIPTS = path.resolve(__dirname, '..', '..', '..', 'scripts', 'electron');

/** Runs a packaging script (not blocking: the archive is served from this process). */
function run(script: string, args: string[], env: Record<string, string>): Promise<{ code: number | null; out: string }> {
  const { PIPESHUB_NATIVE_BUNDLE: _dir, PIPESHUB_NATIVE_BUNDLE_URL: _url, ELECTRON_ARCH: _arch, ...rest } = process.env;
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(SCRIPTS, script), ...args], { env: { ...rest, ...env } });
    let out = '';
    child.stdout.on('data', (d) => (out += d));
    child.stderr.on('data', (d) => (out += d));
    child.once('close', (code) => resolve({ code, out }));
  });
}

async function fixture(t: TestContext) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'ph-stage-'));
  // The layout `deployment/native/bundle.sh --archive` writes: everything inside one pipeshub-native/ folder.
  for (const file of ['node/bin/node', 'launcher/src/main.ts', 'pg/bin/postgres']) {
    const full = path.join(work, 'src', 'pipeshub-native', file);
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.writeFileSync(full, file);
  }
  const archive = path.join(work, 'bundle.tar.gz');
  assert.equal(spawnSync('tar', ['-C', path.join(work, 'src'), '-czf', archive, 'pipeshub-native']).status, 0);
  const bytes = fs.readFileSync(archive);
  let requests = 0;
  const server = http.createServer((_req, res) => {
    requests += 1;
    res.end(bytes);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.close();
    fs.rmSync(work, { recursive: true, force: true });
  });
  return {
    dest: path.join(work, 'dest'),
    folder: path.join(work, 'src', 'pipeshub-native'),
    url: `http://127.0.0.1:${(server.address() as AddressInfo).port}/bundle.tar.gz`,
    sha256: createHash('sha256').update(bytes).digest('hex'),
    requests: () => requests,
  };
}

test('stages the archive bundle.sh makes when its SHA-256 is the one named', async (t) => {
  const f = await fixture(t);
  const { code, out } = await run('stage-launcher.mjs', [f.dest], { PIPESHUB_NATIVE_BUNDLE_URL: `${f.url}#sha256=${f.sha256}` });
  assert.equal(code, 0, out);
  assert.deepEqual(fs.readdirSync(f.dest).sort(), ['launcher', 'node', 'pg']);
});

test('an archive with another SHA-256, or none named, is never staged', async (t) => {
  const f = await fixture(t);
  const wrong = await run('stage-launcher.mjs', [f.dest], { PIPESHUB_NATIVE_BUNDLE_URL: `${f.url}#sha256=${'0'.repeat(64)}` });
  assert.notEqual(wrong.code, 0);
  assert.match(wrong.out, /not used/);
  assert.deepEqual(fs.readdirSync(f.dest), []);
  assert.equal(f.requests(), 1);

  const unnamed = await run('stage-launcher.mjs', [f.dest], { PIPESHUB_NATIVE_BUNDLE_URL: f.url });
  assert.notEqual(unnamed.code, 0);
  assert.match(unnamed.out, /#sha256=/);
  assert.equal(f.requests(), 1, 'refused before the download');
  assert.deepEqual(fs.readdirSync(f.dest), []);
});

test('a bundle folder is staged as it is; with no bundle the folder is empty', async (t) => {
  const f = await fixture(t);
  assert.equal((await run('stage-launcher.mjs', [f.dest], { PIPESHUB_NATIVE_BUNDLE: f.folder })).code, 0);
  assert.deepEqual(fs.readdirSync(f.dest).sort(), ['launcher', 'node', 'pg']);
  assert.equal((await run('stage-launcher.mjs', [f.dest], {})).code, 0);
  assert.deepEqual(fs.readdirSync(f.dest), []);
});

test('a bundle folder that overlaps the staging folder is refused, and neither is touched', async (t) => {
  const f = await fixture(t);
  for (const dest of [f.folder, path.dirname(f.folder), path.join(f.folder, 'staged')]) {
    const { code, out } = await run('stage-launcher.mjs', [dest], { PIPESHUB_NATIVE_BUNDLE: f.folder });
    assert.notEqual(code, 0, dest);
    assert.match(out, /overlap/);
    assert.deepEqual(fs.readdirSync(f.folder).sort(), ['launcher', 'node', 'pg']);
  }
});

test('one bundle is never packed for several platforms or architectures', async () => {
  for (const [mode, arch] of [['all', 'x64'], ['mac', ''], ['win', 'x64']]) {
    const { code, out } = await run('build.mjs', [mode], { PIPESHUB_NATIVE_BUNDLE: '/some/bundle', ELECTRON_ARCH: arch });
    assert.equal(code, 1, `${mode} ${arch}`);
    assert.match(out, /one platform and architecture/);
  }
});
