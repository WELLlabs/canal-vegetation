import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  // Relative asset URLs (./assets/...), so the same build works at / and under a path prefix
  // such as /canal-blockage/ behind a reverse proxy.
  base: './',
  server: {
    port: 5173,
    proxy: { '/api': 'http://localhost:8000' },
  },
})
