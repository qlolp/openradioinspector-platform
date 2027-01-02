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
    rollupOptions: {
      input: ['index.html', 'renderer-lab.html'],
      output: {
        manualChunks(id) {
          if (id.includes('node_modules/react') || id.includes('node_modules/scheduler')) {
            return 'react-vendor';
          }
          if (id.includes('/src/locales/')) {
            return 'i18n-catalogs';
          }
          if (
            id.includes('/src/spectrum-renderer') ||
            id.includes('/src/waterfall-renderer') ||
            id.includes('/src/spectrum-view') ||
            id.includes('/src/signal-stats')
          ) {
            return 'spectrum-engine';
          }
          if (
            id.includes('/src/ArchiveBaselinePanel') ||
            id.includes('/src/SessionArchiveExportCard') ||
            id.includes('/src/TaskSchedulerPanel') ||
            id.includes('/src/archive-ops-i18n') ||
            id.includes('/src/CandidateDossierPanel') ||
            id.includes('/src/SessionAnalyticsPanel')
          ) {
            return 'archive-ops';
          }
        },
      },
    },
    target: 'es2022',
    sourcemap: false,
  },
});
