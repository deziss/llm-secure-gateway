import { act, render, renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { PlaygroundKeyShare } from "@/features/playground/playground-key-share";
import {
  isPlaygroundKeySharingEnabled,
  PLAYGROUND_KEY_STORAGE,
  readPlaygroundKey,
  usePlaygroundApiKey,
  writePlaygroundKey,
} from "@/lib/playground-key";

function storageSnapshot() {
  return {
    key: sessionStorage.getItem(PLAYGROUND_KEY_STORAGE),
    off: sessionStorage.getItem(`${PLAYGROUND_KEY_STORAGE}:shared`),
  };
}

beforeEach(() => sessionStorage.clear());

describe("shared playground API key storage", () => {
  it("shares by default and stores the key under one playground-wide name", () => {
    expect(isPlaygroundKeySharingEnabled()).toBe(true);
    writePlaygroundKey("sk-gateway-one");
    expect(storageSnapshot()).toEqual({ key: "sk-gateway-one", off: null });
    expect(readPlaygroundKey()).toBe("sk-gateway-one");
  });

  it("migrates the older Compare-page key and then removes it", () => {
    sessionStorage.setItem("arenaApiKey", "sk-legacy");
    expect(readPlaygroundKey()).toBe("sk-legacy");
    expect(sessionStorage.getItem("arenaApiKey")).toBeNull();
    expect(sessionStorage.getItem(PLAYGROUND_KEY_STORAGE)).toBe("sk-legacy");
  });

  it("reads and writes nothing once the user turns sharing off", () => {
    writePlaygroundKey("sk-gateway-one");
    sessionStorage.setItem(`${PLAYGROUND_KEY_STORAGE}:shared`, "0");
    expect(isPlaygroundKeySharingEnabled()).toBe(false);
    expect(readPlaygroundKey()).toBe("");
    writePlaygroundKey("sk-should-not-stick");
    expect(sessionStorage.getItem(PLAYGROUND_KEY_STORAGE)).toBe("sk-gateway-one");
  });
});

describe("usePlaygroundApiKey across pages", () => {
  it("hydrates from the shared store and writes edits back to it", () => {
    writePlaygroundKey("sk-gateway-one");
    const { result } = renderHook(() => usePlaygroundApiKey());
    expect(result.current.apiKey).toBe("sk-gateway-one");
    expect(result.current.shared).toBe(true);

    act(() => result.current.setApiKey("sk-gateway-two"));
    expect(result.current.apiKey).toBe("sk-gateway-two");
    expect(sessionStorage.getItem(PLAYGROUND_KEY_STORAGE)).toBe("sk-gateway-two");
  });

  it("picks up a key another playground page saved (manual entry wins)", () => {
    const first = renderHook(() => usePlaygroundApiKey());
    const second = renderHook(() => usePlaygroundApiKey());

    act(() => first.result.current.setApiKey("sk-from-first"));
    expect(second.result.current.apiKey).toBe("");

    // SPA navigation / tab focus re-reads the store; a second page with an
    // unsaved field adopts the key, and a page that typed its own key keeps it
    // only until the shared value changes.
    act(() => second.result.current.syncPlaygroundKey());
    expect(second.result.current.apiKey).toBe("sk-from-first");

    act(() => second.result.current.setApiKey("sk-from-second"));
    expect(first.result.current.apiKey).toBe("sk-from-first");
    act(() => first.result.current.syncPlaygroundKey());
    expect(first.result.current.apiKey).toBe("sk-from-second");
  });

  it("turning sharing off forgets the stored key and stops updating it", () => {
    const { result } = renderHook(() => usePlaygroundApiKey());
    act(() => result.current.setApiKey("sk-gateway-one"));
    act(() => result.current.setPlaygroundKeySharing(false));

    expect(result.current.shared).toBe(false);
    expect(readPlaygroundKey()).toBe("");
    expect(storageSnapshot()).toEqual({ key: null, off: "0" });

    act(() => result.current.setApiKey("sk-typed-after-off"));
    expect(result.current.apiKey).toBe("sk-typed-after-off");
    expect(sessionStorage.getItem(PLAYGROUND_KEY_STORAGE)).toBeNull();
  });
});

describe("PlaygroundKeyShare", () => {
  it("toggles sharing through its checkbox", async () => {
    const user = userEvent.setup();
    const onSharingChange = vi.fn();
    render(<PlaygroundKeyShare shared onSharingChange={onSharingChange} />);

    const box = screen.getByRole("checkbox", { name: "Share this key across playground pages" });
    expect(box).toBeChecked();
    await user.click(box);
    expect(onSharingChange).toHaveBeenCalledWith(false);
    expect(screen.getByText(/prefills the other playground pages/)).toBeInTheDocument();
  });
});
