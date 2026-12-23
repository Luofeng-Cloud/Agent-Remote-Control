import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  base: './',
  publicDir: '../web/static',
  build: {
    outDir: '../web/dist',
    emptyOutDir: true,
    copyPublicDir: false,
    target: 'es2022',
    modulePreload: {
      resolveDependencies: (_filename, deps) => deps.filter((d) => !d.includes('hljs-')),
    },
    rollupOptions: {
      output: {
        hoistTransitiveImports: false,
        manualChunks(id) {
          const norm = id.replace(/\\/g, '/');
          const langMatch = norm.match(/node_modules\/highlight\.js\/(?:es|lib)\/languages\/([^/]+)\.js$/);
          if (langMatch) {
            const ch = langMatch[1][0]?.toLowerCase() || 'z';
            if (ch <= 'e') return 'hljs-langs-1';
            if (ch <= 'l') return 'hljs-langs-2';
            if (ch <= 'r') return 'hljs-langs-3';
            return 'hljs-langs-4';
          }
          if (norm.includes('node_modules/highlight.js/') && !norm.endsWith('.css')) return 'hljs-core';
          if (
            norm.includes('node_modules/react/') ||
            norm.includes('node_modules/react-dom/') ||
            norm.includes('node_modules/scheduler/')
          ) {
            return 'vendor-react';
          }
          if (
            norm.includes('node_modules/marked/') ||
            norm.includes('node_modules/dompurify/') ||
            norm.includes('node_modules/lucide-react/')
          ) {
            return 'vendor-ui';
          }
          return undefined;
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:9300',
        changeOrigin: true,
      },
      '/manifest.webmanifest': {
        target: 'http://127.0.0.1:9300',
        changeOrigin: true,
      },
    },
  },
});
