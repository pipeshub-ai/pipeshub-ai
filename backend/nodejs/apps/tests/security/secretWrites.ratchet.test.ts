import { expect } from 'chai';
import fs from 'fs';
import path from 'path';
import { scanSource } from './secretWrites.scanner';

/**
 * A secret-bearing key is only changed through updateConfig. This flags every other write and every direct store access,
 * however the read before it was written (a helper, .catch, ??, finally, another receiver name).
 */
const walkFiles = (dir: string, out: string[] = []): string[] => {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walkFiles(full, out);
    else if (entry.name.endsWith('.ts') && !entry.name.endsWith('.d.ts')) out.push(full);
  }
  return out;
};

const EVASIONS = `
declare const keyValueStore: any; declare const enc: any;
const readApps = async (): Promise<any[]> => {
  try { return JSON.parse(enc.decrypt(await keyValueStore.get('/services/smtp'))); } catch { return []; }
};
export async function t1Helper() { const apps = await readApps(); await keyValueStore.set('/services/smtp', enc.encrypt(JSON.stringify([...apps, 1]))); }
export async function t2PromiseCatch() {
  const raw = await keyValueStore.get('/services/smtp').catch(() => null);
  const cfg = raw ? JSON.parse(enc.decrypt(raw)) : {};
  await keyValueStore.set('/services/smtp', enc.encrypt(JSON.stringify({ ...cfg, host: 'h' })));
}
export async function t3OptionalChain(decryptOrNull: (s: string) => string | null) {
  const raw = await keyValueStore.get('/services/smtp');
  const cfg = JSON.parse(decryptOrNull(raw) ?? '{}');
  await keyValueStore.set('/services/smtp', enc.encrypt(JSON.stringify({ ...cfg, host: 'h' })));
}
export async function t4Finally() {
  let cfg: any = {};
  try { cfg = JSON.parse(enc.decrypt(await keyValueStore.get('/services/smtp'))); } catch { cfg = {}; } finally {
    await keyValueStore.set('/services/smtp', enc.encrypt(JSON.stringify({ ...cfg, host: 'h' })));
  }
}
export async function t5OtherReceiver(store: any) {
  let cfg: any = {};
  try { cfg = JSON.parse(enc.decrypt(await store.get('/services/smtp'))); } catch { cfg = {}; }
  await store.set('/services/smtp', enc.encrypt(JSON.stringify({ ...cfg, host: 'h' })));
}
export async function t6ReturnInNestedCallback() {
  let cfg: any = {};
  try { cfg = JSON.parse(enc.decrypt(await keyValueStore.get('/services/smtp'))); } catch (e) { [e].forEach(() => { return; }); cfg = {}; }
  await keyValueStore.set('/services/smtp', enc.encrypt(JSON.stringify(cfg)));
}
`;

describe('writes of secret-bearing keys go through updateConfig', () => {
  it('flags each of the 6 evasions of a read-hunting rule (the writes themselves are the finding)', () => {
    const names = scanSource(EVASIONS, 'src/x.ts').map((f) => f.functionName).sort();
    expect(names).to.deep.equal(['t1Helper', 't2PromiseCatch', 't3OptionalChain', 't4Finally', 't5OtherReceiver', 't6ReturnInNestedCallback']);
  });

  it('flags a direct store and ignores plain collections and the primitive', () => {
    expect(scanSource("import { RedisDistributedKeyValueStore } from '../keyValueStore/providers/Redis';", 'src/x.ts')).to.have.length(1);
    expect(scanSource('const m = new Map(); m.set("a", 1); const s = new Set(); s.add(1);', 'src/x.ts')).to.deep.equal([]);
    expect(scanSource("await kv.set('/services/x', 1)", 'src/libs/secrets/updateConfig.ts')).to.deep.equal([]);
    // A store that holds no configuration key is skipped only when its write is marked so; a key argument still counts.
    const marked = '// secret-writes: not a configuration key (a database row keyed by org id)\n';
    expect(scanSource(`${marked}await recordStore.set(orgId, true)`, 'src/x.ts')).to.deep.equal([]);
    expect(scanSource('await recordStore.set(orgId, true)', 'src/x.ts')).to.have.length(1);
    expect(scanSource(`${marked}await recordStore.set('/services/smtp', 1)`, 'src/x.ts')).to.have.length(1);
  });

  it('matches its baseline: no new write, and no listed site that is gone', function () {
    // Parses every source file: well past the default 10 s on a loaded CI runner with coverage on.
    this.timeout(120000);
    const root = path.resolve(__dirname, '../../src');
    const baseline = new Set(
      fs
        .readFileSync(path.join(__dirname, 'secret-write-baseline.txt'), 'utf8')
        .split('\n')
        .map((l) => l.trim())
        .filter((l) => l && !l.startsWith('#')),
    );
    const found = new Set<string>();
    for (const file of walkFiles(root)) {
      const rel = path.relative(root, file).replace(/\\/g, '/');
      for (const f of scanSource(fs.readFileSync(file, 'utf8'), rel)) found.add(`${rel}::${f.functionName}`);
    }
    const added = [...found].filter((k) => !baseline.has(k));
    const stale = [...baseline].filter((k) => !found.has(k));
    expect(added, `a secret-bearing key is written without updateConfig:\n${added.join('\n')}`).to.deep.equal([]);
    expect(stale, `listed but no longer writing; remove from the baseline:\n${stale.join('\n')}`).to.deep.equal([]);
  });
});
