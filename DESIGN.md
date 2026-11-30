# Design

Visual rules for the dashboard UI (`src/agent_dashboard/static/style.css`
and the Jinja templates).

## Palette: Crisp Technical Daylight (prototype variant C)

Every dashboard page (the fleet view and the Attempt History, Attempt Log
and Attempt Progress pages) uses the **Crisp Technical Daylight**
instrument palette of prototype variant C ("Ops Mission Control
Cockpit"): a cool grey surface, white cards with square corners and mono
uppercase panel bars.

Base tokens on `:root`:

- `--bg: #e5e7eb`, `--card: #ffffff`, `--surface-2: #f3f4f6`,
  `--hover: #f0f9ff`
- `--ink: #111827`, `--muted: #4b5563`, `--line: #cbd5e1`
- `--accent: #0284c7`, `--accent-soft: #38bdf8`, `--link: #0369a1`,
  `--on-accent: #ffffff` (text on a filled badge)
- `--shadow: rgba(17, 24, 39, 0.12)`: drawer and tooltip shadows.
- `--radius: 2px`: every card, panel, button, input and bar. Only pills
  (`.pill`, `.stale-tag`, chips) stay fully rounded.
- `--font-sans`: system geometric sans stack for labels
  (`system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial,
  sans-serif`; no web-font fetch, the dashboard is loopback-only per
  ADR 0001).
- `--font-mono`: system monospace stack for figures and instrument
  labels (`ui-monospace, "SF Mono", "Cascadia Mono", Menlo, Consolas,
  "Liberation Mono", monospace`) with `font-variant-numeric:
  tabular-nums` on figures (budget, context, turns, cache, counts), chart
  axis and segment labels, and paging counts.

Semantic tokens (every text pair meets WCAG AA, 4.5:1 or better):

- Reach pills: live `var(--ok-ink) #166534` on `var(--ok-bg) #dcfce7`
  (6.49:1), stale `var(--warn-ink) #9a3412` on `var(--warn-bg) #ffedd5`
  (6.38:1), unreachable `var(--danger-ink) #991b1b` on
  `var(--danger-bg) #fee2e2` (6.80:1), not running `var(--off-ink)
  #374151` on `var(--off-bg) #e5e7eb` (8.33:1), unsupported
  `var(--info-ink) #075985` on `var(--info-bg) #e0f2fe` (6.59:1).
  `--danger-line: #fca5a5` borders danger surfaces.
- Muted text: `#4b5563` on card 7.56:1, on `--surface-2` 6.87:1, on
  `--bg` 6.10:1. Links: `#0369a1` on card 5.93:1, on `--info-bg` 5.17:1.
- ADR 0004 outcome series: `--oc-complete #15803d`, `--oc-incomplete
  #b45309`, `--oc-handoff #0369a1`, `--oc-infra #dc2626`,
  `--oc-nochanges #6b7280`, `--oc-other #7c3aed`; on white they read
  5.02/5.02/5.93/4.83/4.83/5.70:1, and white segment labels on the same
  fills read the same ratios. **Deliberate deviation from the prototype:**
  its `#16a34a`, `#d97706` and `#0284c7` read only 3.30/3.19/4.10:1, so
  these three use the next darker step of the same hue. Token chart
  categories reuse these fills (`tok-input` handoff, `tok-cache-read`
  complete, `tok-cache-creation` incomplete, `tok-output` other). Chart
  series keep their distinct shapes/patterns alongside colour (ADR 0004).
- Attention-rank stripes (`--vc-stripe-*`, non-text, beside the Reach pill
  and headline): alert `#dc2626`, warning `#b45309`, working `#15803d`,
  idle `#cbd5e1`, offline `#374151`.
- A filled ON badge uses `--link` (5.93:1 with `--on-accent`), not
  `--accent` (4.10:1). `var(--accent)` is never body text, only borders,
  fills and focus rings.

## Contract Status Snapshot figures

A contract instance's drawer shows every Figure with its unit and its
Figure Basis. Values render with their unit (`1,834,221 tokens`,
`$3.41`, `1,325 s`, `118`, `86%` for `tokens`, `usd`, `seconds`,
`count`, `ratio`); an unknown unit renders `unknown`.

Each known basis carries a marker in `.basis` beside the figure:
`measured`, `estimated`, `configured`, `assumed`. An `unavailable`
figure renders `unknown` (`.figure-unknown`: muted with a dotted
underline); a `not_applicable` figure renders `not applicable`
(`.figure-na`: muted, no underline), visually distinct from `unknown`.
An unknown basis renders `unknown` too. The token count the backend
enforces carries an `enforced` tag (`.enforced-tag`); `native.*` names
and events carry a `native` tag (`.native-tag`).

In the cockpit's 04 Current attempt module, token figures omit the unit
word (`3,931,510 measured`): the module keeps Budget used (with its bar),
Raw tokens, the soft-threshold rows, Turns, the main-only Cache hit rate,
the enforced limits, Phase and the timestamps, plus a Main context block
and a Spend by origin table. The rows the new elements duplicate are gone:
the old Main context row, Effective tokens, the Hard ceiling and `cost_usd`
limit rows when the Spend table's Limit row shows them, the continuation
tail on Turns, the Auto-compact threshold row (moved into the Main context
block when reported) and Compactions (under Other figures when reported).
The Main context cell and block compare `context_used` with the compared
threshold (the Usable Threshold, else the native auto-compact threshold):
the bar fills against it, danger colour at 95% or more, hatched while the
figure is a local estimate; a `↻N` chip shows continuations above 0 and the
basis line shows the reason shortened (complete in a tooltip). The cockpit
block scales 0 to the Handoff Threshold (else the Model Context Window,
always a number never a scale), with a danger tick at the compared
threshold and a grey tick at the peak, and facts for Usable Threshold
(with "N left"), Handoff Threshold, auto-compact threshold (when
reported), Model Context Window, Peak, Handoffs (`not applicable` when
absent) and Sub-agents (`unknown` when absent). The Spend table lists
`main`, `subagent`, `handoff`, then unknown origins by raw name, with
bucket totals summed from the usable cells and Effective/Cost from the
budget totals; the Limit row carries the enforced tag and both
percentages. An `estimated` origin is hatched and tagged "≤ upper bound"
with the reason in a tooltip; `unavailable` cells read "unknown — not
recorded" and never zero, and without `by_origin` the module says the
backend reports no per-origin spend while Tokens by category stays.

## One view, one source

Every instance renders the same views from the contract data: the
rail item with its budget bar, the fleet matrix row with its Budget, Main
context, Turns and Cache hit rate cells, the cockpit's six numbered
modules in their columns (04 with the same Main context block and Spend
by origin table), and the Activity widget's Now / Last call panes
(ADR 0017, rendering now from the contract path only per ADR 0019).
When the selected complete call carries no parseable call timestamp, the
Last call pane shows the "Last call time is unknown" note; this holds for
both the 1.2 manifest action path and the 1.0/1.1 event fallback, which
keep their own Last-call selection.
Figures the snapshot does not report render as `unknown` /
`not applicable` with the same fallback lines. Direct contract-view tests
pin the views; adding, removing or renaming a view element means updating
them.

The rail's Last item and the matrix Last column show a
Halt only while it is current: the instance is stopped, or the Halt's `at` is
at or after `identity.process_started_at` (the same check as the Status
headline and the attention rank). A Halt from an earlier process stays visible
only as history in the drawer's Last halt section.

## Contract Attempt timeline

The contract Attempt page renders one merged timeline: Contract Events plus tool-call / model-output artifact actions
ordered by time (events before actions at a tie, undated rows last in source
order), server-paged at 200 rows with the shared level, event and text
filters. Rows render under `#/Time/Level/Kind/Detail`: event rows carry
their level badge (plain text for unknown levels) and action rows carry an
`INFO` badge, matching the level filter's action-is-`INFO` semantics. Each action row shows the tool, conversation and origin tags when
supplied, and an "open" action; call and result open together in slots under
the row. Exact `call_id` pairs carry no pairing note; heuristic fallback
pairs (`paired by order`) do. The archive manifest sits below the timeline
in a closed `<details>` section listing only the files no action refers to,
with a complete-manifest download link. Every artifact preview is verified
per slot against its manifest `sha256` with a 256 KiB cap naming the true
size; one slot failure renders inline in that slot and leaves the sibling
intact.

## Instrument chrome (prototype variant C)

- **Top bar**: white, `border-top: 3px solid var(--accent)`, mono. Three
  cells: a square status LED plus the canonical title `Agent fleet
  dashboard` (uppercase by CSS); the fleet subtitle or the breadcrumb
  trail; chips with **real values only** (`Stream <poll>s`, `Control
  on/off`) followed by the page's `topbar_actions` (on-demand note,
  Refresh). Never prototype host/schema chips.
