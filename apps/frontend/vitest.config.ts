import path from "node:path";
import { fileURLToPath } from "node:url";

import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vitest/config";

const frontendDir = path.dirname(fileURLToPath(import.meta.url));

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      "@": path.resolve(frontendDir, "src")
    }
  },
  define: {
    __WORKBENCH_PUBLIC_CONFIG__: JSON.stringify({
      title: "AI Workbench",
      apiBaseUrl: "http://127.0.0.1:8000"
    })
  },
  test: {
    environment: "happy-dom",
    include: ["tests/**/*.test.ts"]
  }
});
