import path from "node:path";
import { fileURLToPath } from "node:url";

import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";

import { loadPublicFrontendConfigFromDisk } from "./config/loadPublicConfig";

const frontendDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(frontendDir, "..", "..");
const explicitConfigFile = process.env["WORKBENCH_CONFIG_FILE"];
const publicFrontendConfig = loadPublicFrontendConfigFromDisk(repoRoot, explicitConfigFile);

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      "@": path.resolve(frontendDir, "src")
    }
  },
  define: {
    __WORKBENCH_PUBLIC_CONFIG__: JSON.stringify(publicFrontendConfig)
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    fs: {
      strict: true,
      allow: [
        frontendDir,
        path.resolve(repoRoot, "packages", "api-contracts"),
        path.resolve(repoRoot, "node_modules")
      ],
      deny: [
        ".env",
        ".env.*",
        "*.{crt,pem}",
        "**/config/**",
        "**/var/**",
        "**/*project*.json"
      ]
    }
  }
});
