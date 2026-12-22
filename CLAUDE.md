# CLAUDE.md: Twinarr

Guide for AI coding agents (and humans) working on this repository. Organization rules:
https://github.com/H0m3Lab/.github/blob/main/STANDARDS.md
Every review and release follows its **Security review** checklist (prove every "can't" with a test,
route list with auth, pattern checklist, full-repo audit by a different model before each minor release).

## Purpose

Twinarr seeds torrents a user already has on more trackers. Once a day it searches Torznab indexers
for exact twins of every torrent qBittorrent seeds from the configured source trackers, and adds each
match to qBittorrent pointing at the existing files. Nothing is ever downloaded.

## Architecture

One file, `twinarr.py`:

- `Config`: reads environment variables (see README settings table).
- `bdecode` / `torrent_files` / `infohash`: minimal bencode reader for `.torrent` files.
- `torznab_search` / `parse_torznab`: Torznab `t=search` requests and RSS parsing.
- `QBit`: qBittorrent WebUI API v2 client (login, list, files, trackers, add, recheck, start, tags).
- `run_once`: pick sources (`pick_sources`) → query (`search_query`) → size pre-filter (`size_close`) →
  fetch `.torrent` → strict file compare (`files_match`) → add stopped + recheck (inject mode).
- `spot_check` / `piece_plan` / `read_piece`: `VERIFY=spot` sample-piece hashing against the files on disk.
- `settle_checks`: starts twins that verified 100%, tags the rest `<TAG>-mismatch` and leaves them stopped
  (a just-requested recheck that is still queued is not judged before `RECHECK_GRACE`).
- `do_run`: one guarded pass (`RUN_LOCK`), recorded in the `runs` table; `scheduler` thread fires it at
  the saved run time; the web **Run now** button starts it in a thread.
- Web UI (`Web`, `ThreadingHTTPServer`, port `UI_PORT` 8383): `status_page`, `settings_page` /
  `save_settings` (lists `tracker_hosts` from qBittorrent and `prowlarr_indexers`), `/run`, `/health`.
  Built-in login (0.5.0): `login` table (one row), first visitor creates it on `/setup` (only under an IP,
  `localhost` or `ALLOWED_HOSTS`), then `/login` + signed cookie (`make_session` / `session_ok`), `/logout`,
  `reset-login` CLI. `UI_PASSWORD` (basic auth) still wins when set. POSTs need a same-origin `Origin`/`Referer`
  (scheme + host); `X-Forwarded-Proto` counts only from `TRUSTED_PROXIES` (`Web.scheme`).
- `fetch_torrent` / `download_allowed`: a result's download link and every redirect must be http(s) on the
  searched indexer's host or a `DOWNLOAD_HOSTS` name (`host_in`: whole names or subdomains, never substrings).
- Settings: `Config(saved)` reads the environment, then values saved on the settings page (`settings`
  table) win.
- `main`: `daemon` (scheduler + web), `once`, `status`, `reset-login`.
- SQLite `twinarr.db` in `DATA_DIR`: `searches`, `twins`, `settings`, `runs`, `login`.

## Stack

- Python 3.12, standard library only (no pip dependencies)
- Storage: SQLite
- Packaging: Docker (`Dockerfile`), Compose example in `docker-compose.example.yml`

## Repository layout

```
twinarr.py                  the whole app
tests/test_twinarr.py       unit tests (unittest; the web tests start a local server)
Dockerfile                  python:3.12-slim image, entrypoint twinarr.py
docker-compose.example.yml  copy to docker-compose.yml (git-ignored)
.env.example                copy to .env (git-ignored): trackers, indexers, logins
```

## Commands

| Task | Command |
|---|---|
| Test | `python -m unittest discover -s tests -v` |
| Lint | `ruff check --select E9,F63,F7,F82,F401,F841 --target-version py312 .` |
| Run once | `python twinarr.py once` (needs the env vars) |
| Status | `python twinarr.py status` |
| Docker image | `docker build -t twinarr:local .` |

CI (`.github/workflows/ci.yml`) runs compile, ruff, unit tests, docker build and a gitleaks scan. Keep it green.

## Configuration

Environment variables are documented in the README settings table and `.env.example`. When you add
or change one: update both, give it a safe default, and add a CHANGELOG line.

## Conventions

- Standard library only; ask before adding a dependency.
- Log every match and every failure; never log URLs without `redact()` (Torznab URLs carry API keys).
- HTML is built with f-strings; escape every value with `esc()`.
- Default to the safe side: `MODE=report` by default; anything unexpected skips the item.

## Data safety (do not break)

- Never add a torrent that is not a strict file-list match.
- Always add **stopped** with `skip_checking=false` and force a recheck; start only at 100% progress.
  A twin that is not 100% must stay stopped, otherwise qBittorrent would download into the user's files.
  The ONE exception is the opt-in `VERIFY=spot` (0.4.0, owner decision): `spot_check` must hash sample
  pieces True against the files on disk before `skip_checking=true` is used, and the twin still starts
  only when qBittorrent reports 100%. A failed sample = never added; unreadable files = full recheck.
  Keep `full` the default.
- Never delete, move, rename or recheck the **source** torrent, and never write files on disk
  (`VERIFY=spot` only opens them read-only).
- `twinarr.db` is history only; schema changes are new `CREATE TABLE IF NOT EXISTS` / migration steps.

## Security

- Never hardcode credentials or private values (real IPs, host names, domains, keys, names, tracker
  names). Use placeholders like `tracker-a.example` / `192.0.2.10` in code, tests and docs.
- Every page except `/health`, the logo files, `/setup` and `/login` needs the login. Never store or log the password (only the PBKDF2 hash),
  keep the first-login insert atomic (one-row table), keep the Host check on `/setup`, keep the
  same-origin check on every POST, and never show API keys or tracker passkeys on a page.
- Outbound access needed: qBittorrent, the Torznab URLs, Prowlarr (optional). Never open a URL taken from an
  indexer answer without `download_allowed` (SSRF), and never trust forwarded headers from unlisted peers.

## Releases

Semantic versioning. Version lives in `VERSION` in `twinarr.py`. Steps: CHANGELOG `[Unreleased]` → new
version section, bump `VERSION`, commit, tag `vX.Y.Z`, GitHub release with the changelog section as notes.