- **Panel bar**: the title strip of every panel (fleet overview summary,
  rail head, Operations matrix bar, cockpit modules) is mono, 0.72rem,
  bold, uppercase with 0.04em tracking, on `--surface-2` with a bottom
  `--line` border.
- **Fleet Matrix**: four KPI tiles (cards with a 4px left edge, square
  LED, ON/OFF badge, large mono count and a `filter: …` hint) above the
  table; the matrix sits in one scroll box opened by the
  `Operations matrix // <filter summary>` bar.
- **Fleet units rail**: a flat list with row separators and a 3px rank
  stripe; boxed rank tag (`R3`, `OFF`), name, Reach pill, mono repository
  and attempt, mini budget bar, one-line headline. Offline units sit in a
  collapsible group. The selected unit is `--info-bg` with an accent
  stripe. Under the rail head the four Fleet Matrix filters repeat as one
  row of scaled-down chips (mono label, count, LED; no badge or hint) that
  share the matrix filter state; the selected unit stays listed whatever
  the filters say.
- **Instance cockpit**: the drawer has no chrome of its own. A header card
  (4px accent left edge) carries back button, kicker, name, Reach pill,
  status headline box, Logs/Live links and close. Below it three columns
  of numbered module cards (`.vc-module` + `.vc-module-bar`):
  01 Control console, 02 Identity & last attempt; 03 Activity,
  04 Current attempt; 05 Attempt statistics, 06 Recent events. Every
  module is collapsible: the card is a `<details>` whose bar is a
  `<summary>` carrying the module title as a heading, every bar draws the
  same disclosure arrow, and the collapsed/expanded state is remembered
  per module (a stable `data-persist` key per logical module, shared
  across units, paths and reloads) and re-applied before paint on every
  live refresh. Above
  1360px the three columns sit side by side; with two tracks
  (1050–1360px) the telemetry column spans both rows on the right while
  the history column sits directly under the control column on the left
  (rows `auto 1fr`, so 05 starts right under 02); below 1050px the
  cockpit is one column in module order 01 to 06.
