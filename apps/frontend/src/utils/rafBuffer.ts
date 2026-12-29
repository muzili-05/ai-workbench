export interface RafDeltaBuffer {
  push(chunk: string): void;
  flush(): void;
  cancel(): void;
}

/**
 * Coalesces high-frequency SSE token deltas into animation-frame batches so
 * reactive Vue DOM updates stay smooth without dropping characters.
 */
export function createRafDeltaBuffer(onFlush: (combined: string) => void): RafDeltaBuffer {
  let pending = "";
  let frameHandle: number | null = null;
  let timerHandle: ReturnType<typeof setTimeout> | null = null;

  const hasRaf =
    typeof globalThis.requestAnimationFrame === "function" &&
    typeof globalThis.cancelAnimationFrame === "function";

  function flush(): void {
    if (frameHandle !== null && hasRaf) {
      globalThis.cancelAnimationFrame(frameHandle);
      frameHandle = null;
    }
    if (timerHandle !== null) {
      clearTimeout(timerHandle);
      timerHandle = null;
    }
    if (pending.length === 0) {
      return;
    }
    const batch = pending;
    pending = "";
    onFlush(batch);
  }

  function push(chunk: string): void {
    if (!chunk) {
      return;
    }
    pending += chunk;
    if (frameHandle !== null || timerHandle !== null) {
      return;
    }
    if (hasRaf) {
      frameHandle = globalThis.requestAnimationFrame(() => {
        frameHandle = null;
        flush();
      });
    } else {
      timerHandle = setTimeout(() => {
        timerHandle = null;
        flush();
      }, 16);
    }
  }

  function cancel(): void {
    if (frameHandle !== null && hasRaf) {
      globalThis.cancelAnimationFrame(frameHandle);
      frameHandle = null;
    }
    if (timerHandle !== null) {
      clearTimeout(timerHandle);
      timerHandle = null;
    }
    pending = "";
  }

  return { push, flush, cancel };
}
