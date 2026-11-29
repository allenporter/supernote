---
trigger: glob
globs: "**/supernote/server/static/**"
description: UX design, visual restraint, and information architecture principles for the Supernote Cloud Web UI.
---

# Web UI Design & Information Architecture Principles

The Supernote Cloud Web UI is a **calm editorial workspace**, not a dense admin dashboard. Every new feature or refinement in `supernote/server/static/` must fit into a coherent information architecture rather than bolting controls onto the nearest bar.

## 1. Content First, Chrome Recedes
- **Minimize chrome stacks**: Keep navigation, context, and primary controls within a single calm header rather than stacking multiple horizontal bars above the workspace.
- **Protect mobile above-the-fold (`375×812`)**: Primary content must be visible immediately on load. Collapse filter sidebars and multi-control toolbars into compact chips, popovers, or drawers so navigation chrome never pushes content off-screen.

## 2. Earned Visual Weight (No Badge or Label Inflation)
- **Never repeat obvious context**: Every pill, badge, or hint must add non-redundant information. Omit tags that duplicate the container, filename, or sibling labels, as well as redundant affordance text on rows that are already obviously interactive.
- **Signal over noise**: Reserve badges and color accents for exceptions, warnings, or actionable counts. Omit neutral defaults and zero-value indicators unless their absence would mislead the user.

## 3. Clear Action Hierarchy (One Home per Action)
- **Resist flat toolbars**: Give each view a clear primary action. Group sibling creation flows under one consolidated menu (`+ New ▾`) and move infrequent utilities, exports, and housekeeping actions into overflow menus (`···`) or secondary regions.
- **Never duplicate triggers**: Every action belongs in one intentional place—avoid repeating the same control across a sidebar and toolbar, or pairing a header button with a redundant banner.

## 4. Intentional Information Architecture & Progressive Disclosure
- **Separate navigation from inspection**: Where screen width allows, keep structural navigation (such as tables of contents or filters) independent from reading or inspection panes rather than forcing mutual exclusion.
- **Honest labels & distinct signifiers**: Label triggers for everything they reveal, and ensure every top-level destination has a distinct, unambiguous icon.
- **Hide implementation details**: Keep internal identifiers (model IDs, hardware codes, database enums, raw ranking scores, raw config dumps) out of primary reading and browsing views. Expose technical or operator metadata progressively via info popovers, tooltips, or collapsed disclosure sections.

## 5. Calm Editorial Surfaces & Scannable Typography
- **Prefer restraint over heavy framing**: Use whitespace, subtle hairlines, and quiet accent indicators instead of card-in-card nesting, thick selection outlines, or multiple dividers inside a single item.
- **Let content breathe**: Give titles room to stay legible (prefer natural wrapping over harsh mid-word truncation) and avoid rendering duplicate headings in adjacent header and body regions.

## 6. Prioritize High-Traffic Flows
- Design defaults, spacing, and ergonomics around everyday reading, browsing, and searching first; keep batch maintenance and power-user diagnostics out of the daily path.
