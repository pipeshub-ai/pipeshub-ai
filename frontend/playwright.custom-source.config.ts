import { defineConfig, devices } from '@playwright/test';

/**
 * The custom source screens against a production build, with every answer of the server stubbed: no PipesHub server,
 * login or .env needed. Run `npm run build` first; CUSTOM_SOURCE_PORT picks the port `next start` listens on.
 */
const port = Number(process.env.CUSTOM_SOURCE_PORT || 3299);

export default defineConfig({
  testDir: './tests/custom-source',
  testMatch: /.*\.spec\.ts/,
  forbidOnly: !!process.env.CI,
  workers: 2,
  timeout: 60_000,
  reporter: [['list']],
  use: { baseURL: `http://localhost:${port}`, ...devices['Desktop Chrome'], timezoneId: 'UTC' },
  webServer: {
    command: `npx next start -p ${port}`,
    url: `http://localhost:${port}/login/`,
    reuseExistingServer: false,
    timeout: 120_000,
  },
});
