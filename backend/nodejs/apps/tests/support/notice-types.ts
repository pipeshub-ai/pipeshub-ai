/** The notice types the sources name in a constant or in the Python enum. One written in place at the call is not found. */
import { readdirSync, readFileSync, statSync } from 'fs';
import path from 'path';
import { RUN_NOTICE_TYPES } from '../../src/libs/repositories/notification/types';

const PYTHON_TYPES = path.resolve(__dirname, '../../../../python/app/services/notification/types.py');
/** A notice type is a constant whose name ends in `_NOTIFICATION` or `_NOTIFICATION_TYPE`. */
const CONSTANT = /\b[A-Z][A-Z0-9_]*_NOTIFICATION(?:_TYPE)?(?:\s*:\s*string)?\s*=\s*['"]([^'"]+)['"]/g;

function filesUnder(dir: string, skip: ReadonlySet<string>): string[] {
  return readdirSync(dir).flatMap((name) => {
    const at = path.join(dir, name);
    if (skip.has(at)) return [];
    if (statSync(at).isDirectory()) return filesUnder(at, skip);
    return at.endsWith('.ts') ? [at] : [];
  });
}

/** The notice types named by constants in the Node sources under `dir`. */
export function nodeNoticeTypes(dir: string, skip: readonly string[] = []): string[] {
  const skipped = new Set(skip.map((at) => path.resolve(at)));
  const found = new Set<string>();
  for (const file of filesUnder(path.resolve(dir), skipped))
    for (const [, type] of readFileSync(file, 'utf8').matchAll(CONSTANT)) found.add(type!);
  return [...found].sort();
}

/** The values of the Python services' `NotificationType`. */
export function pythonNoticeTypes(): string[] {
  const body = /class NotificationType\(str, Enum\):\n([\s\S]*?)\nclass /.exec(readFileSync(PYTHON_TYPES, 'utf8'))?.[1] ?? '';
  return [...body.matchAll(/^ {4}[A-Z_]+ = "([^"]+)"/gm)].map(([, type]) => type!);
}

/** Those a limited token is given although nobody has said what they carry. */
export const undecided = (types: readonly string[], carriesNothing: Readonly<Record<string, string>>): string[] =>
  types.filter((type) => !new RegExp(RUN_NOTICE_TYPES).test(type) && !(type in carriesNothing));
