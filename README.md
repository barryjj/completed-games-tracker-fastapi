# Completed Games Tracker

[![Ruff](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/ruff.yml/badge.svg?branch=main)](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/ruff.yml?query=branch%3Amain) [![Pyright](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/pyright.yml/badge.svg?branch=main)](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/pyright.yml?query=branch%3Amain) [![Tests](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/tests.yml?query=branch%3Amain) [![CodeQL](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/github-code-scanning/codeql/badge.svg?branch=main)](https://github.com/barryjj/completed-games-tracker-fastapi/actions/workflows/github-code-scanning/codeql?query=branch%3Amain) [![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/) [![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/) [![HTMX](https://img.shields.io/badge/HTMX-3366CC?logo=htmx&logoColor=white)](https://htmx.org/) [![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/) [![Tauri](https://img.shields.io/badge/Tauri-24C8DB?logo=tauri&logoColor=white)](https://tauri.app/)

A personal, local-first tracker for the games you own and the games you've finished.
It pulls your libraries in from Steam and PlayStation Network, imports years of history from
a spreadsheet, matches everything against IGDB, and gives it real cover art. It runs as a
FastAPI web app and ships with a Tauri desktop shell.

![Home dashboard: completions this year, library by platform, recently completed, achievements](docs/screenshots/home.png)

## Contents

- [Features](#features)
- [Screenshots](#screenshots)
- [Stack](#stack)
- [Getting started](#getting-started)
- [Desktop app (Tauri)](#desktop-app-tauri)
- [Development](#development)
- [Project docs](#project-docs)

## Features

### Library

- One library across every platform: Steam and PSN entries, imported spreadsheet entries
  and games you add by hand, each tagged with its platform.
- List view, or a cover grid in vertical (portrait) or horizontal (banner) art, with size,
  gap and borderless controls.
- Filter by platform, games / DLC / everything, hidden entries and missing artwork. Sort A–Z
  or by recently played. Filters can be remembered.
- A slide-out detail pane for every entry: hero art and logo, store metadata (release date,
  developer, genres, Metacritic), description, DLC, completion history and achievement
  progress.
- **Collections**: add the games in one from IGDB's list, or put a game in a collection from
  its own pane. Each game goes on the platform it was built for (a NES game in an emulator is a
  NES game), games you already have are linked rather than copied, and a game can be in several
  collections. Games sold as DLC, as in Halo: MCC, get their own entry.
- The pane shows where and when a game first came out, and when it was remastered or remade.
- DLC links to its base game. Soundtracks, art books, demos and other non-games are hidden
  automatically, and **Tools → Hidden games** lists what was hidden so you can bring any of it
  back. Anything you edit yourself is never overwritten by a later sync.

### Completions

- Log a completion with a date (day, month or year precision), a playthrough count and notes, from the Completions page or a game's own pane.
  Repeat clears are a one-click "+1".
- Browse by this year, last year, all time or a custom range, as a list or a cover grid.
- **Save as image** stitches the covers of the completions on screen, a year or any other
  filter, into one picture to share.
- The Home dashboard shows completions per month against a yearly goal, library totals by
  platform, recent completions and recent achievement unlocks.

### Steam

- Sign in with Steam (OpenID) and sync the owned library, DLC included.
- Store metadata is enriched quietly in the background (descriptions, genres, release
  dates, artwork) and refreshed when it goes stale.
- Achievement sync, with per-game progress and rarest-earned highlights.

### PlayStation Network

- Sync purchased games, trophy lists and played titles, merged into one list.
- A review queue for whatever the sync can't place on its own. One trophy set can cover
  several platforms (cross-buy), so you confirm which you own. Played-only titles can be
  imported or attached to an existing entry. Media apps are queued rather than dropped.
- Trophy sync, with platinum / gold / silver / bronze counts on the dashboard.

### Spreadsheet import

- Upload a historical completion log (`.xlsx`, `.xls` or `.csv`, with one tab per year as
  exported from Google Sheets). Recognised columns: `Game`, `Platform`, `Date`,
  `Playthroughs`, `Notes`, `Collection`.
- Each row is matched against your library and sorted into *add to existing*, *create new*
  or *needs review*. You preview, confirm or dismiss each one, or work through them in bulk,
  before anything is written.

### Matching and artwork

- **IGDB** (through a Twitch app's client credentials): search and link any entry, pull
  metadata, and propose canonical names and platforms during PSN review.
- **SteamGridDB**: pick covers, heroes and logos per game, or bulk-fill every gap in the
  library.
- **Match review**: synced games that look like existing manual entries are surfaced so
  you can merge them instead of keeping duplicates.
- An optional local artwork cache downloads images and serves them from disk (Settings →
  Artwork).

### Settings

Profile and password, light/dark theme, integration credentials, artwork cache and a
platform manager (names, badge colours, aliases) that keeps "PS4", "PlayStation 4" and
friends together.

## Screenshots

| | |
| --- | --- |
| ![Library cover grid, collections A to Z](docs/screenshots/library-grid.jpg) | ![PS5 library sorted by recently played, borderless cover grid](docs/screenshots/library-recent.jpg) |
| **Library**: cover grid with filters and view controls (Collections, A–Z) | **Recently played**: PS5 games by last play time, borderless at a small cover size |
| ![Library searched for a franchise, with a game's detail pane open](docs/screenshots/library-detail.jpg) | ![This year's completions, oldest first](docs/screenshots/completions-this-year.jpg) |
| **Detail pane**: a franchise search with one game's metadata, description and DLC | **Completions**: this year so far, oldest first |
| ![Completions as a cover grid](docs/screenshots/completions-grid.jpg) | ![PSN review queue](docs/screenshots/psn-review.png) |
| **Completions**: last year's finished games | **PSN review**: confirm platforms and IGDB matches |
| ![Spreadsheet import review](docs/screenshots/import-review.png) | ![Home dashboard in the light theme](docs/screenshots/home-light.png) |
| **Import review**: spreadsheet rows matched to the library | **Light theme**: Nord, with Catppuccin Latte as an option |

The default dark theme is Catppuccin Mocha. The theme follows the OS setting until you pick
one.

## Stack

| Layer | Technology |
| --- | --- |
| Backend | [FastAPI](https://fastapi.tiangolo.com/), Python 3.12 |
| Frontend | Server-rendered [Jinja2](https://jinja.palletsprojects.com/) templates, [HTMX](https://htmx.org/), Bootstrap. No JS framework |
| Database | SQLite via [SQLAlchemy](https://www.sqlalchemy.org/) 2.0 |
| Migrations | [Alembic](https://alembic.sqlalchemy.org/) |
| Desktop | [Tauri](https://tauri.app/) shell around the local backend |
| Data sources | Steam Web API and store, PSN, IGDB, SteamGridDB |
| Tooling | pytest, [Ruff](https://docs.astral.sh/ruff/), [Pyright](https://microsoft.github.io/pyright/), GitHub Actions |

## Getting started

### Requirements

- Python 3.12
- For the desktop app: Rust (via rustup) and Node

### Install

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
```

Always use the project-local `.venv`, never a global Python.

### Run

```bash
.venv/bin/python -m uvicorn backend.main:app --reload --reload-dir backend
```

Then open <http://127.0.0.1:8000> and create an account. On startup the app runs any
pending Alembic migrations, then starts the background workers (Steam metadata enrichment
and artwork verification).

The database is `backend/app.db` by default. Set `DATABASE_URL` to use another one.

### Migrations

Migrations live in `alembic/versions/` and are applied automatically on startup. To run them
by hand, or after adding one:

```bash
.venv/bin/alembic upgrade head
```

### Connecting services

Everything is configured in the app, under **Settings → Integrations**:

| Service | What it needs |
| --- | --- |
| Steam | Sign in with Steam. A Web API key for the library sync. Store cookies for DLC, captured by the desktop app |
| PlayStation Network | An NPSSO token, captured by the desktop app's PSN sign-in |
| IGDB | A Twitch application's client ID and secret |
| SteamGridDB | An API key |

Credentials are stored per user in the local database.

## Desktop app (Tauri)

`desktop/` is a Tauri shell and the main way the app is used day to day. It starts the
FastAPI backend from this checkout's `.venv` (or attaches to one already running on port
8000) and opens the UI in a native window. It also handles the Steam and PSN sign-ins whose
cookies a browser tab can't hand to the backend.

```bash
cd desktop && npm install
```

```bash
cd desktop && npm run dev
```

`npm run build` produces a macOS `.app`. See [`desktop/README.md`](desktop/README.md) for
details and [`docs/tauri-desktop-plan.md`](docs/tauri-desktop-plan.md) for the design.

## Development

### Tests, lint and types

CI runs these four, as three workflows in `.github/workflows/` (`ruff.yml`, `pyright.yml`
and `tests.yml`). Run them locally, in this order, before pushing:

```bash
.venv/bin/ruff check .
```

```bash
.venv/bin/ruff format --check .
```

```bash
.venv/bin/pyright
```

```bash
.venv/bin/pytest backend/ -q
```

Tests live in `backend/test_*.py` and run against in-memory SQLite with no network access.

### Layout

```text
backend/          FastAPI app: models, routes (pages_*.py), integrations, importers, workers
  main.py         entry point
frontend/
  templates/      Jinja2 pages and HTMX partials
  static/         CSS (theme.css holds the palettes) and JS
alembic/          database migrations
desktop/          Tauri shell
scripts/          one-off maintenance scripts
docs/             design notes, screenshots
```

## Project docs

- [`DESIGN.md`](DESIGN.md): UI design reference (palettes, components, conventions). Read it
  before touching templates, CSS or JS.
- [`CLAUDE.md`](CLAUDE.md) and [`AGENTS.md`](AGENTS.md): workflow rules for AI-assisted
  development.
- [`docs/tauri-desktop-plan.md`](docs/tauri-desktop-plan.md): the desktop shell plan.
- [GitHub issues](https://github.com/barryjj/completed-games-tracker-fastapi/issues): planned
  work, labelled by horizon (`now`, `next`, `later`) and area.
- [`ROADMAP.md`](ROADMAP.md): pointers to tracked issues, speculative ideas and the shipped
  history.

This is a personal project, built for one person's libraries and habits. It isn't a hosted
service.
