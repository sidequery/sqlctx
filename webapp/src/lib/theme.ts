export type Theme = "light" | "dark";

export type ThemeTokens = Partial<{
  background: string;
  surface: string;
  surfaceSoft: string;
  ink: string;
  muted: string;
  faint: string;
  line: string;
  action: string;
  actionSoft: string;
  chartPrimary: string;
  chartPrimarySoft: string;
  chartPrimarySelected: string;
  danger: string;
  dangerSoft: string;
  success: string;
  successSoft: string;
  viz1: string;
  viz2: string;
  viz3: string;
  viz4: string;
  viz5: string;
  viz6: string;
  viz7: string;
}>;

const TOKEN_PROPERTIES: Record<keyof ThemeTokens, `--${string}`> = {
  background: "--bg",
  surface: "--surface",
  surfaceSoft: "--surface-soft",
  ink: "--ink",
  muted: "--muted",
  faint: "--faint",
  line: "--line",
  action: "--accent",
  actionSoft: "--accent-soft",
  chartPrimary: "--chart-primary",
  chartPrimarySoft: "--chart-primary-soft",
  chartPrimarySelected: "--chart-primary-selected",
  danger: "--danger",
  dangerSoft: "--danger-soft",
  success: "--success",
  successSoft: "--success-soft",
  viz1: "--viz-1",
  viz2: "--viz-2",
  viz3: "--viz-3",
  viz4: "--viz-4",
  viz5: "--viz-5",
  viz6: "--viz-6",
  viz7: "--viz-7",
};

const KEY = "sqlctx-theme";

export function getTheme(): Theme {
  try {
    const stored = typeof localStorage !== "undefined" ? localStorage.getItem(KEY) : null;
    if (stored === "light" || stored === "dark") return stored;
  } catch {
    // Sandboxed iframes or privacy modes may throw SecurityError on localStorage access.
  }
  return typeof window !== "undefined" && window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function applyTheme(theme: Theme): void {
  document.documentElement.dataset.theme = theme;
}

/** Set the initial theme before first paint to avoid a flash. */
export function initTheme(): void {
  applyTheme(getTheme());
}

export function toggleTheme(): Theme {
  // The applied theme is authoritative when persistence is unavailable.
  const current = document.documentElement.dataset.theme ?? getTheme();
  const next: Theme = current === "dark" ? "light" : "dark";
  try {
    if (typeof localStorage !== "undefined") localStorage.setItem(KEY, next);
  } catch {
    // Ignore storage failures when persistence is unavailable.
  }
  applyTheme(next);
  return next;
}

/** Override semantic UI tokens on the document or on a scoped component container. */
export function applyThemeTokens(tokens: ThemeTokens, target: HTMLElement = document.documentElement): void {
  for (const [name, value] of Object.entries(tokens) as [keyof ThemeTokens, string | undefined][]) {
    if (value) target.style.setProperty(TOKEN_PROPERTIES[name], value);
    else target.style.removeProperty(TOKEN_PROPERTIES[name]);
  }
}
