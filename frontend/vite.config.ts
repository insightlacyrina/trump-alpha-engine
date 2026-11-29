import { readFileSync } from 'node:fs';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';
import { dependencies } from './package.json';

const fontPackages = Object.keys(dependencies).filter(name => name.startsWith('@fontsource/'));

export default defineConfig(({ command, isPreview }) => ({
  plugins: [
    react(),
    {
      name: 'self-hosted-font-licenses',
      apply: 'build',
      generateBundle() {
        for (const name of fontPackages) {
          this.emitFile({
            type: 'asset',
            fileName: `assets/${name.split('/')[1]}-OFL.txt`,
            source: readFileSync(new URL(`./node_modules/${name}/LICENSE`, import.meta.url), 'utf8'),
          });
        }
      },
    },
  ],
  base: command === 'serve' && !isPreview ? '/' : '/assets/',
  build: {
    outDir: '../app/static/dist',
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8792', changeOrigin: false },
    },
  },
}));
