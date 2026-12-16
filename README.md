<p align="center"><img src="docs/logo.svg" alt="Twinarr logo" width="120"></p>

# Twinarr

**Seed the torrents you already have on more trackers, without downloading anything.**

You grab a release from one tracker. Often the exact same release, with the same files, is also on
your other trackers. Seeding it there too earns upload credit for data you already have on disk.

Every day Twinarr:

1. lists the completed torrents qBittorrent is **seeding** from your **source** trackers,
2. searches your **target** indexers (any Torznab feed, e.g. through Prowlarr) for each one,
3. downloads only the `.torrent` file of results with the same size and compares the file list:
   **same file names, same sizes**, or it is not a match,
4. adds each match to qBittorrent **stopped**, pointing at the files you already have, and forces a
   data check,
5. starts it only if the check says 100%. Anything else stays stopped and gets the tag
   `twinarr-mismatch`, so qBittorrent never downloads a single byte.
   With `VERIFY=spot`, Twinarr hashes 8 sample pieces against your files itself instead; if they all
   match, the twin is added with "skip hash check" and starts at once (see below).
6. gives the twin the seed limits of the Prowlarr indexer it came from (seed ratio, seed time, pack seed
   time), so qBittorrent stops it at that site's rule. Empty values, and targets that aren't Prowlarr
   indexers, use qBittorrent's global limits.

Every seeding torrent is searched again every day, however old it is. If a twin is uploaded weeks
after your grab, the next daily run finds it. Torrents already in qBittorrent (added by Twinarr, by
another tool or by hand) are recognized by their info-hash and skipped from then on.

Twinarr is one Python file, standard library only, with a small SQLite history and a built-in
web page (port 8383):

- **Status:** next and last run, a **Run now** button, every twin it added (site, status) and the run
  history.
- **Settings:** the daily run time, report or inject mode, and the sites. **Main** lists the trackers
  your qBittorrent torrents come from (with counts): tick the one(s) you download from. **Reseed to**
  lists your Prowlarr indexers: tick the sites to look for twins on.

## Install

```bash
git clone https://github.com/H0m3Lab/twinarr.git && cd twinarr
cp docker-compose.example.yml docker-compose.yml   # adjust paths, network, TZ
cp .env.example .env                               # trackers, indexers, qBittorrent login
docker compose up -d --build
docker compose logs -f twinarr
```

Open `http://<server>:8383`. The first time, it asks you to **create the admin login** (user name +
password, at least 12 characters): the first person to open the page sets it, so do this right after the
first start. After that the page asks everyone to sign in. Then pick your sites on **Settings** and press
**Run now** on the status page. It starts in **report mode**: it searches and logs `MATCH ...` lines but adds nothing. From the
command line:

```bash
docker compose run --rm twinarr once
docker compose run --rm twinarr status   # searches by outcome, twins by status
```

When the matches look right, switch the mode to **inject** on the settings page.

Forgot the password? `docker compose exec twinarr python twinarr.py reset-login` removes the login; the next
person to open the page creates a new one.

Values saved on the settings page (run time, mode, main trackers, reseed-to sites) are stored in
`twinarr.db` and win over the environment variables below, which are the starting defaults.

### Requirements

- qBittorrent 4.4 or newer with the WebUI on (tested on 5.x).
- Twinarr reaches qBittorrent and your indexers over the network. It does **not** need your media
  mounted: the new torrent uses the source torrent's save path, and qBittorrent reads the files.
  Only `VERIFY=spot` reads files, and then only read-only.
- Your qBittorrent default content layout should be **Original** (the default). Twinarr compares
  paths the way qBittorrent lists them.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `PROWLARR_URL` / `PROWLARR_APIKEY` | empty | Lets the settings page list your Prowlarr indexers to reseed to |
