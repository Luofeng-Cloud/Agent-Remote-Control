import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  base: './',
  build: {
    outDir: '../web/dist',
    emptyOutDir: true,
    target: 'es2022',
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
