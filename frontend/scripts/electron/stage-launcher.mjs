/**
 * Stages the native launcher bundle ("run PipesHub on this computer") into
 * resources/pipeshub-native (or the folder given as the first argument), which
 * electron-builder.yml ships as extraResources.
 *
 *   PIPESHUB_NATIVE_BUNDLE=/path/to/bundle   copy a folder (launcher + pg/ py/ app/ node/ ...)
 *   PIPESHUB_NATIVE_BUNDLE_URL=https://...tar.gz#sha256=<hex>
 *                                            download the archive `deployment/native/bundle.sh --archive`
 *                                            makes, check it and unpack it
 *   (neither)                                stage an empty folder: the build works and
 *                                            the app offers "connect to a server" only
 *
 * The bundle must hold its Node (node/bin/node) and the launcher (launcher/src/main.ts); there is no Windows bundle.
 */
import { createHash } from 'crypto';
import { cpSync, createWriteStream, existsSync, mkdirSync, mkdtempSync, realpathSync, rmSync } from 'fs';
import { spawnSync } from 'child_process';
import { tmpdir } from 'os';
import { basename, dirname, join, resolve, sep } from 'path';
import { Readable } from 'stream';
import { pipeline } from 'stream/promises';
import { fileURLToPath } from 'url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const DEST = process.argv[2] ? resolve(process.argv[2]) : join(ROOT, 'resources', 'pipeshub-native');
const NEEDED = ['node/bin/node', 'launcher/src/main.ts'];

/** Downloads, checks and unpacks the archive into `work`; returns the bundle's folder. */
async function download(spec, work) {
  const url = new URL(spec);
  // Its programs are shipped, and signed, as part of the app: only the exact bytes somebody named may be packed.
  const expected = /^#sha256=([0-9a-f]{64})$/i.exec(url.hash)?.[1]?.toLowerCase();
  if (!expected) throw new Error('PIPESHUB_NATIVE_BUNDLE_URL must end in #sha256=<64 hex digits> of the archive');
  url.hash = '';
  const response = await fetch(url);
  if (!response.ok || !response.body) throw new Error(`download failed: ${response.status}`);
  const archive = join(work, 'bundle.tar.gz');
  const hash = createHash('sha256');
  await pipeline(
    Readable.fromWeb(response.body),
    async function* (chunks) {
      for await (const chunk of chunks) {
        hash.update(chunk);
        yield chunk;
      }
    },
    createWriteStream(archive),
  );
  const actual = hash.digest('hex');
  if (actual !== expected) throw new Error(`the bundle's SHA-256 is ${actual}, expected ${expected}: not used`);
  const unpacked = join(work, 'unpacked');
  mkdirSync(unpacked);
  if (spawnSync('tar', ['-xzf', archive, '-C', unpacked], { stdio: 'inherit' }).status !== 0) throw new Error('tar failed');
  rmSync(archive);
  // bundle.sh puts everything in one pipeshub-native/ folder.
  const nested = join(unpacked, 'pipeshub-native');
  return existsSync(join(nested, 'launcher')) ? nested : unpacked;
}

/** The path with links resolved, also when its last parts do not exist yet. */
const real = (path) => (existsSync(path) ? realpathSync(path) : join(real(dirname(path)), basename(path)));
const holds = (outer, inner) => inner === outer || inner.startsWith(outer + sep);

const { PIPESHUB_NATIVE_BUNDLE: folder, PIPESHUB_NATIVE_BUNDLE_URL: url } = process.env;
if (folder) {
  // The destination is emptied first: with one inside the other that deletes the bundle it was given.
  const [from, to] = [real(resolve(folder)), real(resolve(DEST))];
  if (holds(from, to) || holds(to, from)) throw new Error(`PIPESHUB_NATIVE_BUNDLE (${from}) and the staging folder (${to}) overlap; nothing was changed`);
}
rmSync(DEST, { recursive: true, force: true });
mkdirSync(DEST, { recursive: true });

if (folder || url) {
  const work = folder ? null : mkdtempSync(join(tmpdir(), 'pipeshub-native-'));
  try {
    const source = folder || (await download(url, work));
    for (const need of NEEDED) {
      if (!existsSync(join(source, need))) throw new Error(`${need} not found in the bundle`);
    }
    cpSync(source, DEST, { recursive: true, dereference: false, verbatimSymlinks: true });
  } finally {
    if (work) rmSync(work, { recursive: true, force: true });
  }
  console.log('Staged the launcher bundle.');
} else {
  console.log('No launcher bundle given: building without local mode (server mode only).');
}