- **Cockpit bar summaries**: every numbered module bar carries a live
  one-line summary next to its title (shared `.vc-module-sum` style:
  muted, single line, ellipsised when it does not fit; Activity's
  `activity-sum` is the same style under its old name). The summary shows
  **only while its module is collapsed** — a CSS-only rule hides it in an
  open module (`details.vc-module[open] > summary.vc-module-bar
  .vc-module-sum { display: none }`, no JS). This intentionally changes
  Activity's old always-visible behaviour: an open cockpit repeats nothing
  its bodies already show, and a collapsed cockpit still shows what
  matters. Hidden spans keep updating while hidden (Activity excepted —
  see below), so expanding shows fresh text; a live update never opens
  or closes a module. Text comes
  from framework-free view models (`cockpit_summaries`), never from
  templates, so the legacy and contract paths render the same summary for
  the same state. Unknown, stale, unavailable and genuinely-empty states
  are spelled out in words (never colour-only, never an old value shown
  as current); async slots read `loading` until their first response.
  - 01 Control console: `Controls unavailable: <reason>` when unavailable,
    else the commands timeline wording (`0 commands` when empty, e.g. `3
    commands · latest #12 Stop (acknowledged)`), with `stale` appended
    when the telemetry marks it so.
  - 02 Identity & last attempt: `needs operator · ` first when set, then
    `<instance-state> · <intake> · last #<issue> <outcome>`; `last none`
    only when known absent, `unknown` for missing parts, `(stale)` on
    stale parts.
  - 03 Activity: the in-progress wording (`Bash running 12s`, `model
    working · 40s · last: Read`) with the `unavailable` fallback; known
    idle reads `no attempt in progress`.
  - 04 Current attempt: `#<issue> · budget <pct> · ctx <pct>` with `soft
    crossed`, `hot`, `estimated`, `stale` in words where applicable;
    `unknown` for unknown inputs, `none` only for a known-absent attempt.
  - 05 Attempt statistics: `<range> · <N> attempts` plus nonzero outcome
    counts in the body's stable order/labels, with `unreadable`/`capped
    at <cap>` qualifications; `0 attempts` is valid only for a
    successfully-read empty range, otherwise `unavailable: <reason>`.
  - 06 Recent events: `<HH:MM> <level> <name> #<issue>` for the newest
    displayed event (`#<issue>` only when the event names one — the
    legacy path's events carry no issue number, so its summary never
    shows one); missing fields read `unknown`, a known-empty list
    reads `no recent events`, stale appends `stale`.
  - Unsupported-schema variant: every module (01 Current attempt, 02
    Control, 03 Recent events) reads `unavailable: unsupported schema
    v<N>`.
  - Ids follow `<module-id>-sum` per instance (`control-<slug>-sum`,
    `identity-<slug>-sum`, `activity-<slug>-sum`, `current-<slug>-sum`,
    `stats-<slug>-sum`, `events-<slug>-sum`); the slug is the
    percent-encoded instance name, so two instances never share an id.
    Identity/current-attempt/events render server-side with the drawer's
    `sse:fleet` refresh; control travels out of band from the
    body/commands responses; statistics travel out of band from the
    `/stats` response (the drawer bar carries `hx-preserve`, the OOB node
    does not, so htmx never mistakes the swap for a preserved node);
    Activity travels out of band from the `/activity` refresh. No extra
    polling and no new container exec calls; scroll follows the shared
    scroll keeper (a refresh never moves a set scroll position except for
    the documented browser clamp when content shrinks). One deliberate
    exception: the Activity widget only refreshes while its module is
    open and the tab is visible (the long-standing guard that keeps a
    hidden widget from running Attempt-log execs), so a collapsed
    Activity's summary holds its last value instead of polling — opening
    the module resumes live updates.
