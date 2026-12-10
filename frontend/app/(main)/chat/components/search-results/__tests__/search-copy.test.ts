/**
 * TS-I18N-01 and TS-I18N-02 for the search and Sources narrowing strings (`search.*`): every locale has every key,
 * with each plural form its own language needs, and the en-US copy has no em dash, no "Unknown" or "N/A", and is in
 * sentence case.
 */
import { describe, it, expect } from 'vitest';
import { locales } from '@/lib/i18n/locales';

type Tree = { [key: string]: string | Tree };
const PLURAL = /_(zero|one|two|few|many|other)$/;

function leaves(tree: Tree, prefix = ''): Map<string, string> {
  const out = new Map<string, string>();
  for (const [k, v] of Object.entries(tree)) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (typeof v === 'string') out.set(key, v);
    else for (const [kk, vv] of leaves(v, key)) out.set(kk, vv);
  }
  return out;
}

const all = locales as unknown as Record<string, Tree>;
const EN = leaves((all['en-US'].search as Tree) ?? {}, 'search');
const pluralBases = [...new Set([...EN.keys()].filter((k) => PLURAL.test(k)).map((k) => k.replace(PLURAL, '')))];
const singular = [...EN.keys()].filter((k) => !PLURAL.test(k));

// Words that keep their capital inside a sentence: product and brand names, file formats.
const PROPER = new Set(['PipesHub', 'PDF', 'Word']);

describe('search narrowing copy', () => {
  it('every locale has every key, with plural forms for each locale', () => {
    expect(EN.size).toBeGreaterThan(30);
    expect(Object.keys(all)).toHaveLength(10);
    for (const [lang, tree] of Object.entries(all)) {
      const have = leaves((tree.search as Tree) ?? {}, 'search');
      for (const key of singular) expect(have.has(key), `${lang} ${key}`).toBe(true);
      const categories = new Intl.PluralRules(lang).resolvedOptions().pluralCategories;
      for (const base of pluralBases) {
        for (const c of categories) {
          // Czech "many" is for fractions only; it is still present, since i18next asks for it.
          expect(have.has(`${base}_${c}`), `${lang} ${base}_${c}`).toBe(true);
        }
      }
      for (const [key, value] of have) expect(value.trim(), `${lang} ${key}`).not.toBe('');
    }
  });

  it('has no em dash, no Unknown or N/A, and is in sentence case', () => {
    for (const [key, value] of EN) {
      expect(value, key).not.toContain('\u2014');
      expect(value, key).not.toMatch(/\bunknown\b|\bN\/A\b/i);
      // Each sentence starts with a capital; inside one, only names keep theirs.
      for (const sentence of value.replace(/\{\{\w+\}\}/g, 'x').split(/[.:]\s+/)) {
        const words = sentence.split(/[\s,.]+/).filter(Boolean);
        for (const w of words.slice(1)) {
          if (/^[A-Z]/.test(w) && !PROPER.has(w)) throw new Error(`${key}: "${w}" is capitalised in "${value}"`);
        }
      }
    }
  });
});
