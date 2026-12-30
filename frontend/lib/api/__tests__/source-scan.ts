import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';

/** Every non-test source under `dirs` (from the frontend root) whose text matches `pattern`. */
export function sourcesMatching(dirs: string[], pattern: RegExp): string[] {
  const root = process.cwd();
  return dirs
    .flatMap((dir) => readdirSync(path.join(root, dir), { recursive: true, encoding: 'utf8' }).map((f) => `${dir}/${f}`))
    .filter((f) => /\.tsx?$/.test(f) && !/(^|\/)(__tests__|tests|node_modules)\/|\.(test|spec)\./.test(f))
    .filter((f) => pattern.test(readFileSync(path.join(root, f), 'utf8')))
    .sort();
}
