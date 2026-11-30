# `DESIGN.md` Visual Constitution Reference

When dispatching `mvai claude-ui --mode anchor`, ensure the generated root `DESIGN.md` pairs **machine-importable tokens** with **canonical exemplar file paths** so Gemini can scale additional views without visual drift:

## Required Deliverables in Anchor Phase

1. **Machine-Importable Token Sheet (`tokens.css` or `:root` CSS Variables)**:
   - Surface hierarchy (`--bg-canvas`, `--bg-surface`, `--bg-elevated`, `--border-hairline`)
   - Ink hierarchy (`--ink-primary`, `--ink-secondary`, `--ink-muted`) meeting WCAG AA (`>= 4.5:1`)
   - Single intentional brand accent + semantic status colors (`--accent`, `--ok`, `--warn`, `--danger`)
   - Integer typographic scale, spacing rhythm, border radii, and motion curves (`tabular-nums` mandatory on metrics/tables)
2. **Canonical Exemplar Registry (Exact File Paths)**:
   - Explicitly list the 1–2 flagship reference files Claude crafted (e.g., `src/components/HeroPanel.tsx`), which Gemini MUST read before scaling sibling pages.
3. **Breakpoints, Theme Polarity & Anti-Slop Prohibitions (`DO NOT`)**:
   - Target viewport breakpoints & container max-widths, light/dark polarity rules, and concrete bans (no generic purple-to-blue gradients, no muddy default blur shadows, no hardcoded off-palette hex literals outside `tokens.css`).
