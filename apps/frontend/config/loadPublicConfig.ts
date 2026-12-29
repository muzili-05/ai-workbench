import { existsSync, readFileSync } from "node:fs";
import path from "node:path";

export interface PublicFrontendConfig {
  readonly title: string;
  readonly apiBaseUrl: string;
}

const DEFAULT_PUBLIC_CONFIG: PublicFrontendConfig = {
  title: "AI Workbench",
  apiBaseUrl: "http://127.0.0.1:8000"
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Strictly allowlist ONLY safe public frontend fields (title, apiBaseUrl).
 * Backend secrets (llm.apiKey, databaseUrl, alertSources credentials, etc.) are never returned.
 */
export function extractAllowlistedFrontendConfig(
  baseJson: unknown,
  overrideJson?: unknown
): PublicFrontendConfig {
  let title = DEFAULT_PUBLIC_CONFIG.title;
  let apiBaseUrl = DEFAULT_PUBLIC_CONFIG.apiBaseUrl;

  for (const source of [baseJson, overrideJson]) {
    if (!isRecord(source)) {
      continue;
    }
    const frontendSection = source["frontend"];
    if (!isRecord(frontendSection)) {
      continue;
    }
    const rawTitle = frontendSection["title"];
    if (typeof rawTitle === "string" && rawTitle.trim().length > 0) {
      title = rawTitle.trim();
    }
    const rawApiBase = frontendSection["apiBaseUrl"];
    if (typeof rawApiBase === "string" && rawApiBase.trim().length > 0) {
      apiBaseUrl = validatePublicApiBaseUrl(rawApiBase.trim());
    }
  }

  return Object.freeze({ title, apiBaseUrl });
}

function validatePublicApiBaseUrl(rawUrl: string): string {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error("Invalid frontend.apiBaseUrl: value is not a valid URL.");
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error("Invalid frontend.apiBaseUrl: only http and https protocols are allowed.");
  }
  if (parsed.username || parsed.password) {
    throw new Error("Invalid frontend.apiBaseUrl: embedded credentials are forbidden.");
  }
  if (parsed.search || parsed.hash) {
    throw new Error("Invalid frontend.apiBaseUrl: query strings and fragments are forbidden.");
  }
  const cleanPath = parsed.pathname.replace(/\/+$/, "");
  return `${parsed.origin}${cleanPath}`;
}

export function loadPublicFrontendConfigFromDisk(
  repoRoot: string,
  explicitConfigPath?: string
): PublicFrontendConfig {
  if (explicitConfigPath && explicitConfigPath.trim().length > 0) {
    const resolved = path.resolve(explicitConfigPath.trim());
    if (!existsSync(resolved)) {
      throw new Error(`Configured frontend JSON file does not exist: ${resolved}`);
    }
    const explicitJson = JSON.parse(readFileSync(resolved, "utf-8")) as unknown;
    return extractAllowlistedFrontendConfig(explicitJson, null);
  }

  const configDir = path.resolve(repoRoot, "config");
  const primaryPath = path.join(configDir, "project.json");
  const templatePath = path.join(configDir, "project.template.json");
  const overridePath = path.join(configDir, "user.project.json");

  const basePath = existsSync(primaryPath) ? primaryPath : templatePath;
  let baseJson: unknown = null;
  if (existsSync(basePath)) {
    baseJson = JSON.parse(readFileSync(basePath, "utf-8")) as unknown;
  }

  let overrideJson: unknown = null;
  if (existsSync(overridePath)) {
    overrideJson = JSON.parse(readFileSync(overridePath, "utf-8")) as unknown;
  }

  return extractAllowlistedFrontendConfig(baseJson, overrideJson);
}
