import { defineConfig } from 'vitest/config'
import vite from './vite.config.ts'

export default defineConfig({
  ...vite,
  test: {
    projects: [
      { extends: true, test: { name: 'unit', include: ['src/**/*.test.ts'] } },
      { extends: true, test: { name: 'dom', include: ['src/**/*.test.tsx'], environment: 'jsdom' } },
    ],
  },
})
