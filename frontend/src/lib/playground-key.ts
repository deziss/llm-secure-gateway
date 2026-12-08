import { useCallback, useEffect, useState } from "react";

/**
 * One gateway API key shared by every playground page (API tester, Chat,
 * Embeddings, Compare). Enter it once and it is already there when you switch
 * playground pages; it stays until you type a different key or turn sharing off.
 *
 * Storage is `sessionStorage` on purpose: the key survives playground
 * navigation and reloads inside this browser tab, but a live token is never
 * left behind in long-lived `localStorage` once the tab closes.
 */
export const PLAYGROUND_KEY_STORAGE = "playgroundApiKey";

/** Written as "0" only when the user turns sharing off; absent means sharing on. */
const SHARED_FLAG = `${PLAYGROUND_KEY_STORAGE}:shared`;

/** Older builds stored the Compare page key under this name. */
const LEGACY_ARENA_KEY = "arenaApiKey";

export function isPlaygroundKeySharingEnabled(): boolean {
  try {
    return sessionStorage.getItem(SHARED_FLAG) !== "0";
  } catch {
    return false;
  }
}

export function readPlaygroundKey(): string {
  if (!isPlaygroundKeySharingEnabled()) return "";
  try {
    const stored = sessionStorage.getItem(PLAYGROUND_KEY_STORAGE);
    if (stored) return stored;
    // Carry over a key saved by an older Compare page.
    const legacy = sessionStorage.getItem(LEGACY_ARENA_KEY);
    if (legacy) {
      sessionStorage.setItem(PLAYGROUND_KEY_STORAGE, legacy);
      sessionStorage.removeItem(LEGACY_ARENA_KEY);
      return legacy;
    }
    return "";
  } catch {
    return "";
  }
}

/** Stores `key` as the value the other playground pages should start from. */
export function writePlaygroundKey(key: string) {
  if (!isPlaygroundKeySharingEnabled()) return;
  try {
    if (key) sessionStorage.setItem(PLAYGROUND_KEY_STORAGE, key);
    else sessionStorage.removeItem(PLAYGROUND_KEY_STORAGE);
    sessionStorage.removeItem(LEGACY_ARENA_KEY);
  } catch {
    /* private-mode storage failures are non-fatal */
  }
}

/**
 * Key state for one playground page: hydrates from the shared store, writes
 * every edit back, and re-reads the store when the page is shown again (pages
 * can stay mounted across playground navigation, so a mount-only read is not
 * enough).
 */
export function usePlaygroundApiKey() {
  const [shared, setShared] = useState(isPlaygroundKeySharingEnabled);
  const [apiKey, setApiKeyState] = useState(readPlaygroundKey);

  const setApiKey = useCallback((next: string) => {
    setApiKeyState(next);
    writePlaygroundKey(next);
  }, []);

  const syncPlaygroundKey = useCallback(() => {
    const enabled = isPlaygroundKeySharingEnabled();
    setShared(enabled);
    // With sharing off the page keeps whatever is in its own field.
    if (enabled) setApiKeyState(readPlaygroundKey());
  }, []);

  const setPlaygroundKeySharing = useCallback(
    (enabled: boolean) => {
      setShared(enabled);
      try {
        if (enabled) {
          sessionStorage.removeItem(SHARED_FLAG);
          sessionStorage.setItem(PLAYGROUND_KEY_STORAGE, apiKey);
        } else {
          sessionStorage.setItem(SHARED_FLAG, "0");
          sessionStorage.removeItem(PLAYGROUND_KEY_STORAGE);
          sessionStorage.removeItem(LEGACY_ARENA_KEY);
        }
      } catch {
        /* ignore */
      }
    },
    [apiKey],
  );

  useEffect(() => {
    syncPlaygroundKey();
    window.addEventListener("focus", syncPlaygroundKey);
    document.addEventListener("visibilitychange", syncPlaygroundKey);
    window.addEventListener("storage", syncPlaygroundKey);
    return () => {
      window.removeEventListener("focus", syncPlaygroundKey);
      window.removeEventListener("visibilitychange", syncPlaygroundKey);
      window.removeEventListener("storage", syncPlaygroundKey);
    };
  }, [syncPlaygroundKey]);

  return { apiKey, setApiKey, shared, setPlaygroundKeySharing, syncPlaygroundKey } as const;
}
