import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { contrastRatio } from '@/lib/utils/contrast';

const css = readFileSync(path.join(__dirname, '..', 'globals.css'), 'utf8');
const olive = (name: string) => readFileSync(path.join(__dirname, '../../node_modules/@radix-ui/colors', name), 'utf8');
const hex = (text: string, token: string) => /^\s*(#[0-9a-fA-F]{6})/.exec(text.slice(text.indexOf(`${token}:`) + token.length + 1))![1];

describe('the colour of chart marks', () => {
  it.each([
    [':root, .light, .light-theme {', 'olive.css'],
    ['\n.dark, .dark-theme', 'olive-dark.css'],
  ])('stands out 3:1 from the page and from a panel (%s)', (block, palette) => {
    const mark = hex(css.slice(css.indexOf(block)), '--chart-mark');
    for (const step of ['--olive-1', '--olive-2', '--olive-3']) {
      expect(contrastRatio(mark, hex(olive(palette), step)), step).toBeGreaterThanOrEqual(3);
    }
  });
});
