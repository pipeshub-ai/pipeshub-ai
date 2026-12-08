import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

/**
 * The dashboard ships its own copy of the AI mode contract (the frontend image builds from
 * `frontend/` alone). Like the Python and Node copies, it must be byte-identical to the source.
 */
const SOURCE = resolve(__dirname, '..', '..', '..', '..', 'contracts', 'ai-mode', 'profiles.json');
const COPY = resolve(__dirname, '..', 'ai-mode', 'profiles.json');

describe('AI mode contract copy', () => {
  it('is byte-identical to contracts/ai-mode/profiles.json', () => {
    expect(readFileSync(COPY, 'utf8')).toBe(readFileSync(SOURCE, 'utf8'));
  });
});
