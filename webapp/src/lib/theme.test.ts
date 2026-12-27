import { expect, test } from "bun:test";
import { applyTheme, toggleTheme } from "./theme";

test("theme toggles both ways with blocked storage", () => {
  const originals = ["localStorage", "document"].map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)] as const);
  try {
    Object.defineProperty(globalThis, "localStorage", {
      configurable: true,
      get() { throw new DOMException("Storage disabled", "SecurityError"); },
    });
    Object.defineProperty(globalThis, "document", { configurable: true, value: { documentElement: { dataset: {} } } });
    applyTheme("light");
    expect(toggleTheme()).toBe("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(toggleTheme()).toBe("light");
    expect(document.documentElement.dataset.theme).toBe("light");
  } finally {
    for (const [key, original] of originals) {
      if (original) Object.defineProperty(globalThis, key, original);
      else Reflect.deleteProperty(globalThis, key);
    }
  }
});
