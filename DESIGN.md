# DESIGN.md

Design reference for the completed-games tracker. Keep this current as patterns evolve.
Read this before touching any template, CSS, or JS.

---

## Theme

Three palettes, all defined in `frontend/static/css/theme.css`:

| Palette | Mode | Role |
|---------|------|------|
| **Nord** | light | Default light theme |
| **Catppuccin Latte** | light | Opt-in alternative |
| **Catppuccin Mocha** | dark | Default dark theme |

Two attributes drive them, and the split matters:

- `data-bs-theme` is only ever `light` or `dark` — it is Bootstrap's own
  attribute and Bootstrap does not understand any other value.
- `data-palette` is `nord` | `latte` | `mocha` and selects the palette.

So Latte is `data-bs-theme="light" data-palette="latte"`, and every existing
`html[data-bs-theme="light"] …` component rule keeps applying to both light
palettes without being duplicated. **Scope new light-mode rules to
`data-bs-theme`, not `data-palette`,** unless the rule is genuinely
palette-specific.

Palette-specific literals belong in the palette block as `--cgt-*` variables
(see `--cgt-btn-primary`, `--cgt-stat-stroke`) — never hardcoded into a
component rule, or the third palette silently inherits the wrong colour.

The boot script in `base.html` / `login.html` / `signup.html` resolves the
palette before first paint and migrates pre-Nord `light`/`dark` values stored
in `localStorage`. Absent a stored value, `prefers-color-scheme` picks Nord or
Mocha.

**Rule: no emoji in UI chrome.** Badge labels, headings, button text — plain text only.

### Tinted buttons and tabs (#207)

Coloured buttons (`btn-primary` / `-success` / `-danger` / `-warning`) and the
active match-review confidence tab are **tinted, not filled**: the accent mixed
into the card colour, normal `--ctp-text`, and the colour carried in the edge.

- **Mix into the card colour, never a grey surface.** The tint base is
  `--cgt-btn-tint-base`: `--ctp-mantle` (cards) in the light palettes,
  `--ctp-base` (page) in Mocha. Accent + grey is mud — it's what turned the old
  orange tab brown and red dusty rose.
- Strengths and edges are per palette, in the palette blocks of `theme.css`;
  the fills themselves are built once under "Buttons".

| | Latte | Nord | Mocha |
|---|---|---|---|
| Button tint / hover | 30% / 45% | 45% / 60% (primary 75% / 90%) | 45% / 60% |
| Button edge | accent 55% over the tint base | Save/Delete/warning: badge inks (`--cgt-*-ink`); primary: mauve 90% | accent 55% over the tint base |
| Active tab tint (`--cgt-conf-wash`) | 25% | 40% | 20% |
| Tab badge (`--cgt-conf-badge`) | ink 45% over the tab fill | 45% | 30% |
| Active settings-nav item (`--cgt-nav-tint`) | 30% | 55% | 55% |
| "Rarest earned" card (`--cgt-earn-tint` / `-edge`, green) | 14% / 45% | 30% / 45% | 5% / 90% |
| Form fields (`--bs-input-bg`) | `#eff1f5` (cards) | nord6 `#eceff4` | surface0 |
| Grey button (`btn-surface`) | surface0 fill, surface2 edge | surface0, surface2 | surface0, surface1 |

Confidence tabs are green / yellow / **red** for High / Medium / Low.

Latte has its own surfaces, remapped from its published greys so cards lift off
the page: page `#dce0e8` (published crust), cards and navbar `#eff1f5`
(published base), card border surface1 `#bcc0cc`. Platform badges wash at 26%
in both light palettes.

---

## Navigation & Page Layout

Navbar: **Home · Library · Completions · Tools** on the left; **gear (Settings) + user dropdown** on the right.