- **Activity Now pane**: its left edge and pulse name what is running —
  accent for a tool call, purple for the model (only inside a model
  execution window: after `model_execution_started`, before
  `model_execution_finished`), blue (`--info-ink`) for the agent's own
  step outside it (setup, final check, push…: the latest event's name in
  words plus its detail), grey before any event.

## Theme: light only (for now)

We are currently experimenting with **light themes only**. The earlier
`prefers-color-scheme: dark` override was removed: it was hard to read and
drifted from the light prototype the UI follows.

Until we deliberately revisit dark mode:

- Every colour is a token (custom property) on `:root` in `style.css`;
  rules use `var(--…)`, never a literal colour.
- The page declares `color-scheme: light` (on `:root` and as a
  `<meta name="color-scheme">` in `base.html`), so the browser keeps form
  controls and scrollbars light.
- Palette changes are tuned and checked against the light background only.
- Chrome (top bar, cockpit modules, tooltip) stays light; hierarchy comes
  from borders, the `--surface-2` panel bars and shadows.
- Text meets WCAG AA contrast against its surface, and no status or chart
  series relies on colour alone (see
  [ADR 0004](docs/adr/0004-history-charts-inline-svg.md)).

If dark mode comes back, it is a separate design pass that redefines the
`:root` tokens, not a set of per-selector overrides.

## Live refresh never moves a scroll position the user set

The main page updates live: the `fleet` SSE event re-renders the fleet
table, the drawer refreshes on `sse:fleet`, and the Activity widget
reloads on every poll cycle. Each of these swaps replaces markup the
user may have scrolled, so every scroll container inside a
live-refreshed region that should hold still opts into the shared
scroll keeper (`src/agent_dashboard/static/scroll-keep.js`, loaded on
the main page):

- Add `data-scroll-key="<stable-key>"` to the scroll container. The
  key is stable per view (the drawer uses `drawer`, the Activity body
  uses `activity-body`); the container keeps the attribute across
  fragments, including the gone fragment. When a pane shows
  ever-changing content, key it per item instead (the Activity
  call/response panes use `activity-now-<file>` and
  `activity-last-call-<file>` / `activity-last-response-<file>`): the
  pane then holds still while it shows the same call and starts at the
  top when a new call replaces it, because the old key is simply absent
  after the swap.
- The keeper captures the container's horizontal and vertical scroll
  position before the swap and reapplies it to the container with the
  same key afterwards. The browser clamps an out-of-range value to the
  new content, so a shorter list settles at its end.
- The page itself is kept too: the Fleet Matrix and the cockpit
  scroll with the window, and a swap can briefly shorten the page
  (the fresh fleet HTML carries the default filter set until
  `fleet.js` reapplies the active one), which clamps the window
  towards the top. The keeper records the window position with the
  keyed boxes and restores everything in a microtask, after every
  other `htmx:afterSwap` listener has rebuilt the page.
- Positions live in page memory only. A full page reload starts every
  view at its initial position; nothing is written to browser storage
  (`localStorage`/`sessionStorage`).
- A key whose container is absent after the swap is simply skipped,
  with no console errors.

Do not add per-widget save/restore code around a live swap: put the
stable key on the container and let the shared keeper handle it.

## An in-progress form inside a live region is never re-rendered mid-typing

An in-progress form inside a live-refreshed region gets a stable ID and
`hx-preserve`. Its own parts refresh through a filtered `sse:fleet`
trigger that holds while a confirmation is open or focus is inside it.
Never re-render a form the operator is typing into.
