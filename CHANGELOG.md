# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.10] - 2026-12-23

### Fixed
- When the connection to qBittorrent broke right after a torrent was added, the new twin stayed stopped and unrecorded. Twinarr now
  looks whether it arrived and finishes it, as it already did after a timeout.

## [0.5.9] - 2026-12-22

### Fixed
- Settings: when Prowlarr did not answer while the page was opened but did when it was saved, all picked sites were
  cleared. They are kept now, and the page says so.
- Settings: a source tracker typed as a parent name (`example.org`) was replaced by the hosts seen that day at the next save,
  so torrents from its other hosts were no longer searched. The name stays as typed.
- `VERIFY=spot`: a result whose sample pieces differ from your files was counted as a match, and the other results of that
  search were not tried.

## [0.5.8] - 2026-12-22

### Added
- Container health check: `/health` now also checks the database (503 when it cannot be read).

### Fixed
- A run cut off by a restart is shown as "interrupted by a restart" instead of looking like a finished run.

### Security
- The example compose file runs the container read-only, without extra privileges and with capped logs. Add the same
  lines to your own compose file: `read_only` (needs the `tmpfs` line too), `cap_drop`,
  `security_opt`, `logging`. The container's user must own the data folder and `twinarr.db`.
- Every page is sent with a content security policy, `nosniff` and a referrer policy; forms sent without a fixed length are refused.
- `twinarr.db` is made readable by its owner only (a warning in the log when that is not possible).

### Docs
- Plain-English code comments, section by section (no code changes).

## [0.5.7] - 2026-12-16

### Added
- App logo: browser tab icon, iPhone home-screen icon, and the logo beside the name on the status and sign-in pages (served without a login).

## [0.5.6] - 2026-12-14

### Fixed
- One malformed `.torrent` from an indexer ended the whole daily run, and did so again every day. It is now skipped
  (logged, outcome `bad-torrent`) and the run goes on with the next result.
- A `.torrent` that qBittorrent refuses also ended the run. It is now logged (outcome `add-refused`) and tried again
  on the next run. qBittorrent being unreachable or giving an unknown answer still ends the run, as before, and a run
  in which every add (three or more) is refused is shown as failed.

### Security
- `VERIFY=spot`: a `.torrent` with no piece hashes passed the sample check without a single piece being compared.
  A `.torrent` whose number of hashes does not fit its size now gets qBittorrent's full check.

## [0.5.5] - 2026-12-09

### Security
- Torznab searches followed redirects to any host, so a target indexer could make Twinarr request any address on
  the LAN. A search may now be redirected only on the indexer's own host (like .torrent downloads).

## [0.5.4] - 2026-12-09

### Security
- The Prowlarr API key (an admin key) was sent to every indexer in `TARGETS` when `TORZNAB_APIKEY` was empty,
  including indexers on other hosts. It now goes only to URLs on `PROWLARR_URL`'s own host and port.
- The older `UI_PASSWORD` (basic auth) login had no attempt limit. Wrong passwords now count toward the same
  limit as the sign-in page (then 429 for 15 minutes); the right password is never counted.

## [0.5.3] - 2026-12-09

### Security
- The settings page pre-ticked any tracker whose name merely contained a source tracker name (`notexample.org`
  for `example.org`), so saving the page made it a source. It now uses the same whole-name/sub-domain match as
  the runs (`host_in`).

## [0.5.2] - 2026-12-09

### Security
- A search result's download link could point anywhere (any host, `file://`), and redirects were followed to any
  host, so a hostile or broken indexer could make Twinarr open URLs on your local network (SSRF). Downloads now
  need http/https on the host of the indexer that was searched, and every redirect is checked the same way.
  New setting `DOWNLOAD_HOSTS` (default empty) allows more hosts, e.g. for Prowlarr's per-indexer "Redirect" option.
- `SOURCE_TRACKERS` matched any part of a host name, so `source.example` also matched `notsource.example` and
  `source.example.attacker.test`. It now matches the whole host name or its subdomains.
