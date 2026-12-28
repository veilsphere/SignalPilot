# SignalPilot Atlas — Unified Design System

## 1. Color Tokens & Themes
- Dark theme (default: #0d1620 / #111c29) and Light theme (#f1f5f8 / #ffffff) via html[data-theme].
- Strict fail-closed status semantics: Green (#22c55e) only for verified healthy states (never unknown/stale); Amber (#f59e0b/#eab308) for degraded/stale/medium/high; Red (#ef4444) for critical/kill-switch/rejected; Blue (#38bdf8) for info/Paper mode; Neutral for unknown (em-dash, never fabricated 0).

## 2. Typography, Spacing & Components
- Bundled Inter font (OFL) + tabular numerals; consistent spacing scale (.stack, .stack-lg, .card).
- Components: Accordion Sidebar + Mobile Drawer, Topbar, Operator Safety Strip (/partials/operator-safety), Summary Chips, Responsive Tables (.sp-responsive-table with data-label stacking), Risk Breakdown Drawer, Troubleshooting Diagnostic Cards (.ts-card), Toasts, and CSP-clean Confirmations.

## 3. RTL/LTR & BiDi
- fa and ar use dir=rtl with CSS Logical Properties (border-inline-start, padding-inline) and <bdi dir=ltr> around tickers, order IDs, numbers, and technical codes.
