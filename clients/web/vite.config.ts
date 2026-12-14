/// <reference types="vitest/config" />
import { defineConfig } from 'vite';
import { fileURLToPath } from 'node:url';

export default defineConfig({
  base: '/modern/',
  test: { maxWorkers: 2 },
  server: {
    fs: { allow: [fileURLToPath(new URL('../..', import.meta.url))] },
    proxy: { '/api': { target: 'http://127.0.0.1:18771', changeOrigin: false, ws: true } },
  },
  build: {
    rollupOptions: { input: ['index.html', 'renderer-lab.html'] },
    target: 'es2022',
    sourcemap: false,
  },
});
