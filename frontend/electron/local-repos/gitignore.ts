/**
 * `.gitignore` patterns for a folder that is not a git repository. The patterns come with the folder, so a downloaded
 * project chooses them: matching must not take long for any pattern. A regular expression does (`a*a*a*a*b` against
 * `aaaa…` backtracks for minutes, in the `ignore` and `minimatch` packages too), so names are compared step by step, with
 * work bounded by pattern length times name length.
 */

/** Tests a path relative to the folder that holds the .gitignore. */
export type IgnoreTest = (rel: string, isDir: boolean) => boolean;

/** One item of a pattern: STAR stands for any run of items, a function for exactly one. */
const STAR = Symbol('any run');
type Item<T> = typeof STAR | ((value: T) => boolean);

/** Whether the pattern covers all values. Only the last STAR is ever retried, which is enough and keeps the work bounded. */
function matches<T>(pattern: Item<T>[], values: ArrayLike<T>): boolean {
  let p = 0;
  let v = 0;
  let star = -1;
  let resume = 0;
  while (v < values.length) {
    const item = pattern[p];
    if (item === STAR) {
      star = p++;
      resume = v;
    } else if (item && (item as (value: T) => boolean)(values[v])) {
      p++;
      v++;
    } else if (star >= 0) {
      p = star + 1;
      v = ++resume;
    } else return false;
  }
  while (pattern[p] === STAR) p++;
  return p === pattern.length;
}

const POSIX_CLASSES: Record<string, RegExp> = {
  alnum: /[A-Za-z0-9]/, alpha: /[A-Za-z]/, blank: /[ \t]/, cntrl: /[\x00-\x1f\x7f]/, digit: /[0-9]/, graph: /[\x21-\x7e]/, // eslint-disable-line no-control-regex
  lower: /[a-z]/, print: /[\x20-\x7e]/, punct: /[!-/:-@[-`{-~]/, space: /\s/, upper: /[A-Z]/, xdigit: /[0-9A-Fa-f]/,
};

/** A `[…]` starting at `i`: its test and the index after it, or null when it never closes (git then matches nothing). */
function characterClass(chars: string[], i: number): { test: (c: string) => boolean; next: number } | null {
  let at = i + 1;
  const negated = chars[at] === '!' || chars[at] === '^';
  if (negated) at++;
  const tests: ((c: string) => boolean)[] = [];
  for (let first = true; first || chars[at] !== ']'; first = false) {
    if (at >= chars.length) return null;
    if (chars[at] === '[' && chars[at + 1] === ':') {
      const end = chars.indexOf(']', at + 2);
      const known = end > 0 && chars[end - 1] === ':' ? POSIX_CLASSES[chars.slice(at + 2, end - 1).join('')] : undefined;
      if (!known) return null;
      tests.push((c) => known.test(c));
      at = end + 1;
      continue;
    }
    if (chars[at] === '\\') at++;
    const from = chars[at++];
    if (from === undefined) return null;
    let to = from;
    if (chars[at] === '-' && chars[at + 1] !== undefined && chars[at + 1] !== ']') {
      at++;
      if (chars[at] === '\\') at++;
      to = chars[at++];
      if (to === undefined) return null;
    }
    tests.push((c) => c >= from && c <= to);
  }
  return { test: (c) => c !== '/' && tests.some((t) => t(c)) !== negated, next: at + 1 };
}

/** One path segment of a pattern, or null when no name can match it. */
function segment(text: string): Item<string>[] | null {
  const chars = [...text];
  const items: Item<string>[] = [];
  for (let i = 0; i < chars.length; ) {
    const c = chars[i];
    if (c === '*') {
      if (items[items.length - 1] !== STAR) items.push(STAR);
      i++;
    } else if (c === '?') {
      items.push(() => true);
      i++;
    } else if (c === '[') {
      const found = characterClass(chars, i);
      if (!found) return null;
      items.push(found.test);
      i = found.next;
    } else {
      const literal = c === '\\' ? chars[++i] : c;
      if (literal === undefined) return null;
      items.push((value) => value === literal);
      i++;
    }
  }
  return items;
}

/** One line as a test, or null for a blank line, a comment or a negation. Negations are dropped: ignores more, never less. */
export function ignoreRule(line: string): IgnoreTest | null {
  let p = line.replace(/\r$/, '');
  // Spaces at the end do not count, except one that a backslash keeps.
  let end = p.length;
  while (p[end - 1] === ' ') end--;
  let slashes = 0;
  while (p[end - 1 - slashes] === '\\') slashes++;
  p = p.slice(0, slashes % 2 ? end + 1 : end);
  if (!p || p.startsWith('#') || p.startsWith('!')) return null;
  const dirOnly = p.endsWith('/');
  if (dirOnly) p = p.slice(0, -1);
  // Without a slash the pattern is for a name at any depth; with one it is for the path from here.
  const byName = !p.includes('/');
  if (p.startsWith('/')) p = p.slice(1);
  if (!p) return null;
  const parts = byName ? [p] : p.split('/');
  const items: Item<string[]>[] = [];
  parts.forEach((part, i) => {
    if (!byName && part === '**') {
      items.push(STAR);
      if (i === parts.length - 1) items.push(() => true); // `dir/**`: what is inside, not dir itself
      return;
    }
    const names = segment(part);
    items.push((name) => names !== null && matches(names, name));
  });
  return (rel, isDir) => {
    if (dirOnly && !isDir) return false;
    const path = rel.split('/').map((name) => [...name]);
    return matches(items, byName ? path.slice(-1) : path);
  };
}