- The sign-in cookie's `Secure` flag believed `X-Forwarded-Proto` from any client, and the cross-site check
  compared only host and port, not the scheme. `X-Forwarded-Proto` is now believed only from the new
  `TRUSTED_PROXIES` setting (default none), and the cross-site check compares scheme + host + port.
  All three found by a Codex review; each proven with a failing test first.

### Upgrade
- **Behind an https reverse proxy:** set `TRUSTED_PROXIES` to the proxy's address before updating, otherwise
  every form post (sign-in included) is refused as cross-site. The container log names the address to add.
- `SOURCE_TRACKERS` entries that are a piece of a host name (`tracker` for `tracker.example.org`) no longer
  match; use the host name or its parent domain. Trackers picked on the settings page are already full names.

## [0.5.1] - 2026-12-08

### Fixed
- Two sign-in attempts at the same moment could both pass the attempt limit; check and count are now one step.
- A form bigger than 64 KB was cut off and saved cut off (and the rest stayed on the connection); it is now
  refused with 413. Both found by a Codex review of the same login code in Leanarr.

## [0.5.0] - 2026-12-08

### Added
- **Built-in login.** Without `UI_PASSWORD`, the web page no longer runs open: on first start it asks you to create
  the admin login (user name + password of 12+ characters) and the first person to do so sets it. Everyone after
  that signs in. The password is stored only as a PBKDF2-SHA256 hash in `twinarr.db`; a signed cookie (HttpOnly,
  SameSite=Strict, Secure behind an https proxy) keeps you signed in for 30 days; **Sign out** in the menu signs out
  every browser. 10 sign-in attempts from one address without success lock it out for 15 minutes.
  `twinarr.py reset-login` removes the login (forgotten password).
- `/health` stays open for uptime monitors.

### Fixed
- The web server now drops a client that stops sending mid-request after 30 seconds, and a negative
  `Content-Length` no longer makes it wait for the connection to close.
- A `UI_PASSWORD` with non-ASCII characters made every request fail; it now works.

### Changed
- `UI_PASSWORD` still works as before (browser login box) and, when set, replaces the built-in login.
- `ALLOWED_HOSTS` now applies to the "create admin login" page, before the login exists.

### Upgrade
- After updating, open the page at once and create the login: until then, anyone on your network who opens
  it first could.

## [0.4.2] - 2026-12-08

### Security
- `VERIFY=spot` hashed sample pieces at positions that depend only on the piece count, so a hostile uploader could
  publish a twin that is correct only there. It was then added with `skip_checking`, and a later recheck would pull
  the uploader's data into the files your other torrent seeds. The pieces between the first and last are now a fresh
  random draw every time (test: a twin right only at the old positions now fails).
- A file path in a twin's `.torrent` that leaves the save folder (`/x`, `..`, empty parts) made the spot check read a
  file outside it. Such a twin now counts as "not the same data". Both found by Codebrief's weekly AI audit.

## [0.4.1] - 2026-12-08

### Security
- Without `UI_PASSWORD`, a web page using DNS rebinding (its own host name pointing at your server) could pass the
  same-origin check and change settings or start runs. The page now only answers under an IP address, `localhost`
  or a name in the new `ALLOWED_HOSTS`.

## [0.4.0] - 2026-11-27

### Added

