type ResetHandler = () => void;

const resetHandlers = new Set<ResetHandler>();

/**
 * Registers a Pinia store reset callback invoked automatically on logout or 401 expiry
 * to guarantee zero cross-user in-memory state leakage.
 */
export function registerStoreReset(handler: ResetHandler): () => void {
  resetHandlers.add(handler);
  return () => {
    resetHandlers.delete(handler);
  };
}

export function resetAllStores(): void {
  for (const handler of resetHandlers) {
    try {
      handler();
    } catch {
      // Never block logout if one store reset throws
    }
  }
}

export function clearRegisteredStoreResets(): void {
  resetHandlers.clear();
}
