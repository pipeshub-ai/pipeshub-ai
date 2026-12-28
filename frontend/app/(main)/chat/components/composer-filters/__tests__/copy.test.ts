import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';

const LOCALES = path.resolve(__dirname, '../../../../../../lib/i18n/locales');
// Names of controls and file formats keep their capital inside a sentence.
const PROPER = new Set(['Author', 'Last']);

function leaves(node: unknown, prefix = ''): Array<[string, string]> {
  if (typeof node === 'string') return [[prefix, node]];
  if (!node || typeof node !== 'object') return [];
  return Object.entries(node as Record<string, unknown>).flatMap(([k, v]) => leaves(v, prefix ? `${prefix}.${k}` : k));
}

const strings = (locale: string) =>
  leaves(JSON.parse(readFileSync(path.join(LOCALES, `${locale}.json`), 'utf8')).chat?.composerFilters);

describe('composer filter copy (TS-I18N-02)', () => {
  it('exists in every locale', () => {
    const locales = readdirSync(LOCALES).filter((f) => f.endsWith('.json')).map((f) => f.replace('.json', ''));
    expect(locales).toHaveLength(11);
    for (const locale of locales) expect(strings(locale).length, locale).toBeGreaterThan(15);
  });

  it('has no em dash and no "Unknown" in any locale', () => {
    for (const file of readdirSync(LOCALES).filter((f) => f.endsWith('.json'))) {
      for (const [key, text] of strings(file.replace('.json', ''))) {
        expect(text, `${file} ${key}`).not.toContain('—');
        expect(text, `${file} ${key}`).not.toMatch(/\bunknown\b/i);
      }
    }
  });

  it('is in sentence case in en-US', () => {
    for (const [key, text] of strings('en-US')) {
      const words = text.replace(/\{\{\w+\}\}/g, '').split(/\s+/).filter(Boolean);
      for (let i = 1; i < words.length; i += 1) {
        const bare = words[i].replace(/[^A-Za-z]/g, '');
        // A new sentence starts with a capital.
        if (!bare || !/^[A-Z]/.test(bare) || /[.!?:]$/.test(words[i - 1])) continue;
        expect(PROPER.has(bare), `${key}: "${text}" capitalises "${bare}"`).toBe(true);
      }
    }
  });
});
