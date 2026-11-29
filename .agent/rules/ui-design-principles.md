---
trigger: glob
globs: "**/supernote/server/static/**"
description: UX design, visual restraint, and information architecture principles for the Supernote Cloud Web UI.
---

# Web UI Design & Information Architecture Principles

The Supernote Cloud Web UI is a **calm editorial notebook studio**—not a dense admin dashboard. Every addition or revision in `supernote/server/static/` must prioritize simplicity, clear hierarchy, and visual restraint over bolting controls onto existing bars.

## 1. Content First, Chrome Recedes (Chrome & Above-the-Fold Budget)
- **Eliminate stacked bars**: Avoid stacking separate breadcrumb bars, toolbars, and secondary control strips above primary content. Merge navigation context (e.g., `< Note` back link) cleanly into the single workspace header.
- **Mobile above-the-fold rule (`375×812`)**: Primary content (notebooks, pages, tasks, digests) must appear immediately above the fold. Never stack a full-height filter sidebar or 3-row toolbar above the main list on mobile—collapse secondary filters into a compact horizontal chip strip or popover.

## 2. Zero Badge & Pill Inflation
- **Never repeat obvious context**: Do not render a `NOTE` pill over a `.note` thumbnail, a `NOTE` badge next to a `.note` filename, duplicate category + type pills (`AI Summaries` + `AI Summary`), or redundant `Open →` / `Jump →` / `Viewing` labels on rows that are already obviously clickable.
- **Reserve badges for genuine signal**: Use pills/chips sparingly for high-signal exceptions or actionable counts (e.g., `High` priority, open lint warnings > 0, active processing/error state). Omit default/neutral states (`Medium` priority, `0` counts, `IDLE` alongside a status message that already says idle).

## 3. Clear Action Hierarchy (One Place for Every Action)
- **Consolidate toolbars**: Do not add another bordered button to a crowded header when a new feature lands. Group creation actions into a single primary `+ New ▾` menu and tuck secondary/rare utilities (`Recycle Bin`, `Diagnostics`, `Export .ics`, `Export .zip`, `Sign Out`) into an overflow `···` menu, footer link, or account menu.
- **Never duplicate CTAs**: Every action belongs in one intentional location—never place the same trigger in both a sidebar and a toolbar, or pair a header button with a redundant full-width banner doing the same thing.

## 4. Thoughtful Information Architecture
- **Separate navigation from inspection**: Where desktop width permits, keep structural navigation (such as a notebook's extracted-title Outline / Table of Contents) independent from content inspection (OCR Transcript / Summaries) so users can navigate and read simultaneously.
- **Honest labels & distinct signifiers**: Label triggers for everything they contain (e.g., `Outline & Notes` rather than `Transcript` when a mobile drawer holds Outline, Transcript, and Summaries). Every top-level navigation tab must use a distinct, unambiguous icon.

## 5. Never Leak Internal Implementation Details
- Keep raw model identifiers (`gemini-3.5-flash-lite`), device firmware codes (`N5`), database enums (`protected_prose`), raw vector similarity scores (`Match: 98%`), and raw config/JSON stubs (`providers: {...}`) out of primary reading and browsing views.
- Expose technical and operator metadata via **progressive disclosure** (an `i` info popover, tooltip, or collapsed `Advanced` disclosure section).

## 6. Calm Editorial Surfaces & Readable Typography
- **Prefer hairlines and subtle accents over heavy boxes**: Use borderless lists with clean hover states and subtle left-accent indicators (`border-l-2`) rather than card-in-card borders, thick `ring-2` outlines, or multiple horizontal dividers inside a single card.
- **Let titles breathe**: Use `line-clamp-2` and generous column widths (e.g., 4 columns on desktop) so notebook titles remain legible instead of truncating mid-word; strip duplicate Markdown H1 headings when the page header already renders the exact same title.