| `UI_PORT` | `8383` | Web page port |
| `UI_PASSWORD` | empty | Older setups: if set, the browser's own login box asks for it (any user name) instead of the built-in login. Leave empty to use the built-in login (created on first start) |
| `ALLOWED_HOSTS` | empty | Host names the "create admin login" page may be opened under before the login exists (IP addresses and `localhost` always work; other names are refused, so a DNS-rebinding web page cannot claim it) |
| `MODE` | `report` | `report` = log matches only; `inject` = add them to qBittorrent |
| `SOURCE_TRACKERS` | empty | Announce host names, comma separated; a parent domain also matches its subdomains (`example.org` matches `tracker.example.org`, never `notexample.org`). Seeding torrents from these get searched |
| `TARGETS` | empty | `name\|torznab_url`, comma separated. The indexers to search, if you don't pick them from Prowlarr |
| `TORZNAB_APIKEY` | empty | Added as `apikey=` to every Torznab request (e.g. your Prowlarr API key) |
| `DOWNLOAD_HOSTS` | empty | `.torrent` files are only downloaded from the host of the indexer that was searched (Prowlarr and Jackett links point at themselves), redirects included. Extra host names allowed for downloads, comma separated (subdomains included), e.g. when Prowlarr's per-indexer "Redirect" option sends downloads to the tracker, or Prowlarr's links use another name than `PROWLARR_URL` |
| `TRUSTED_PROXIES` | empty | IP addresses or networks (`192.0.2.10`, `198.51.100.0/24`) of reverse proxies whose `X-Forwarded-Proto` header is believed. Needed when you open Twinarr through an https reverse proxy: without it the sign-in cookie is not marked Secure and form posts are refused as cross-site. Empty = the header is ignored |
| `QBIT_URL` | `http://qbittorrent:8080` | qBittorrent WebUI |
| `QBIT_USER` / `QBIT_PASS` | empty | WebUI login. Leave empty if the WebUI skips auth for Twinarr's network |
| `RUN_AT` | `03:30` | Daily run time, container local time (`TZ`) |
| `SEARCH_DELAY` | `30` | Seconds between searches |
| `TAG` | `twinarr` | Tag on every added torrent; failed checks get `<TAG>-mismatch` |
| `INJECT_CATEGORY` | empty | Category for added torrents. Empty = same category as the source torrent |
| `CHECK_TIMEOUT` | `1800` | Seconds to wait for data checks after a run; leftovers are settled on the next run |
| `VERIFY` | `full` | `full` = qBittorrent checks all data before a twin starts; `spot` = Twinarr checks 8 sample pieces and starts matching twins without a full re-read (needs the data mounted read-only, see "How matching works") |
| `DATA_PATH_MAP` | empty | Only for `VERIFY=spot` when Twinarr sees the files under other paths than qBittorrent: `/qbit/path=/twinarr/path`, comma separated |
| `QBIT_TIMEOUT` | `300` | Seconds to wait for each qBittorrent answer; a call that times out is tried 3 times (qBittorrent can stop answering for minutes while it checks a big file) |
| `DATA_DIR` | `/data` | Where `twinarr.db` lives |
| `LOG_LEVEL` | `INFO` | Python log level |

Example `.env` with two targets through Prowlarr:

```ini
SOURCE_TRACKERS=tracker-a.example
TARGETS=tracker-b|http://prowlarr:9696/2/api,tracker-c|http://prowlarr:9696/3/api
TORZNAB_APIKEY=your-prowlarr-api-key
```

## How matching works

- The search query is the release name cut down to `Title S01E02`, `Title S01` or `Title 2024`,
  because indexers match words, not full release names.
- Results whose size is more than 1% off are skipped without downloading anything.
- For the rest, the `.torrent` is fetched and its files (BEP 47 padding files ignored) must equal the
  source torrent's files exactly: same relative paths, same sizes.
- `VERIFY=full` (default): qBittorrent's own data check is the final word; it must reach 100% before
  the twin starts.
- `VERIFY=spot`: qBittorrent can stop answering its API for many minutes while it re-reads a big file
  (seen with a 35 GB remux on an Unraid user share). With `spot`, Twinarr reads 8 sample pieces (first,
  last and spread between) from the files on disk and compares them with the new `.torrent`'s piece
  hashes. All match -> added with skip_checking and started, no full re-read. One differs -> not added,
  recorded as a mismatch. Files not readable -> the normal full check. Needs the data mounted
  **read-only** in the Twinarr container at the paths qBittorrent uses (or `DATA_PATH_MAP`).
  Trade-off: only samples are compared. A twin with the same names and byte sizes but different data
  elsewhere would seed bad pieces, and a later forced recheck of it could download into your files.
  Strict name + size matching makes that very unlikely; choose `full` if you want certainty.

## Be a good citizen

Searching every seeding torrent daily is more API traffic than once-and-done tools make. Keep
`SEARCH_DELAY` at 30 seconds or more, and check that your trackers allow automated searches and
cross-seeding. Most do. Some limit API calls per day.

## Troubleshooting

- **The page says "Not set up"**: no main tracker or no reseed-to site is picked yet. Open Settings.
- **Settings shows "Could not read Prowlarr"**: check `PROWLARR_URL` (reachable from the container)
  and `PROWLARR_APIKEY` (Prowlarr → Settings → General).
- **`qBittorrent login failed`**: check `QBIT_USER` / `QBIT_PASS`, and that `QBIT_URL` is reachable
  from the container's network.
- **`0 torrents seeding from source trackers`**: `SOURCE_TRACKERS` is matched against the announce
  **host name** only (never the path or passkey). Look at a torrent's Trackers tab in qBittorrent and
  use that host, or its parent domain. Pieces of a name (`tracker` for `tracker.example.org`) no longer
  match since 0.5.2.
- **`could not read ... not the indexer's host`**: the search result's download link (or a redirect)
  points at another host than the indexer. If that host is right, add it to `DOWNLOAD_HOSTS`.
- **"cross-site request refused" behind an https reverse proxy**: add the proxy's address (as Twinarr
  sees it; the container log names it) to `TRUSTED_PROXIES`.
- **`search failed ... torznab error 100`**: wrong API key. Put it in `TORZNAB_APIKEY` or in the
  `TARGETS` URLs, not both.
- **A twin stays stopped with tag `twinarr-mismatch`**: the data check did not reach 100%, so the files
  on disk differ from that torrent. Remove it in qBittorrent **without deleting files**. Twinarr
  remembers it and never adds that torrent again.

## Releases and contributing

Changes are listed in [CHANGELOG.md](CHANGELOG.md); releases are tagged `vX.Y.Z`. Issues and pull
requests are welcome; see the
[contribution guide](https://github.com/H0m3Lab/.github/blob/main/CONTRIBUTING.md). Report security
problems privately through the **Security** tab.

## License

MIT. See [LICENSE](LICENSE).
