import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  base: '/',
  plugins: [react()],
  build: {
    target: 'es2022',
    outDir: '../assets/server/web',
    emptyOutDir: true,
    sourcemap: false,
  },
  resolve: {
    dedupe: ['react', 'react-dom'],
  },
})
