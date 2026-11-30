# `DESIGN.md` Visual Constitution Reference

When dispatching `mvai claude-ui --mode anchor`, ensure the generated root `DESIGN.md` locks down concrete, machine-enforceable constraints so Gemini can scale additional views without drifting into generic defaults:

## Required Sections in Project `DESIGN.md`

1. **Aesthetic Direction & Mood**: 2–3 sentences naming the concrete visual archetype (e.g., *Editorial Technical Swiss*, *Warm Tactile Studio*, *High-Density Precision Console*) and target audience.
2. **Color Tokens (Exact CSS Variables / Hex)**:
   - Surface hierarchy (`--bg-canvas`, `--bg-surface`, `--bg-elevated`, `--border-hairline`)
   - Ink hierarchy (`--ink-primary`, `--ink-secondary`, `--ink-muted`)
   - Single intentional accent + semantic status colors (`--accent`, `--ok`, `--warn`, `--danger`)
3. **Typography & Scale**:
   - Display, body, and monospace font stacks (never default unconfigured system/Inter boilerplate)
   - Explicit size/line-height/tracking tokens (`tabular-nums` mandatory on metrics/tables)
4. **Spatial Rhythm & Elevation**:
   - Spacing unit, container max-widths, border-radius tokens, and elevation rules (e.g., `1px` crisp borders over muddy blur shadows)
5. **Motion & Interaction Rules**:
   - Duration/easing tokens (`150ms cubic-bezier(...)`), focus-visible ring style, skeleton/empty/error states
6. **Explicit Anti-Slop Prohibitions (`DO NOT`)**:
   - Concrete bans tailored to the project (e.g., no purple-to-blue hero gradients, no gratuitous glassmorphism, no emoji bullet cards, no unaligned metric tiles)
