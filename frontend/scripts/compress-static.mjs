// Writes a .br and a .gz next to every script, style sheet and data file under <export>/_next/static, so the Node API
// can send them compressed (see precompressed-static.middleware.ts). Usage: node scripts/compress-static.mjs <export>
import { readdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { promisify } from 'node:util';
import { brotliCompress, constants, gzip } from 'node:zlib';

const root = path.join(process.argv[2] ?? 'out', '_next', 'static');
const files = readdirSync(root, { recursive: true }).filter((name) => /\.(?:js|css|json)$/.test(name));

let plain = 0;
let brotli = 0;
// One file at a time in each of four lines: zlib runs on Node's four worker threads.
const compress = async () => {
  for (let name = files.pop(); name !== undefined; name = files.pop()) {
    const file = path.join(root, name);
    const bytes = readFileSync(file);
    const br = await promisify(brotliCompress)(bytes, {
      params: { [constants.BROTLI_PARAM_SIZE_HINT]: bytes.length },
    });
    writeFileSync(`${file}.br`, br);
    writeFileSync(`${file}.gz`, await promisify(gzip)(bytes, { level: 9 }));
    plain += bytes.length;
    brotli += br.length;
  }
};
const count = files.length;
if (count === 0) throw new Error(`No files to compress under ${root}`);
await Promise.all([compress(), compress(), compress(), compress()]);
console.log(`Compressed ${count} static files: ${plain} bytes, ${brotli} with brotli`);
