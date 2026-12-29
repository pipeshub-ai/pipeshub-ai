import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { ESLint, RuleTester } from 'eslint';
import tsParser from '@typescript-eslint/parser';
import designSystem from '../../eslint-rules/design-system.mjs';

// RuleTester reports through the test framework's globals; vitest runs with globals off.
RuleTester.describe = describe;
RuleTester.it = it;
RuleTester.itOnly = it.only;

const tester = new RuleTester({
  languageOptions: { parser: tsParser, parserOptions: { ecmaFeatures: { jsx: true } } },
});

const { rules } = designSystem;

describe('design-system/no-raw-control', () => {
  tester.run('no-raw-control', rules['no-raw-control'], {
    valid: [
      'import { Button } from "@/app/components/ui/button";',
      'import { Flex, TextField } from "@radix-ui/themes";',
      'import type { Button } from "@radix-ui/themes";',
      'import { type Badge, Flex } from "@radix-ui/themes";',
    ],
    invalid: [
      { code: 'import { Flex, Button } from "@radix-ui/themes";', errors: [{ messageId: 'raw' }] },
      { code: 'import { IconButton as Raw, Badge, Callout } from "@radix-ui/themes";', errors: 3 },
    ],
  });
});

describe('design-system/no-scale-text', () => {
  tester.run('no-scale-text', rules['no-scale-text'], {
    valid: [
      '<p style={{ color: "var(--text-secondary)" }} />',
      '<p style={{ color: "var(--red-11)" }} />',
      '<p style={{ backgroundColor: "var(--gray-a3)" }} />',
    ],
    invalid: [
      { code: '<p style={{ color: "var(--slate-11)" }} />', errors: [{ messageId: 'scale' }] },
      { code: '<p style={{ color: on ? "var(--accent-11)" : "var(--gray-a11)" }} />', errors: [{ messageId: 'scale' }] },
    ],
  });
});

describe('design-system/no-typed-motion', () => {
  tester.run('no-typed-motion', rules['no-typed-motion'], {
    valid: [
      '<p style={{ transition: "opacity var(--motion-control) var(--motion-ease)" }} />',
      '<p style={{ transition: open ? "none" : `scale var(--motion-surface)` }} />',
      '<p style={{ transition: "opacity 0s, scale var(--motion-control) 0ms" }} />',
    ],
    invalid: [
      { code: '<p style={{ transition: "all var(--motion-micro)" }} />', errors: [{ messageId: 'all' }] },
      { code: '<p style={{ transition: "color 0.15s ease" }} />', errors: [{ messageId: 'typed' }] },
      { code: '<p style={{ animation: `spin ${"x"} 200ms linear` }} />', errors: [{ messageId: 'typed' }] },
    ],
  });
});

// CI lints only the Node backend, so this test is what holds the screens to these rules.
describe('eslint.config.mjs wiring', () => {
  const cwd = path.resolve(__dirname, '../..');

  it('screens have no finding of these rules', async () => {
    const eslint = new ESLint({ cwd, ruleFilter: ({ ruleId }) => ruleId.startsWith('design-system/') });
    const results = await eslint.lintFiles(['**/app/**/*.{ts,tsx}']);
    const findings = results.flatMap((r) =>
      r.messages
        .filter((m) => m.ruleId?.startsWith('design-system/'))
        .map((m) => `${path.relative(cwd, r.filePath)}:${m.line} ${m.ruleId}`),
    );
    expect(findings).toEqual([]);
  }, 240_000);
});