- **Home** (`/`) — landing page after login. Static widget grid (Home v1) reusing the
  tool-card + stat-row components: completions this year vs. goal (flamingo accent) with a
  12-month bar strip (`.cgt-month-bars`, single hue, tooltips carry exact counts), library
  platform breakdown (badge + count rows linking to the filtered library), recently
  completed list with cover thumbnails (rows deep-link to `/completions?detail=N`),
  needs-attention counts. **Three columns at most** (`.cgt-home-grid`, named areas): This
  year over Needs attention, then Library and Recently completed at full height; two
  columns below Bootstrap's lg, a stack below md. Four ~300px columns squeezed every list.
  Achievements are a **band across the full width** under the columns (`.cgt-home-ach`):
  one card per platform, side by side, never summed across platforms. Each card: the
  platform badge + noun as its title, its numbers (count / At 100% / Platinums for
  PlayStation; other trophy tiers in the count's tooltip) in three fixed columns
  (`.cgt-ach-stats`) so At 100% lines up between cards, and its own three latest unlocks
  beside them (under them when the card is narrow). No mixed unlock list: a weekend of
  Steam unlocks pushed every trophy off it. Widget pin/customize is restructure phase 3.

- **Tools** (`/tools`) — recurring operations as `.cgt-tool-card` cards: Steam sync, match
  review, hidden games, spreadsheet import, artwork. The yellow pending-matches badge lives on the Tools
  nav link. Anything the user *does* on a schedule belongs here.
- **Settings** (`/settings`) — gear icon. Grouped left nav (`.cgt-settings-nav`, NOT tabs):
  *Account* (Profile / Security / Appearance) + *Configuration* (Platforms, Integrations,
  Artwork). Artwork holds the whole local cache, self-contained: its stat row on top, boxed
  as a `.cgt-service-row` itself (bare text flush with a rounded box edge reads as
  misaligned), then three more rows (label + one status line left, control right): the
  on/off switch, What to save (Everything | Large files only, greyed out while off;
  both save on change), and Storage (Clear cache, as `.btn-ghost-danger` so it can't be read as a second
  toggle). Retry failed sits in the stats box beside the Failed count and only
  appears when that count is above zero. Controls in these rows never wrap
  (`text-nowrap flex-shrink-0`); the description wraps instead.
- **Tools vs Settings:** Tools is for things you *do to the library*: sync it, review
  matches, look up missing artwork. Upkeep on a setting (clearing a cache, retrying its
  failures) stays with that setting, even though it's a button. Nobody needs to see it
  every time they open Tools.
  Section switching is client-side with `?section=` URL persistence. The Integrations
  section shows `.cgt-service-row` rows (status + Configure) — configuration only; actions
  live on Tools. Per-service configure pages stay at `/integrations/steam` etc. and light
  up the gear in the navbar.
- Old URLs redirect: `/account[?tab=X]` → `/settings[?section=X]`, `/integrations` → `/tools`.
- Page headings: `<h4>` + small muted subtitle (see `/tools`, Import Review). Library and
  Completions deliberately have no heading — the nav underline is the page indicator.

---

## Catppuccin CSS Variables

These are the vars actually used in templates and CSS. All resolve in all three
palettes. The table lists Mocha and Latte; **Nord** supplies the same variable
names — nine accents are published Nord values and five (`maroon`, `flamingo`,
`rosewater`, `lavender`, `pink`) are mixes of two adjacent Nord colours, with
the ratio recorded inline in `theme.css` so they can be re-derived rather than
guessed at.

| Var | Mocha | Latte | Role |
|-----|-------|-------|------|
| `--ctp-base` | `#1e1e2e` | `#dce0e8` | Page background |
| `--ctp-mantle` | `#181825` | `#eff1f5` | Cards, navbar, sidebar / offcanvas bg |
| `--ctp-surface0` | `#313244` | `#ccd0da` | Card bg, input bg |
| `--ctp-surface1` | `#45475a` | `#bcc0cc` | Hover / raised surfaces, IGDB linked card bg |
| `--ctp-overlay0` | `#6c7086` | `#9ca0b0` | Placeholder text |
| `--ctp-overlay1` | `#7f849c` | `#8c8fa1` | Detail-pane meta labels (`dt`), light-mode outline-button borders |
| `--ctp-text` | `#cdd6f4` | `#4c4f69` | Body text |
| `--ctp-subtext` | `#a6adc8` | `#5c5f77` | Secondary / muted text |
| `--ctp-subtext0` | `#a6adc8` | `#6c6f85` | Unmatched platform badge, match-review side labels |
| `--ctp-subtext1` | `#bac2de` | `#5c5f77` | Detail-pane description text, match-result strip |
| `--ctp-mauve` | `#cba6f7` | `#8839ef` | Primary accent (buttons, active tabs, GIF badge) |
| `--ctp-lavender` | `#b4befe` | `#7287fd` | Hover on primary, range thumb hover |
| `--ctp-blue` | `#89b4fa` | `#1e66f5` | Steam platform badge |
| `--ctp-green` | `#a6e3a1` | `#40a02b` | Success / confirmed link (IGDB linked card border + checkmark, Xbox badge) |
| `--ctp-teal` | `#94e2d5` | `#179299` | Metacritic "Fair" score |
| `--ctp-sky` | `#89dceb` | `#04a5e5` | Apple platform badge |
| `--ctp-sapphire` | `#74c7ec` | `#209fb5` | PC platform badge |
| `--ctp-peach` | `#fab387` | `#fe640b` | Metacritic "Weak" score |
| `--ctp-yellow` | `#f9e2af` | `#df8e1d` | Metacritic "Mixed" score |
| `--ctp-red` | `#f38ba8` | `#d20f39` | Danger buttons, Nintendo badge, Metacritic "Bad" |
| `--ctp-crust` | `#11111b` | `#e6e9ef` | Darkest surface (Latte's is remapped, see above) |

---

## Platform Badge Colors

Platforms are stored in the `platforms` table. Each row has a `color` field (Catppuccin accent key)
that drives the badge CSS class. Use `release.platform_tag_class` for the CSS class and
`release.display_platform` for the label text — these properties handle linked/unlinked cases.

Usage: `<span class="tag-badge {{ release.platform_tag_class }}">{{ release.display_platform }}</span>`

CSS classes are `tag-platform-{accent}` where accent is any of the 14 Catppuccin accent names:

| Accent | Default group |
|--------|--------------|
| `red` | Nintendo (all: NES/SNES/N64/GameCube/Wii/Wii U/Switch/Switch 2/handhelds/add-ons) |
| `lavender` | PlayStation (all: PS1–5/PSP/Vita/PSVR/PSVR2) |
| `green` | Xbox (all), Android |
| `yellow` | None by default — `tag-platform-unknown` uses it for a platform string that matched nothing, so a platform given yellow reads like that warning |
| `peach` | Atari (all), 3DO, Evercade |
| `sapphire` | PC (Windows), Linux, DOS, Amiga |
| `sky` | Mac, iOS, Web browser |
| `teal` | Steam |
| `mauve` | TurboGrafx / NEC PC Engine family |
| `maroon` | Neo Geo family |
| `blue` | Sega (all: Genesis/Saturn/Dreamcast/Game Gear/Master System/Sega CD/32X/SG-1000; moved from yellow in #195), Meta Quest / Oculus VR headsets |
| `flamingo` | Arcade |
| `pink` | WonderSwan family |
| `rosewater` | Playdate |
| `other` | Unmatched string fallback (grey, uses `--ctp-subtext0`) |

The `platform_color` Jinja filter still exists for legacy uses — it now accepts either a
`Platform` model instance or a raw string, falling back to the string heuristic.

**Legacy semantic classes** (`tag-platform-steam`, `tag-platform-nintendo`, etc.) are kept for
unlinked entries using the string heuristic. New code should use the accent-key classes.

Other badge classes: `tag-renamed` (IGDB's colours, since IGDB supplied the new name; PSN review list, right after the IGDB chip, marks a
pending IGDB rename and holds PlayStation's name in a `.cgt-plat-pop` hover box; Auto-import
stays the right-most chip), `tag-dlc`, `tag-collection`, `tag-in-collection`, and `tag-service`: a copy
you have through a subscription, not owned (PS Plus gold, with the service's icon). Facts about
the copy are flags in the detail pane's badge row beside the platform chip, not rows in the
game's metadata grid.

---

## Component Patterns

### Tag badge
```html
<span class="tag-badge tag-platform-steam">Steam</span>
<span class="tag-badge tag-dlc">DLC</span>
<span class="tag-badge tag-game">Game</span>  <!-- Hidden games only, beside DLC -->
```

### Detail pane block (tinted section with heading)
```html
<div class="cgt-detail-block mb-3">
  <h6 class="cgt-detail-block__heading">Section title</h6>
  <!-- content -->
</div>
```

### Detail pane metadata grid (label: value rows)
```html
<dl class="cgt-detail-meta small mb-0">
  <dt>Released</dt>
  <dd>2016</dd>
</dl>
```

### Hero + logo overlay (top of detail pane)
```html
<div class="cgt-detail-hero">
  <img class="cgt-detail-hero__img" src="..." alt="" loading="lazy"
       data-fallback="..." onerror="cgtHeroFailed(this)">
  <img class="cgt-detail-hero__logo" src="..." alt="" loading="lazy"
       data-fallback="..." onerror="this.style.display='none'; cgtHeroBlockCheck(this);">
</div>
```
The hero has a gradient overlay (`cgt-detail-hero::after`) so the logo reads on any background.

### IGDB linked card (green confirmation, used in both modals)
```html
<div id="*-igdb-linked-card" class="d-none rounded p-2 mb-2"
     style="border-left:3px solid var(--ctp-green); background:var(--ctp-surface1);">
  <div class="d-flex align-items-center gap-2">
    <span style="color:var(--ctp-green); line-height:1;">&#10003;</span>
    <span id="*-igdb-linked-name" class="fw-medium small"></span>
    <span id="*-igdb-linked-id" class="text-secondary small ms-1"></span>
    <button type="button" class="btn btn-link btn-sm p-0 ms-auto text-secondary"
            onclick="clearXxxIgdbSelection()">Change</button>
  </div>
</div>
```
JS shows/hides via `card.classList.remove('d-none'); card.style.display='flex'` and reverse.

### IGDB tab section (Search | By ID)
Bootstrap `nav nav-tabs` — NOT pills, NOT custom buttons. Active tab has class `active`.
Tab panel has `class="border border-top-0 rounded-bottom p-2"`.
```html
<ul class="nav nav-tabs mb-0" style="font-size:.85rem;">
  <li class="nav-item">
    <button type="button" class="nav-link active px-3 py-1" id="*-tab-text"
            onclick="switchXxxIgdbTab('text')">Text</button>
  </li>
  <li class="nav-item">
    <button type="button" class="nav-link px-3 py-1" id="*-tab-id"
            onclick="switchXxxIgdbTab('id')">By ID</button>
  </li>
</ul>
<div class="border border-top-0 rounded-bottom p-2">
  <!-- panes -->
</div>
```

### Platform chips (from IGDB game selection)
Appear below the platform input after selecting an IGDB game.
Single platform → auto-fill the input, no chips.
Multiple → clickable `btn btn-sm btn-outline-secondary rounded-pill` chips.
Selected chip gets `btn-primary` / loses `btn-outline-secondary`.

### Tool card (Tools page)
```html
<div class="cgt-tool-card">
  <div class="cgt-tool-card__title">Steam sync <span class="badge bg-success">Connected</span></div>
  <div class="small text-secondary">Status line…</div>
  <div class="cgt-tool-card__actions">
    <button class="btn btn-primary btn-sm" hx-post="…" hx-swap="none" hx-disabled-elt="this">Sync</button>
    <a href="…" class="btn btn-surface btn-sm">Configure</a>
  </div>
</div>
```
Title strip is uppercase small-caps with badges inline; actions row pins to the card
bottom via `margin-top: auto`. Action buttons use `hx-swap="none"` — results arrive as
OOB toasts. Muted placeholder cards add `.cgt-tool-card--muted`.

The same tiles make up an integration's configure page (PSN: Account / Sync /
Review in a `.cgt-tool-grid`). Every card there has one anatomy — title strip,
eyecatcher (identity row or stat row), one `.cgt-tool-card__meta` line, one
sentence of body copy, one action — so the row reads as a set. The meta line is
a verb and a date ("Last synced Sep 14, 6:35 PM"), rendered by `.local-time
.local-time--short`; smaller and lighter than body so it reads as a stamp.
Diagnostics (the sync report) collapse below the row, never inside a card.

On Tools, account cards (`.cgt-tool-card--account`: Steam sync, PSN sync) each
start a row, stacked in the left column at every width. After Steam come the
tools for the whole library (match review, hidden games, artwork); after PSN,
things coming in (PSN review, spreadsheet import). Add a card to the row it
belongs to, never just in the next free spot.

### Tool-card stat row (big labeled numbers)
```html
<div class="cgt-tool-stats">
  <div class="cgt-tool-stat cgt-tool-stat--teal">
    <div class="cgt-tool-stat__value">9,945</div>
    <div class="cgt-tool-stat__label">Games</div>
  </div>
</div>
```
All body text in a tool card — blurbs, the account identity block, breakdown
rows — uses `.cgt-tool-card__body`, which declares the size in `rem`. Do not
reach for Bootstrap's `.small` inside a card: three separate opt-ins is how the
sizes drifted apart in the first place, and `.small` is `em`-based so it
compounds when nested.

A connected integration card drops its explanatory blurb — the identity block
and the counts say the state, and instructions for a job already done are
noise. Keep the copy in the disconnected branch only.

Values are the only colored text; labels stay muted ink (identity is never color-alone).
**Accent meanings are semantic — reuse them, don't invent new assignments:**

| Accent | Meaning |
|--------|---------|
| `teal` | Steam games |
| `peach` | DLC (matches `tag-dlc`) |
| `lavender` | totals |
| `yellow` | pending / needs attention |
| `green` | matched / certain |
| `blue` | new / informational |
| `pink` | needs manual input (confidence-coding roadmap item) |
| `maroon` | missing / gap |
| `--muted` modifier | zero / nothing to do |

Side-by-side triplets (teal/peach/lavender, green/blue/pink) are validated for
colorblind separation.

Values render in the palette's **published** accent, and carry a hairline
outline (`paint-order: stroke fill` + `-webkit-text-stroke` with
`--cgt-stat-stroke`) so pale accents keep a defined edge on light surfaces.
Light mode used to mix every accent 65% toward `--ctp-text`; that stripped an
average 42% of their saturation and did it unevenly (teal lost 29%, pink 55%),
which broke the very triplet separation above. **Don't reintroduce a
lightness/ink mix on stat values** — the stroke is what solves legibility, and
it leaves the hue intact. The tool grid uses `grid-auto-rows: 1fr` so all cards in
a row share the tallest card's height — uniform tiles are structural, not dependent on
text happening to wrap evenly.

### Settings left-nav item
```html
<div class="cgt-settings-nav__group">Configuration</div>
<a class="cgt-settings-nav__item" data-section="platforms" href="?section=platforms">Platforms</a>
```
`.active` gets mauve text + tinted bg + 2px left accent. Sections are `.settings-section`
divs toggled by JS; the content column flips `.cgt-settings-content--wide` for the
platforms table.

### Integration service row (Settings → Integrations)
```html
<div class="cgt-service-row">
  <div class="cgt-service-row__body">
    <div class="d-flex align-items-center gap-2">
      <span class="fw-semibold small">Steam</span> <span class="badge bg-success">Connected</span>
    </div>
    <div class="small text-secondary">status one-liner</div>
  </div>
  <a href="/integrations/steam" class="btn btn-surface btn-sm">Configure</a>
</div>
```

### Metacritic score chip
```html
<span class="cgt-score-chip" style="background-color: {{ color }};">{{ score }}</span>
```
Color thresholds: ≥85 green, ≥70 teal, ≥50 yellow, ≥20 peach, else red.

### Date field (#231)
```jinja
{% from "partials/_date_field.html" import date_field %}
{{ date_field("completed_at", today, id="completed-at-input", required=True) }}
```
**No native `type="date"` anywhere.** WebKit's control is three-segment
editing, and an empty one shows today as a coloured placeholder that looks
like a value. The field is a text box that takes natural input (`11/18/26`,
`2026-11-18`, `Nov 18 2026`, `18 Nov`, `today`, `yesterday`), with a calendar
popup (`cgtDate` in `app.js`) and a hidden ISO input that is the only part
the server sees. It displays `Nov 18, 2026` (`short_date` on the first render,
the same format from JS after that).

- Typed dates apply on blur or Enter, not per keystroke. A bad one gets an
  inline red message and blocks the form's submit; the stored value is kept.
- Popup: the `.dropdown-menu` surface; the selected day uses the tinted
  primary-button fill, today a mauve ring. Click the month title to pick a
  month, then again for a year. Arrow keys move the day, Enter picks, Esc
  closes (without closing a modal under it).
- A default of today comes from `cgtDate.todayIso()` when it's used, never
  from a date rendered into the page: the desktop app keeps pages open for days.
- Fill one from script with `cgtDate.set(id, "2026-11-18")`; `id` is the hidden
  input's, and change fires on it when the value moves.

### Date range (#231)
`partials/_completions_range.html`, driven by the "Range picker" part of
`cgtDate`. One button that reads as the applied range, and one popover lined up
with its right edge: presets on top (they apply on click), and under Custom a
**From | To** bar over a calendar.

- The bar is the input. Each half is a real text box with its box hidden:
  click and type over it, or click days. The lit half (mauve wash, 2px mauve
  underline) is the one the next day sets. Same date formats as the field.
- Ends are the tinted primary fill; the days between are mauve at
  `--cgt-range-wash` over the popover (Mocha 16%, Nord 18%, Latte 9%).
- Either end may be blank. Nothing refetches until Apply, which is blocked by
  a bad date, a start after the end, or two blanks. Esc or clicking away drops
  the draft.
- Applied custom ranges show in the button as two clickable halves.
- The this-year default is applied on the server and never written into a
  date. Remember filters stores the range and its two dates as one setting
  (`cgt-completions-range` / `-completed_from` / `-completed_to`); a request
  carrying any of the three ignores all three cookies.

### Quiet sort
A list's sort sits opposite its count (`.cgt-sort-quiet`): text and a caret, no
box until keyboard focus. Keep it **outside** the swapped area, tied to the
filter form with `form=`: triggers bind to it once, at load. The count is then
refreshed with `hx-select-oob`. Completions only so far.

### Collections (#153)
A collection's pane has **Games in this collection**, and DLC in its own box
below. Both are left out when empty, so **More > Import games from IGDB** is
always there (`partials/_collection_modal.html`).

The popup lists IGDB's games: tick, cover, name, where and when it first came out
in small muted text ("NES, 1987"), and a pencil to change the name or the match.
What's true of every row is said once, above the list. Then a search, then what's
already in it. A game is never linked by title alone: IGDB id or Steam app id
decides, and when neither can, the row says so and starts unticked. Nothing is
saved until Add.

There's one entry per game per platform, except that **each collection has its own
games**: a copy in another collection, or its DLC, is never offered or reused. The
Final Fight in Capcom Beat 'Em Up Bundle isn't Capcom Arcade Stadium's DLC. They
share an IGDB id.

**More > Put in a collection** on a game is the same popup the other way round:
the collections it's in (ticked; untick to take it out), the ones IGDB says hold
it, and a search. One that isn't in the library is made on the platform chosen,
from IGDB or by its typed name. Only the user's tick puts a game in a collection.

**Platform = where it's owned and played**, so a collection's games are on the
collection's platform, emulated or not. A copy already on the older system (Dawn
of Sorrow on NDS) is a second entry and stays as it is.

**Rows with a wide cover** are all one height, in every list and in the pane's boxes: the
image class's `--empty` version stands in when there's no picture, and `cgtRowThumbGone`
swaps it in when one won't load. Importing games looks for each new one's wide cover, hero and logo
on SteamGridDB, one at a time, and fills in its row; the tall cover is IGDB's.

**A game in a collection uses its own art**, DLC or not, looked up on SteamGridDB as the
game it is, by name and year. The collection's art only stands in when nothing is found: it's
never saved on the game, never stops the lookup, and its logo only comes with its hero. In
templates, `shown_cover_url` is what to draw and `grid_cover_url` is the game's own. Plain DLC
falls back to its base game's art: Steam gives DLC a wide cover and usually nothing else.

**Games sold as DLC** (SEGA Mega Drive, Capcom Arcade Stadium, Halo: MCC): the DLC
is itself put in the collection. It stays a DLC, keeps its completions, and shows
in the library beside the games with both tags. The pane lists it under the games,
not under DLC. Extras (soundtracks, language packs) stay plain DLC.

**Same name, same platform** (three Contras on Steam, two Preys): the system each
first came out on follows the name in small muted text, or the year for a game of
that platform (Prey 2006, Prey 2017), through the `same_name` filter. Only on those
games, in lists and the grid's tooltip. DLC only count when they're in a collection,
and a label they'd all share is left out.

**Release lines** (`partials/_release_lines.html`, both panes): **Released** is this
copy's date (a game added by hand to a Steam collection takes the collection's).
**Original platform** [chips] and **Originally released** (year) follow, from IGDB,
only when they say something else: a copy on the original system names no platform,
and no year if it's the same one. A port to another old system is its own version:
the Genesis Altered Beast says Genesis, not Arcade. A remaster traces back to the
first game, with no line for the remaster itself.

### Save as image (#137)
In the grid views only, a picture icon at the right end of the filter row opens
`partials/_mosaic_modal.html`: a preview, then a label | control grid
(`.cgt-mosaic__options`). The page's own icons-Size-Gap-Borderless strip comes
first, starting where the page's is set; keep the two alike. It never changes the
page, and uses its filters and sort. The
preview is drawn by the server with the same code as the saved file, so never
mock it in CSS.

Saving a file: POST for a link, then hand it to the desktop shell's `save_file`
command, which opens the system's save window. A browser just downloads it.

### Expander
A count that opens a list under its line (`.cgt-expander`): Match review's
"2 entries", a PSN bundle's "3 games". Coloured text with a border chevron
(`.cgt-disclosure`) after it, **no box** — a pill was one more chip-coloured box
right under the chips; underline on hover. The chevron turns down when open,
driven by `aria-expanded="true"`. **The colour is the badge the list comes
from**, added as a second class: the row's `platform_tag_class` on Match review
(a Steam match gets Steam text), `tag-igdb` for IGDB data; the chip wash those
classes carry is dropped. No colour class falls back to subtext grey. The opened list hangs off a tree guide: a 2px
`--ctp-surface1` rule down the left and a tick into each line, never bullets.

---

## Library Grid / List Views

| Mode | CSS class | Cover type | Aspect ratio |
|------|-----------|-----------|--------------|
| `grid_v` | `cgt-library-grid--grid_v` | `cover_v` | 600×900 (portrait) |
| `grid_h` | `cgt-library-grid--grid_h` | `cover_h` | 460×215 (landscape) |
| list | table rows | `cover_h` thumbnail | fixed height |

`_grid_cover_url(entry, orientation)` in `backend/pages_common.py` resolves the URL.
Fallback chain: UserArtwork → GameArtwork native (steam/psn) → GameArtwork sgdb.
**No cross-orientation fallback** — stretched art looks worse than a placeholder.
IGDB/manual entries without `cover_h` should use the SGDB picker to find one.

### Filter memory is opt-in, and lives in cookies

Every filtered page — Library, Completions, Import review, PSN review — carries
a **"Remember filters"** checkbox. Unticked (the default) nothing persists;
ticked, the current values are stored and re-stored on each change; unticking
deletes them.

**Cookies, not localStorage.** The server reads these to bind filters into the
FIRST render, so the list paints already filtered. localStorage was tried for
this in PR #123 and abandoned: the server can't read it, so the page renders
unfiltered and JS re-applies afterwards — a visible flash plus a wasted
round-trip. Grid size/gap/borderless *may* use localStorage because they are
pure CSS and never change what the server renders.

Keys are `cgt-<page>-remember` and `cgt-<page>-<filter>`; Import review adds a
tab segment (`cgt-import-<tab>-<filter>`) because each tab has its own candidate
pool. An explicit query param always beats a stored value. `q` is never
persisted on any page — a remembered search string is surprising in a way a
remembered platform or sort is not.

### Bulk mode toggle (#234)
```jinja
{% from "partials/_select_toggle.html" import select_toggle %}
<div class="btn-group btn-group-sm cgt-view-group" role="group">
  …list / grid buttons…
  {{ select_toggle("lib-select-toggle", "cgtBulkToggleSelect()", hidden=(view_mode != 'list')) }}
</div>
```
Every page with bulk mode (Library, Import review, PSN review, Match review)
uses this one control: a checklist icon as the **last segment of the view
toggle group**, labelled "Select rows", pressed (`.active`, `aria-pressed`)
while row checkboxes show. Bulk mode is list-only, so it belongs with the view
controls; never a text button out in the filters. Its actions go in the sticky
footer (below).

Hide segments individually, never the whole group: `.cgt-view-group` rounds the
first and last segments that show and drops the group when none do. Scripts
that repaint the view buttons select `.cgt-view-btn` (or their own ids), not
every button in the group.

A batch leaves bulk mode on: the page re-enters it after the list refreshes.

### Rows leave on the click
```jinja
<button … data-cgt-hides="#psn-row-{{ r.key }}" hx-post="…/confirm" …>Confirm</button>
<button … data-cgt-hides="#psn-review-table tbody tr:has(.psn-bulk-check:checked)" …>Dismiss selected</button>
```
Any action that takes rows out of a review list (confirm, dismiss, delete,
clear, reopen, and their bulk versions) names those rows in `data-cgt-hides`.
app.js hides them the moment the request goes out, after any `hx-confirm`.
The response says what happened in a **toast** and swaps nothing visible in;
never a "done" row that retires itself later, which moved the table twice per
click. If the request fails the rows come back with an error toast; a 404
means already dealt with, so they stay gone. Card stacks keep their own
dealing animation and don't use this.

Hidden games (`/tools/hidden`) is the exception: a decided row stays where it
is, the same size with the same text. Only its buttons change: "In your library"
(green ink, bold) or "Kept hidden" (subtext) where Show it was, and an **Undo**
button where Keep hidden was. It isn't faded, because on this page faded reads as
hidden. It never retires itself, so nothing moves, and the rest of its group or card isn't touched. It's gone the
next time the page loads.

### Hidden games: art on the group, not the row
Entries sit under their base game, and the game's wide header (`cover_h`, the
one shape nearly every game has) goes on the group's header once, never on each
pack: a lot of packs have no art of their own and would repeat the game's over
and over. **Every row says what the thing is**: a DLC or Game tag, the name (the
base game's name dropped from the front) and the store's description, since a
title alone can't tell story content from rifle skins. Worth checking shows all
of it, Everything hidden one line; without one the row says "No description
saved". Rows hang off the tree guide
(see Expander) under the art, the tick on the name's line. In the list each base game is **its own box** with
space between, header and rows on the same surface: a tinted header band read as
striped rows, since most groups have one row. The header folds the box. An entry
with no base game is a one-line box with its own art. Header and row buttons
share set widths, so they line up down the page. Worth checking leaves out the
reason ("Packs and passes") because nearly every row has the same one;
Everything hidden, which filters by it, shows it. **Shown by you** lists what the
user has unhidden, laid out like Worth checking but with one button, Hide it,
where Keep hidden goes; Undo there puts it back to shown. A card is one group (one entry, if it has no
base game), always the same size with the art at a fixed size too. Its header and
footer stay put and a long group scrolls between them. The card stack is the shared one (`cgtPlaceCards`).

### Long-list pages: actions go in the sticky footer

Library, Completions, Import review and PSN review all use
`.cgt-sticky-actions` — a `position: fixed; bottom: 0` bar. **Bulk actions and
the back-to-top button belong inside it**, not in a static div above the table.

PSN review originally had its bulk Confirm/Dismiss above the list: with a long
queue you tick rows, scroll down to tick more, and the buttons are off screen
above you — with no way back up, since back-to-top also lives in that bar. If a
page can grow past one screen, its actions go in the footer.

`body:has(.cgt-sticky-actions)` already adds the bottom padding so the last row
isn't hidden behind it.

### Grid view state (size / gap / borderless)

All three persist in `localStorage` and **all three apply to
`document.documentElement`** — CSS vars for size and gap, a
`cgt-grid-borderless` class for borderless.

**Never attach grid view state to an element inside the swapped content
region.** The grid lives in `#library-content` / `#completions-content`, which
HTMX replaces on every search, filter, sort and page. Borderless originally set
a class on `.cgt-library-grid` and was silently wiped by every swap, while the
checkbox — outside that region — stayed checked. The toggle read as on while
being off, and only worked if you clicked it twice. Size and gap never had the
bug purely because they were on `documentElement` from the start.

Apply the saved value unconditionally on load (`applyBorderless(saved)`), not
just when it's on, so an off state actually clears.

---

## Artwork System

### Types
| `artwork_type` | Shape | Sources |
|---------------|-------|---------|
| `cover_v` | Portrait 600×900 | Steam CDN, IGDB (`t_cover_big`), SGDB |
| `cover_h` | Landscape 460×215 | Steam CDN, SGDB |
| `hero` | Wide ~1920×620 | Steam CDN, IGDB (`t_1080p`), SGDB |
| `logo` | Transparent PNG | Steam CDN, SGDB (can be animated WebP/GIF) |

### Sources
| `source` | Description |
|---------|-------------|
| `steam` / `psn` | Native platform CDN — highest priority in GameArtwork |
| `igdb` | Fetched from IGDB API (cover_v and hero only) |
| `sgdb` | SteamGridDB — all types including animated |
| `user_url` / `user_upload` | Direct user input |

### Priority (highest → lowest)
1. `UserArtwork` for the entry (explicit SGDB picker pick or user upload)
2. `GameArtwork` from steam/psn (authoritative native art)
3. `GameArtwork` from sgdb/igdb (auto-fetched fallback)

### Animated art
SGDB returns animated WebP/GIF for logos, heroes, and covers.
We pass `types=static,animated` to all three SGDB endpoints.
Animated results carry `c.animated == true` in the API response — picker shows a GIF badge.
Browsers render animated WebP/GIF natively in `<img>` tags.

---

## IGDB Integration

- Auth: Twitch Client Credentials (stored as `twitch_client_id` / `twitch_client_secret` on User)
- Token cached in-process, refreshed when expired
- `version_parent = null` filter in search — excludes regional/hardware variants
- Direct ID lookup (`GET /integrations/igdb/game/{id}`) is the escape hatch for filtered-out games
- `fetch_game_brief()` → `{id, name, cover_url, platforms, year}` (same shape as search results)
- `fetch_game_details()` → summary, genres, year, artwork_urls (landscape)
- On link: saves `cover_v` to `GameArtwork` + summary/genres/year to `release.raw_data['igdb']`
- On unlink: clears `game.igdb_id`, `release.raw_data['igdb']`, `release.description`, marks IGDB `GameArtwork` invalid

---

## HTMX Conventions

- **Self-refetching wrappers (`hx-get` self + `hx-select="#own-id"`) MUST carry
  `hx-disinherit="hx-select"`.** `hx-select` is inherited: without it, any child that makes its
  own request (a `hx-trigger="load"` status div, an action button) filters *its* response
  through the parent's selector, matches nothing, and swaps in nothing — the element is
  silently deleted with no error anywhere. This ate the PSN snapshot report and silently
  suppressed the Tools enrichment status before being found (2026-07-18).
- Use `hx-swap="none"` for actions that don't need to replace DOM (metadata refresh, delete with reload)
- Use `hx-on::after-request` to trigger follow-up fetches after successful mutations
- IGDB search and SGDB picker use plain `fetch()` — not HTMX — to avoid HTMX interference inside `hx-post` forms
- `hx-disabled-elt="this"` on "Load more" buttons prevents double-clicks
- `HX-Request: true` header required in tests to skip modal dropdown population

---

## Modal Conventions

### Add game modal (`#addGameModal`)
- Title field doubles as IGDB Text-tab search input (typeahead fires on `input` event)
- Tabs: **Text** | **By ID** — Bootstrap `nav nav-tabs`
- IGDB confirmation card collapses the tab section; **Change** restores it
- Platform chips appear after IGDB game selection; clicking a chip fills the platform input

### Edit game modal (`#editEntryModal`)
- IGDB section only shown for manual entries (`import_source == "manual"`)
- Platform field editable for manual entries only
- IGDB section sits between Display name and DLC/Collection checkboxes
- `editLibraryEntry()` populates all fields including `data-igdb-id` and `data-platform` from the edit button

---

## Detail Pane

Rendered into `#library-detail-content` (library) or `#completion-detail-content` (completions).
Partials: `partials/library_detail.html`, `partials/completion_detail.html`.

Structure (top to bottom):
1. Optional `hx-trigger="load"` metadata refresh trigger (hidden div)
2. `.cgt-pane-nav` — back-arrow injected by app.js when pane stack > 1
3. `.cgt-detail-hero` — hero image + logo overlay (omitted if neither exists)
4. `.cgt-detail-body`:
   - Platform / DLC / Collection / Hidden badges
   - Title block with optional parent breadcrumb (clickable if user owns parent)
   - Metadata `<dl>` (playtime, Steam ID, release date, developer, genre, Metacritic, etc.)
   - Description block (Steam short_description preferred; falls back to IGDB summary)
   - Completions list (library pane) or "Other completions" list (completion pane)
   - DLC / Games-in-collection child table (scrollable, thumbnails via `grid_cover_url('grid_h')`)
5. `.cgt-detail-actions` — pinned footer with "View in library" / "More" dropdown

Edit from the pane opens its modal over the pane, which stays open; a save refreshes the
pane (and, in the library, the tile behind it) in place, with no reload. Only an edit from
a row's menu still reloads the library page. While any modal is up, the pane's focus trap
stands down and comes back when the modal closes (`app.js`), so Escape closes the modal,
not the pane.

The import review pane is `library_detail.html` with `candidate` set. A user-initiated
open (`?fresh_open=1`) fetches missing art there too; on success it reloads as the import
preview (keeping the sheet details and candidate footer) and puts the cover into the
import row (`cgtImportRowThumb`) instead of redrawing a library tile.

### More dropdown items (in order)
Edit game → Log Completion (library pane, not on a collection) → Import games from IGDB / Put in a collection (library pane) → Refresh metadata
(Steam only) → Refresh IGDB metadata → Unlink IGDB → Artwork › → Logo position › → Logo
size › (when a hero + logo exist) → Hide (library pane) → Remove / Delete

Artwork › holds Find vertical/horizontal cover / hero / logo (SGDB, if key set), then a Reset
for each piece the user replaced. New artwork actions go in there, not in the main menu.
Submenus are one level deep, never nested.

### Hero logo position
`entry.logo_position` (nullable) anchors the logo overlay: `top-left` / `top-center` /
`top-right` / `center` / `bottom-center` / `bottom-right` / `hidden`; NULL = bottom-left
default. `entry.logo_scale` sizes it: `small` / `large` / `xlarge`; NULL = default
(38% x 50% box). CSS modifiers `cgt-detail-hero__logo--{anchor}` and `--scale-{size}`.
Applies on all five hero+logo surfaces (library pane, completion pane, hero-block refresh
partial, import-review cards, match-review preview); `hidden` also suppresses the SGDB
logo auto-fetch. Set via `POST /library/entries/{id}/logo-position` / `/logo-scale`
(allowlisted values), surfaced as hover fly-out submenus in both panes' More dropdowns.
