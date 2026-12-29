import { defineStore } from "pinia";
import { ref } from "vue";

export type ToastKind = "info" | "success" | "warning" | "error";

export interface ToastItem {
  readonly id: number;
  readonly kind: ToastKind;
  readonly message: string;
}

export const useToastStore = defineStore("toast", () => {
  const items = ref<ToastItem[]>([]);
  let seq = 0;

  function dismiss(id: number): void {
    items.value = items.value.filter((item) => item.id !== id);
  }

  function push(message: string, kind: ToastKind = "info", durationMs = 4000): number {
    seq += 1;
    const id = seq;
    items.value = [...items.value.slice(-4), { id, kind, message }];
    if (durationMs > 0) {
      setTimeout(() => dismiss(id), durationMs);
    }
    return id;
  }

  function clear(): void {
    items.value = [];
  }

  return { items, push, dismiss, clear };
});
