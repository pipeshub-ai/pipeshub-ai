/**
 * The repository getters choose by DOC_STORE once and keep their choice, so a suite that runs on both document stores
 * has them choose again for each.
 */
import { existsSync, readdirSync } from 'fs';
import path from 'path';
import { EDITION_REPOSITORY_ROOTS } from '../support/edition-stores';

export function resetRepositoryChoices(): void {
  for (const root of [path.resolve(__dirname, '../../src/libs/repositories'), ...EDITION_REPOSITORY_ROOTS]) {
    for (const entry of readdirSync(root, { withFileTypes: true })) {
      const index = path.join(root, entry.name, 'index.ts');
      if (!entry.isDirectory() || !existsSync(index)) continue;
      // eslint-disable-next-line @typescript-eslint/no-require-imports
      const setters = require(index) as Record<string, unknown>;
      for (const [name, setter] of Object.entries(setters)) {
        // Called with no argument, a setter goes back to the getter's own choice.
        if (/^set\w+(Repository|Lookup)$/.test(name) && typeof setter === 'function') (setter as () => void)();
      }
    }
  }
}
