import { defineConfig } from 'vitest/config';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

export default defineConfig({
  // tsconfig.json's `jsx: "preserve"` (Next.js's own build handles the
  // transform) leaves raw JSX in place for Vite 8's default oxc
  // transformer, which then fails to parse it — override just for the
  // Vitest/oxc pipeline so `.tsx` component tests can render real JSX
  // without adding a new toolchain dependency (no `@vitejs/plugin-react`
  // needed: oxc's built-in JSX transform is enough for plain React
  // component tests).
  oxc: {
    jsx: { runtime: 'automatic' },
  },
  test: {
    environment: 'jsdom',
    // jsdom's per-window storage, not Node's native Web Storage, which shadows it.
    // Node versions without the flag reject it, so only pass it where it exists.
    execArgv: process.allowedNodeEnvironmentFlags.has('--no-experimental-webstorage')
      ? ['--no-experimental-webstorage']
      : [],
    globals: false,
    setupFiles: ['./vitest.setup.ts'],
    // Room for more than one wait of vitest.setup.ts's `asyncUtilTimeout` in a test.
    testTimeout: 20_000,
    // Its ESM build imports files without extensions, which only a bundler resolves.
    server: { deps: { inline: ['react-pdf-highlighter'] } },
    // Every unit test under app/ and lib/. A hand-kept list let new test
    // files sit unrun: three never ran, and one of them caught a real bug.
    // Playwright (tests/e2e) and Electron (electron/, run by
    // test:electron) have their own runners; the e2e lanes' own pure guards
    // (tests/e2e/**/support) are unit tested here, since no browser lane runs
    // when they refuse.
    // ee/ holds the licensed features this repository ships (SAML sign-in).
    include: [
      'app/**/*.test.{ts,tsx}',
      'lib/**/*.test.{ts,tsx}',
      'ee/**/*.test.{ts,tsx}',
      'tests/e2e/**/support/**/*.test.ts',
    ],
    passWithNoTests: false,
    // `include` lists every source file, loaded by a test or not, so the
    // percentage counts untested files instead of hiding them.
    coverage: {
      provider: 'v8',
      include: ['app/**/*.{ts,tsx}', 'lib/**/*.{ts,tsx}'],
      exclude: ['**/*.test.{ts,tsx}', '**/__tests__/**', '**/*.d.ts', 'lib/contracts/**/generated/**'],
      reporter: ['text-summary', 'json-summary', 'json', 'html'],
      reportsDirectory: 'coverage/unit',
      // Only ever raise the frontend minimum; never lower it to make a PR pass. Add tests instead.
      // Enforced only by `npm run test:unit:coverage` (plain `test:unit` skips coverage).
      // Keep this in step with the Slack text in .github/workflows/weekly-coverage.yml.
      thresholds: {
        statements: 33,
        branches: 30,
        functions: 29,
        lines: 34,
      },
    },
  },
  resolve: {
    alias: {
      '@/chat': path.resolve(__dirname, './app/(main)/chat'),
      '@/knowledge-base': path.resolve(__dirname, './app/(main)/knowledge-base'),
      '@/workspace': path.resolve(__dirname, './app/(main)/workspace'),
      '@': path.resolve(__dirname, '.'),
    },
  },
});
