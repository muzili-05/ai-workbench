/// <reference types="vite/client" />

declare const __WORKBENCH_PUBLIC_CONFIG__: {
  readonly title: string;
  readonly apiBaseUrl: string;
};

declare module "*.vue" {
  import type { DefineComponent } from "vue";
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>;
  export default component;
}
