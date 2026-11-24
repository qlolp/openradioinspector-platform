import { defineConfig } from '@playwright/test';

const preview = process.env.ORI_WEB_PREVIEW === '1';
const componentSpecs = [
  '**/live-publication.spec.ts',
  '**/live-seed-order.spec.ts',
  '**/renderer-ownership.spec.ts',
];
const componentURL = 'http://127.0.0.1:18773/modern/';

export const coreFixtureServer = {
  command: `${process.env.ORI_PYTHON || 'python3'} tests/core_fixture.py`,
  url: 'http://127.0.0.1:18771/api/v1/health',
  reuseExistingServer: false,
  timeout: 30000,
};

export default defineConfig({
  testDir: './e2e',
  projects: preview
    ? [
        { name: 'installed-ui', testIgnore: componentSpecs },
        { name: 'component-fixtures', testMatch: componentSpecs, use: { baseURL: componentURL } },
      ]
    : undefined,
  workers: 1,
  timeout: 30000,
  use: {
    baseURL: 'http://127.0.0.1:18772/modern/',
    viewport: { width: 1440, height: 1000 },
    launchOptions: {
      executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium',
      args: ['--no-sandbox', '--use-angle=swiftshader-webgl', '--enable-unsafe-swiftshader'],
    },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  webServer: [
    coreFixtureServer,
    {
      command: preview
        ? 'npm run preview -- --port 18772 --strictPort'
        : 'npm run dev -- --port 18772 --strictPort',
      url: 'http://127.0.0.1:18772/modern/',
      reuseExistingServer: false,
    },
    ...(preview
      ? [
          {
            command: 'npm run dev -- --host 127.0.0.1 --port 18773 --strictPort',
            url: componentURL,
            reuseExistingServer: false,
          },
        ]
      : []),
  ],
});
