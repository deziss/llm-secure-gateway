# Design system: Departures Board

The admin UI (`frontend/`) reads like a station departures board: every model is a row, its status
is a split-flap word, the worst rows sit at the top. Operators scan it the way travellers scan for
their train. Mode: **Operate** — scanability, consistency and the real usage scene win over
expression. Product context lives in `PRODUCT.md`.

Source of truth for every value below: `frontend/src/styles/app.css` (CSS variables + Tailwind 4
`@theme`). Change tokens there, never inline.

## Colour

| Token (Tailwind name) | Light | Dark | Use |
|---|---|---|---|
| `base` | `#f4f3ef` | `#16181b` | page background |
| `raised` | `#ffffff` | `#1e2125` | panels, dialogs, tiles |
| `inset` | `#ecebe6` | `#24282d` | inputs, hover rows, skeletons |
| `rail` | `#e9e8e3` | `#111316` | sidebar |
| `cell` | `#e2e1dc` | `#0d0e10` | split-flap cells, bar tracks |
| `hairline` | `#d9d8d2` | `#2c3036` | 1px dividers |
| `ink` / `ink-muted` / `ink-faint` | `#16181b` / `#55585d` / `#6c6f74` | `#f2f1ec` / `#a3a5a8` / `#8b8e92` | text, three steps only |
| `accent` | `#ffc72c` | `#ffc72c` | signal yellow **fill**: primary button, selected nav/segment, bars |
| `accent-ink` | `#111214` | `#111214` | text and icons on `accent` |
| `accent-fg` | `#8a5a00` | `#ffc72c` | yellow-family **text/links** (contrast-safe on paper) |
| `ok` / `warn` / `down` (+`-soft`) | `#1f7a4f` / `#9a5b00` / `#c93a22` | `#2fb177` / `#f0a202` / `#e0452b` | health only |

Rules: yellow means "selected or act here", never decoration. Status colour is reserved for health
and always paired with a word and a shape (`StatusBadge`: dot = ok, diamond = warn, square = down).
No gradients, no violet, no colour-only meaning.

## Type

- Text: **Atkinson Hyperlegible Next** (variable, self-hosted via `@fontsource-variable`).
- Readouts: **Atkinson Hyperlegible Mono** through `.readout` (tabular numerals). Every number, ID,
  key prefix, model and server name is a readout. Mono is never used for prose.
- `.sign`: caption size, 600 weight, uppercase, 0.08em tracking — table heads, tile labels, panel
  signs. Never as an eyebrow above a heading.
- Scale: `text-micro`, `text-caption`, `text-sm` (body), `text-base` (panel titles), `text-2xl`
  (one `h1` per page), KPI readouts `1.625rem`.

## Shape and space

- Radius: `rounded-control` 4px (buttons, inputs, badges), `rounded-panel` 2px (panels, tiles,
  dialogs). Boards are squared off on purpose.
- Panels have no border and no shadow: `raised` on `base` is the separation. Dialogs add a hairline
  and a shadow because they float.
- Page rhythm `space-y-4`; panel padding `px-4 py-3` headers, `px-5` bodies; grids `gap-4`
  (KPI tiles `gap-2`).
- Grid children carry `min-w-0` and explicit `grid-cols-1` so charts and tables never push the
  page wider than a 390px phone.

## Signature components

- **Flap** (`components/ui/flap.tsx`): split-flap status cells (DOWN / SLOW / ERR / OK / IDLE /
  RETRY). Flips once when the word changes; static under reduced motion.
- **KPI tile** (`features/dashboard/kpi-band.tsx`): `.sign` label, `.readout` value with a muted
  unit, one-line context; a 4px top rule turns amber (warn) or red (down) with state.
- **Fleet board** (`features/dashboard/fleet-board.tsx`): rows sorted worst first; tabs All /
  Attention / Serving / Idle / Docker / Kubernetes with counts (empty platform tabs hidden).
- **Needs attention** strip: only rendered when something needs action.

## Shared kit (`frontend/src/components/ui/`)

`Page`, `PageHeader`, `EmptyState`, `Badge`, `Stat` (page.tsx) · `Panel`, `PanelHeader` ·
`DataTable` + `Pager` (sort, filter, paging; the only table) · `Dialog` (the only modal) ·
`useConfirm` (the only confirm; `danger: true` for deletes/revokes) · `Field`, `Select`, `Textarea`,
`Switch`, `Checkbox`, `Input` · `Button` (primary / secondary / ghost / danger) · `Tabs` (URL-driven
via route search) · `Segmented` · `CopyButton` · `Skeleton` · `StatusBadge` · `Flap`.
Charts: `components/chart/uplot-chart.tsx` (uPlot; rebuilds on theme change).

## Behaviour

- Every filter, tab and range lives in the URL (zod `validateSearch`), so views are shareable.
- Loading = skeletons shaped like the content; error = what failed + "Try again"; empty = what
  will appear and how to make it appear.
- Live data shows its age ("Updated 12:40:10", "Showing saved data · updates failing").
- Mutations toast the server's own error message (`useApiMutation`).
- Focus rings are always visible (`accent-fg`); targets ≥ 40px in nav and tables; reduced motion
  disables flips and transitions. Target: WCAG 2.2 AA.
- Themes: light, dark, system (stored in `localStorage.theme`, `.dark` on `<html>`).

## Constraints

- Offline / air-gapped: no CDN, no remote fonts, no external images.
- CSP `script-src 'self'`: no inline script, no `eval`; workers are bundled files.
- Copy: sentence case, plain words, specific numbers, no exclamation marks, no emoji.
