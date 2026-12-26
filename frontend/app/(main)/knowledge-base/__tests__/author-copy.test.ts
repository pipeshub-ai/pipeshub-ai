import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const LOCALES = path.resolve(__dirname, '../../../../lib/i18n/locales');
const KEYS = ['filter.author', 'filter.authors', 'filter.authorYou', 'table.author', 'table.lastModifiedBy'];

function read(locale: string): Record<string, Record<string, string>> {
  return JSON.parse(readFileSync(path.join(LOCALES, locale), 'utf8'));
}

const at = (doc: Record<string, Record<string, string>>, key: string) => {
  const [group, name] = key.split('.');
  return doc[group]?.[name];
};

describe('Author copy on Knowledge', () => {
  const files = readdirSync(LOCALES).filter((f) => f.endsWith('.json'));

  it('every locale has every Author key, keeping {{name}}', () => {
    expect(files).toHaveLength(11);
    for (const file of files) {
      const doc = read(file);
      for (const key of KEYS) {
        const text = at(doc, key);
        expect(text, `${file} ${key}`).toBeTruthy();
        if (key === 'filter.authorYou' || key === 'table.lastModifiedBy') expect(text, `${file} ${key}`).toContain('{{name}}');
      }
    }
  });

  it('has no em dash, no "Unknown", and sentence case in en-US', () => {
    const doc = read('en-US.json');
    for (const file of files) {
      for (const key of KEYS) expect(at(read(file), key)).not.toMatch(/—/);
    }
    for (const key of KEYS) {
      const text = at(doc, key);
      expect(text).not.toMatch(/unknown|not recorded/i);
      const words = text.replace(/\{\{\w+\}\}/g, '').trim().split(/\s+/).slice(1);
      expect(words.filter((w) => /^[A-Z]/.test(w)), key).toEqual([]);
    }
  });
});
