export interface PublicRuntimeConfig {
  readonly title: string;
  readonly apiBaseUrl: string;
}

export function getPublicRuntimeConfig(): PublicRuntimeConfig {
  if (typeof __WORKBENCH_PUBLIC_CONFIG__ !== "undefined") {
    return __WORKBENCH_PUBLIC_CONFIG__;
  }
  return {
    title: "AI Workbench",
    apiBaseUrl: "http://127.0.0.1:8000"
  };
}