- `VERIFY=spot` (opt-in; default stays `full`): Twinarr hashes 8 sample pieces of a matched twin against the files on disk. All match -> the twin is added with "skip hash check" and starts at once, so qBittorrent never re-reads a big file (a 35 GB recheck kept qBittorrent's API frozen for over an hour). A sample that differs -> not added, recorded as a mismatch. Files not readable -> the normal full check. Needs the data mounted read-only.
- `DATA_PATH_MAP` for `VERIFY=spot` when Twinarr sees the files under other paths than qBittorrent.

### Fixed

- A twin whose recheck was still queued (0%, not yet "checking") was judged 15 s later and wrongly tagged as a mismatch. Twinarr now waits up to 15 minutes for a requested check to actually run before it judges a 0% twin.

## [0.3.4] - 2026-11-26

### Fixed

- qBittorrent can stop answering its API for minutes while it hash-checks a big file, so every run failed with "timed out" part-way and later torrents were never searched. Twinarr now waits up to `QBIT_TIMEOUT` (300 s) per call and asks again (3 attempts) when qBittorrent is busy.
- A torrent add that timed out could still have been accepted, leaving a twin stopped at 0% with no seed limits, no data check and no record in Twinarr. Twinarr now waits for the twin to appear and finishes it (seed limits, recheck, record); an add is never sent twice.
- Seed limits sent while qBittorrent was busy could be lost. They are now read back and sent once more if they did not stick.

### Added

- `QBIT_TIMEOUT` setting (seconds per qBittorrent call, default 300).

## [0.3.3] - 2026-11-24

### Fixed

- A run that failed part-way (for example a request that timed out) skipped the step that starts verified twins, so twins it had already added sat stopped ("Completed") until the next day's run. The settle step now also runs after a failed run.

## [0.3.2] - 2026-11-23

### Fixed

- A twin whose data check never ran (the recheck request was lost when qBittorrent restarted or was too busy to answer) showed 0% and was marked a mismatch for good, so it was never seeded or added again. A twin below 100% now gets one more recheck before it counts as a mismatch; a real mismatch still stays stopped.

## [0.3.1] - 2026-11-23

### Fixed

- qBittorrent 5.1+ answers a torrent add with JSON (`success_count` ...) instead of `Ok.`; Twinarr took that as a refusal and stopped the run, leaving the new twin stopped and unchecked.

## [0.3.0] - 2026-11-21

### Added
- New twins get the seed limits of the Prowlarr indexer they came from (seed ratio, seed time, and
  pack seed time when the twin has more than one video file), so qBittorrent stops them at that
  site's rule instead of the global limit. Values left empty in Prowlarr use qBittorrent's global
  limit. Targets that are not Prowlarr indexers keep the global limits.

## [0.2.0] - 2026-11-21

### Added
- Web page on port 8383 (`UI_PORT`): next/last run, **Run now**, added twins with status, run history.
- Settings page: daily run time, report/inject mode, pick the main tracker(s) from the trackers in
  qBittorrent and the reseed-to sites from your Prowlarr indexers (`PROWLARR_URL`, `PROWLARR_APIKEY`).
  Saved values are stored in `twinarr.db` and override the environment.
- Optional `UI_PASSWORD` (HTTP basic auth); form posts from other sites are refused.
- `runs` table: every run with its counts or error.

### Changed
- `SOURCE_TRACKERS` and `TARGETS` are no longer required at start-up; an unconfigured Twinarr shows
  "Not set up" instead of exiting.
- Target names are compared without regard to case.

## [0.1.0] - 2026-11-21

### Added
- First public release: daily search of every torrent seeding from your source trackers on your
  Torznab target indexers, strict file-by-file matching, report and inject modes, data check before
  seeding (mismatches stay stopped), SQLite search history, `status` command.

[Unreleased]: https://github.com/H0m3Lab/twinarr/compare/v0.5.10...HEAD
[0.5.8]: https://github.com/H0m3Lab/twinarr/compare/v0.5.7...v0.5.8
[0.5.6]: https://github.com/H0m3Lab/twinarr/compare/v0.5.5...v0.5.6
[0.5.5]: https://github.com/H0m3Lab/twinarr/compare/v0.5.4...v0.5.5
[0.5.4]: https://github.com/H0m3Lab/twinarr/compare/v0.5.3...v0.5.4
[0.5.3]: https://github.com/H0m3Lab/twinarr/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/H0m3Lab/twinarr/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/H0m3Lab/twinarr/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/H0m3Lab/twinarr/compare/v0.4.2...v0.5.0
[0.4.2]: https://github.com/H0m3Lab/twinarr/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/H0m3Lab/twinarr/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/H0m3Lab/twinarr/compare/v0.3.4...v0.4.0
[0.3.4]: https://github.com/H0m3Lab/twinarr/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/H0m3Lab/twinarr/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/H0m3Lab/twinarr/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/H0m3Lab/twinarr/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/H0m3Lab/twinarr/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/H0m3Lab/twinarr/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/H0m3Lab/twinarr/releases/tag/v0.1.0
