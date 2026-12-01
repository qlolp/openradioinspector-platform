import { defineConfig } from '@playwright/test';
export default defineConfig({
  testDir: './renderer-lab-tests',
  testMatch: '**/*.pw.ts',
  workers: 1,
  timeout: 90000,
  use: {
    baseURL: 'http://127.0.0.1:18776/modern/',
    launchOptions: {
      executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium',
      args: [
        '--no-sandbox',
        '--use-angle=swiftshader',
        '--enable-unsafe-swiftshader',
        '--enable-unsafe-webgpu',
        '--enable-features=Vulkan',
        '--use-vulkan=swiftshader',
        '--use-webgpu-adapter=swiftshader',
      ],
    },
  },
  webServer: {
    command: 'npm run preview -- --port 18776 --strictPort',
    url: 'http://127.0.0.1:18776/modern/renderer-lab.html',
  },
});
