# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository layout

This repository hosts **BMRBdep**, the BMRB NMR-STAR deposition server that replaced ADIT-NMR. It has two halves plus shared orchestration:

- `FrontEnd/` — Angular 22 SPA. Most app code lives here.
- `BackEnd/bmrbdep/` — Python Flask + uWSGI API the frontend talks to (mounted at `/deposition`).
- `BackEnd/schema/` — NMR-STAR schema loader; produces the schema JSON the frontend consumes.
- `Dockerfile`, `docker-compose.yml`, `deploy.sh`, `install.sh`, `run_locally.sh` — deployment/dev orchestration scripts at the repo root that operate on both halves.

When making frontend-only changes you typically work inside `FrontEnd/`, but builds and local dev are usually invoked from the repo root.

## Common commands

`npm`/`ng` commands run from `FrontEnd/`. The repo-root scripts (e.g. `run_locally.sh`) handle the cd for you. Backend Python is managed by [`uv`](https://docs.astral.sh/uv/): `BackEnd/bmrbdep/.venv` is created/maintained by `uv sync` (run from `BackEnd/bmrbdep/`), and anything that needs a Python env (e.g. the schema loader) is invoked via `uv run` from that directory.

**Node is not on the system `PATH`.** Before any `npm`/`ng` command, run `source FrontEnd/node_env/bin/activate` in the shell — that nodeenv puts `node`/`npm` on `PATH`. Without it `npm` is "command not found."

| Task | Command (run from) |
| --- | --- |
| Local dev (frontend + backend together) | `./run_locally.sh` (repo root) |
| Dev server only | `npm start` (`FrontEnd/`) — alias for `ng serve --hmr`, http://localhost:4200 |
| Production build | `npm run build.prod` (`FrontEnd/`) — `ng build --configuration production` |
| Devprod build (prod-like but with devprod env) | `ng build --configuration=devprod` (`FrontEnd/`) |
| Lint | `npm run lint` (`FrontEnd/`) — ESLint via `FrontEnd/eslint.config.js` |
| Unit tests | `npm test` (`FrontEnd/`) — Vitest via the `@angular/build:unit-test` builder, in a jsdom environment (no browser needed). Add `-- --watch=false` for a single run. |
| Back end tests | `uv run pytest ../tests` (`BackEnd/bmrbdep/`) — runs a temporary copy with its own configuration, so it never touches real depositions, mail or ETS. |
| Deploy (git pull + uv sync + schema refresh + image build + restart) | `./deploy.sh` (repo root); `--no-pull` to deploy the current checkout |

**To sanity-check a change compiles**, run `npm run build.prod` from `FrontEnd/` (after sourcing `node_env`). Only `production` and `devprod` are defined in `angular.json` — there is no `development` build configuration, and `tsc --noEmit` alone misses Angular template type errors that the compiler catches.

The dev server proxies nothing — `FrontEnd/src/environments/environment.ts` hardcodes `http://localhost:9000/deposition` as the API root, so the Flask backend must be running locally for any deposition flow to work. On `*bmrb*` hostnames the API root becomes the relative `/deposition`.

There are three environment files in `FrontEnd/src/environments/`: `environment.ts` (dev), `environment.devprod.ts`, `environment.prod.ts`. `production: true` in any of them disables `console.log`/`warn` and freezes `console`.

## Architecture

### Standalone bootstrap, not NgModule
The app is bootstrapped via `bootstrapApplication(AppComponent, ...)` in `FrontEnd/src/main.ts` with all Material modules imported through `importProvidersFrom(...)`. There is no root `AppModule`. Components are standalone and declare their own `imports:` arrays. `AppRoutingModule` is the only remaining `@NgModule` and is imported via `importProvidersFrom`.

### Routes (`FrontEnd/src/app/app-routing.module.ts`)
Top-level routes: `/` (welcome), `/entry`, `/entry/load/:entry`, `/entry/saveframe/:saveframe_category`, `/entry/review`, `/entry/restore`, `/entry/pending-verification`, `/help/molecular-assembly`, `/support`, `/my-depositions`. Most editing happens inside `SaveframeEditorComponent`, keyed by saveframe category.

### Core domain model (`FrontEnd/src/app/nmrstar/`)
The frontend implements its own in-memory NMR-STAR model. **Read these to understand anything non-trivial:**

- `entry.ts` — `Entry` is the root aggregate. It owns `saveframes`, the `Schema`, the `DataFileStore`, validation state (`valid`, `firstIncompleteCategory`), and the commit history used for conflict detection. `entryFromJSON()` hydrates from server JSON.
- `saveframe.ts` — `Saveframe` holds tags + loops for one NMR-STAR saveframe category. Validation, display rules (`'Y'`/`'N'`/`'H'`), and category navigation (`nextCategory`/`previousCategory`) live here.
- `loop.ts` — `Loop` is a table of `LoopTag` rows inside a saveframe.
- `tag.ts` — `SaveframeTag` and `LoopTag`. All tag validation, enumerations, and "interlinked" tag logic (one tag's value enabling/disabling another) lives here.
- `schema.ts` — Parsed NMR-STAR schema describing what saveframes/tags exist, types, mandatory-ness, supergroup ordering for the sidebar tree. Schema is fetched once with the entry and cached in `localStorage`.
- `dataStore.ts` — Tracks uploaded data files and which saveframe category each is assigned to.
- `nmrstar.ts` — Free functions: `cleanValue` (NMR-STAR quoting rules), `checkValueIsNull`, `download`, `isMixedCase`.

`Entry.refresh()` re-runs validation and rebuilds the category tree; call it after any structural change. `Entry.print()` serializes to NMR-STAR text for deposition.

### Persistence is split across several services
The single old `ApiService` has been broken up. The interesting ones to know about:

- **`DepositionPersistenceService`** (`deposition-persistence.service.ts`) — owns the open-deposition set, drives save/load, and emits `entrySubject`.
- **`DepositionLifecycleService`** (`deposition-lifecycle.service.ts`) — higher-level flows: create, deposit, restore, sign out.
- **`StorageService`** (`storage.service.ts`) — thin wrapper over IndexedDB (DB `bmrbdep`). Holds the entry JSON, schema JSON, and the open-depositions index.
- **`AuthService`** (`auth.service.ts`) — authentication helpers.
- **`ApiErrorHandler`** (`api-error-handler.service.ts`) — surfaces `error.error.error` from the backend to `MessagesService`.

Key behaviors of `DepositionPersistenceService` to be aware of before changing it:

- **`entrySubject: ReplaySubject<Entry | null>`** — every component subscribes to this to get the *currently active* deposition. Pushing a new `Entry` or `null` is how you trigger global re-render.
- **Multi-deposition open set** — `openDepositions: Map<string, DepositionState>` holds every deposition open in this tab; `activeEntryID` is the one currently emitted on `entrySubject`. The toolbar tab strip and similar UI subscribe to `openDepositionsSubject`.
- **Storage layout** — entries (and their schemas) live in **IndexedDB** via `StorageService`. The per-tab *active* entry pointer goes to `sessionStorage` (`bmrbdep.activeEntryID`) so a tab refresh restores the same active entry. There is no `localStorage` involvement anymore.
- **Auto-save loop** — `setInterval` (every 5s) walks `openDepositions` and `PUT`s each entry whose `unsaved` flag is set. `storeEntry(dirty=true)` also kicks off an immediate `saveEntry` for the dirtied entry; the interval is the backstop for offline / failed saves.
- **Cross-tab coordination** — a `BroadcastChannel` (`bmrbdep`) carries `mutated`/`loaded`/`closed` messages so peer tabs can refresh or drop entries. No polling involved.
- **Commit-based conflict resolution** — every server response includes a `commit` hash. `Entry.commit` is a sliding window of the last 15. On load, `checkLastCommit()` decides whether to reuse the cached entry or refetch. On save, if the server replies with `{error: 'reload'}` the user is prompted to either pull server changes or force-push local (`force: true`).

If you add a new mutation, the pattern is: mutate the active `Entry`, call `entry.refresh()`, then `persistence.storeEntry(true)` to mark dirty. That triggers an immediate `saveEntry` and the interval picks up anything that misses. Don't call `saveEntry()` directly unless you need to flush a specific entry by ID.

### UI shell
`AppComponent` owns the layout: a `MatToolbar`, a `MatSidenav` containing `TreeViewComponent` (the supergroup/category tree built from `entry.superGroups`), and a `RouterOutlet`. `SidenavService` exposes the sidenav reference so child components can open/close it. `MessagesService` drives the snack bar.

### E-mail (back end)
`mail.send()` only saves the message: `helpers/mail_queue.py` has the queue and the uWSGI mule (`mule` in `wsgi.conf`) which sends from it. Outside uWSGI (local development, tests) there is no queue, and `mail.send()` sends directly, or just logs the message if `smtp.server` is `CHANGE_ME`.

## Code conventions

- **ESLint + angular-eslint.** Config in `FrontEnd/eslint.config.js` (flat config, ESLint 9). Stock `tseslint.configs.recommended` + `stylistic` + `angular.configs.tsRecommended`. `npm run lint` currently passes cleanly. `@angular-eslint/prefer-on-push-component-change-detection` is deliberately turned off (see the change-detection note below).
- **Component prefix is `app-`** (set in `FrontEnd/angular.json` schematics and enforced by `@angular-eslint/component-selector`).
- Component default style is `css` (not scss) per `FrontEnd/angular.json`, even though the global theme is `styles.scss`.
- `target: ES2022`, `module: es2020`, `moduleResolution: bundler`. `experimentalDecorators: true` (Angular still needs it).
- RxJS 7 — use the object-form `subscribe({ next, error })` and pipeable operators from `rxjs/operators`. Positional `subscribe(fn, fn)` is deprecated and removed in v8.

## Things that will bite you

- **Components must declare `changeDetection: ChangeDetectionStrategy.Eager`.** Angular 22 made `OnPush` the default, but the NMR-STAR model is mutated in place, which `OnPush` doesn't detect. Every existing component sets `Eager` explicitly; do the same for new components or their views won't update.
- **Don't mutate an `Entry` without calling `refresh()`** — validation flags, the category tree, and `firstIncompleteCategory` will be stale and the sidebar/tree will show wrong state.
- **IndexedDB is the source of truth across reloads** (via `StorageService`). If you change the shape of what `Entry.toJSON()` produces, you must either bump a version field or handle older cached entries (see the `commit`-as-string upgrade shim in `entryFromJSON` for the pattern).
- **Schema is large.** `Schema.toJSON()` only emits the fields needed to reconstruct the parsed schema — derived fields (`schema`, `saveframeSchema`, etc.) are intentionally left out to keep the IDB payload small. If you need a new field to survive a round-trip, add it to `toJSON()` first.
- **Backend URL is environment-derived at module load** (`FrontEnd/src/environments/environment.ts` inspects `window.location.hostname`). Don't hardcode `/deposition` or `localhost:9000` elsewhere.
- **Production builds disable `console.log` and `console.warn`** (but not `console.error`) and `Object.freeze(console)`. Don't rely on logs to debug a prod build.
- **`deploy.sh` is for the deploy host**, not local laptops: it refuses to run unless `id -u` matches `UID` in `.env`, and it runs `docker compose up -d --build`. Use `npm run build.prod` directly when iterating.
- **The Angular build happens inside the Docker image** (the Dockerfile's `frontend` stage, `node:24-slim` — keep it in step with `FrontEnd/node_env`). Docker's layer cache skips it when `FrontEnd/` is unchanged. There is no `.git` in the build context, so the build must not depend on git; the deployed version string comes in as the `BMRBDEP_VERSION` build arg (set by `deploy.sh`), lands in the backend's `version.txt`, and reaches the frontend via `/deposition/session-info`. The `.dockerignore` excludes `FrontEnd/dist` so a local build can't leak into the image.
