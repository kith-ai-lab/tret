/** Mapping from the theme Teams reports to what goes on `<html>`. Pure, so it can be
 *  tested without a DOM. */

export type HostTheme = 'light' | 'dark'

/** Teams names its themes `default` (light), `dark` and `contrast` (high contrast,
 *  shown dark). Anything else, or nothing, reads as light. */
export function hostTheme(theme: unknown): HostTheme {
  return theme === 'dark' || theme === 'contrast' ? 'dark' : 'light'
}

/** The `data-theme` and `data-brand` attributes `<html>` should carry, `null`
 *  meaning "no attribute". A light-only brand has no dark palette of its own (its
 *  layer pins the light tokens), so in a dark host the brand layer is dropped and
 *  tret's own dark palette shows; the brand comes back with a light host. */
export function themeAttributes(
  theme: unknown,
  brand: string,
  lightOnly: boolean,
): { theme: 'dark' | null; brand: string | null } {
  const dark = hostTheme(theme) === 'dark'
  return {
    theme: dark ? 'dark' : null,
    brand: brand && !(dark && lightOnly) ? brand : null,
  }
}

/** The start-up context read and the theme-change events race: if the host changes
 *  theme while the context call is still pending, that older context value must
 *  not overwrite the newer event. The context value counts only until an event has
 *  arrived. */
export function themeFollower(apply: (theme: string | undefined) => void) {
  let changed = false
  return {
    fromChange(theme: string | undefined): void {
      changed = true
      apply(theme)
    },
    fromContext(theme: string | undefined): void {
      if (!changed) apply(theme)
    },
  }
}
