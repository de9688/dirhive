// SPDX-License-Identifier: AGPL-3.0-only
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

// `npm run build` writes into the Python package, which serves it.
// `npm run dev` proxies the API to a local `dirhive serve`.
export default defineConfig({
  plugins: [vue()],
  build: { outDir: '../dirhive/web', emptyOutDir: true, assetsDir: 'assets' },
  server: { proxy: { '/api': 'http://127.0.0.1:8000' } },
})
