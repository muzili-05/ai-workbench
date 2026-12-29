import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";
import { isFileServingAllowed, resolveConfig } from "vite";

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

  it("loads allowlisted public fields from an explicit demo config JSON file", () => {
    const tempDir = mkdtempSync(path.join(os.tmpdir(), "wb-public-cfg-"));
    try {
      const demoCfgPath = path.join(tempDir, "project.demo.json");
      writeFileSync(
        demoCfgPath,
        JSON.stringify({
          frontend: { title: "Demo Workbench", apiBaseUrl: "http://127.0.0.1:8011/" },
          llm: { apiKey: "sk-must-not-leak" }
        }),
        "utf-8"
      );
      const loaded = loadPublicFrontendConfigFromDisk(tempDir, demoCfgPath);
      expect(loaded).toEqual({
        title: "Demo Workbench",
        apiBaseUrl: "http://127.0.0.1:8011"
      });
      expect(JSON.stringify(loaded)).not.toContain("sk-must-not-leak");
    } finally {
      rmSync(tempDir, { recursive: true, force: true });
    }
  });

  it("forbids Vite dev server from serving project/user/demo JSON config files", async () => {
    const testDir = path.dirname(fileURLToPath(import.meta.url));
    const frontendDir = path.resolve(testDir, "..");
    const repoRoot = path.resolve(frontendDir, "..", "..");
    const resolved = await resolveConfig(
      { configFile: path.join(frontendDir, "vite.config.ts") },
      "serve"
    );

    expect(isFileServingAllowed(resolved, path.join(frontendDir, "src", "main.ts"))).toBe(true);
    expect(
      isFileServingAllowed(resolved, path.join(repoRoot, "packages", "api-contracts", "src", "index.ts"))
    ).toBe(true);
    expect(isFileServingAllowed(resolved, path.join(repoRoot, "config", "project.json"))).toBe(false);
    expect(isFileServingAllowed(resolved, path.join(repoRoot, "config", "user.project.json"))).toBe(false);
    expect(
      isFileServingAllowed(
        resolved,
        path.join(repoRoot, "apps", "backend", "var", "demo", "project.demo.json")
      )
    ).toBe(false);
  });
});
