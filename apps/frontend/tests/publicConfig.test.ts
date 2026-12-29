import path from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import {
  extractAllowlistedFrontendConfig,
  loadPublicFrontendConfigFromDisk
} from "../config/loadPublicConfig";

describe("Vite build-time public frontend config allowlist", () => {
  it("strips all backend secrets and keeps only title and apiBaseUrl", () => {
    const base = {
      frontend: {
        title: "AI Workbench",
        apiBaseUrl: "http://127.0.0.1:8000/",
        secretLeakAttempt: "MUST_NOT_PASS"
      },
      backend: {
        databaseUrl: "sqlite+aiosqlite:///./var/secret.db"
      },
      llm: {
        apiKey: "sk-live-secret-999"
      },
      domains: {
        aiops: {
          alertSources: [{ id: "prom", password: "prom-secret-password" }]
        }
      }
    };
    const override = {
      frontend: {
        title: "AIOps Workbench"
      },
      llm: {
        apiKey: "sk-override-secret"
      }
    };

    const result = extractAllowlistedFrontendConfig(base, override);
    expect(result).toEqual({
      title: "AIOps Workbench",
      apiBaseUrl: "http://127.0.0.1:8000"
    });
    expect(Object.keys(result).sort()).toEqual(["apiBaseUrl", "title"]);
    const serialized = JSON.stringify(result);
    expect(serialized).not.toContain("sk-live");
    expect(serialized).not.toContain("sk-override");
    expect(serialized).not.toContain("prom-secret");
    expect(serialized).not.toContain("MUST_NOT_PASS");
  });

  it("loads allowlisted public fields from repository template safely", () => {
    const testDir = path.dirname(fileURLToPath(import.meta.url));
    const repoRoot = path.resolve(testDir, "..", "..", "..");
    const loaded = loadPublicFrontendConfigFromDisk(repoRoot);
    expect(loaded.title.length).toBeGreaterThan(0);
    expect(loaded.apiBaseUrl).toMatch(/^https?:\/\//);
    expect(Object.keys(loaded).sort()).toEqual(["apiBaseUrl", "title"]);
  });
});
