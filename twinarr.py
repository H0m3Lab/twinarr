#!/usr/bin/env python3
"""Twinarr - seed the same torrent on more trackers, without downloading anything.

Every day Twinarr lists the torrents qBittorrent is seeding from your *source* trackers,
searches your *target* Torznab indexers for the identical release, and adds each exact
match to qBittorrent pointing at the files you already have. qBittorrent verifies the
data before anything seeds (or, with VERIFY=spot, Twinarr hashes sample pieces itself). Python standard library only.

By H0m3Lab - MIT license.
"""

import argparse
import base64
import hashlib
import hmac
import html
import http.cookiejar
import http.cookies
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.5.6"
USER_AGENT = f"Twinarr/{VERSION}"
SEEDING_STATES = {"uploading", "stalledUP", "forcedUP", "queuedUP"}
CHECKING_STATES = {"checkingUP", "checkingDL", "checkingResumeData", "moving", "allocating", "metaDL"}
TORZNAB_NS = "{http://torznab.com/schemas/2015/feed}"
VIDEO_EXT = re.compile(r"\.(mkv|mp4|m4v|avi|ts|m2ts|wmv|mov|mpe?g)$", re.I)

log = logging.getLogger("twinarr")


# --------------------------------------------------------------------------- config

def env(name, default=""):
    return os.environ.get(name, default).strip()


def parse_targets(raw):
    """TARGETS = "name|torznab_url, name|torznab_url" -> [(name, url)]."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "|" not in part:
            raise ValueError(f"TARGETS entry needs 'name|url': {part!r}")
        name, url = part.split("|", 1)
        name, url = name.strip(), url.strip()
        if not name or not url.startswith(("http://", "https://")):
            raise ValueError(f"bad TARGETS entry: {part!r}")
        out.append((name, url))
    return out


def parse_path_map(raw):
    """DATA_PATH_MAP = "/qbit/path=/twinarr/path, ..." -> [(qbit_prefix, local_prefix)], longest first."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"DATA_PATH_MAP entry needs 'qbit_path=local_path': {part!r}")
        a, b = (x.strip().rstrip("/") for x in part.split("=", 1))
        out.append((a, b))
    return sorted(out, key=lambda p: -len(p[0]))


def map_path(path, path_map):
    """qBittorrent's path for a file -> the same file as Twinarr sees it."""
    for a, b in path_map:
        if path == a or path.startswith(a + "/"):
            return b + path[len(a):]
    return path


def parse_networks(raw):
    """TRUSTED_PROXIES = "192.0.2.10, 198.51.100.0/24" -> [ip_network]. Bad entries are skipped with a warning."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            log.warning("TRUSTED_PROXIES: %r is not an IP address or network, ignored", part)
    return out


def peer_trusted(addr, networks):
    """True when the connecting address is in TRUSTED_PROXIES (IPv4-mapped IPv6 counts as IPv4).
    Proven: tests WebLogin.test_trusted_proxies_setting."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in n for n in networks)


def valid_time(s):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s or "")
    return bool(m) and int(m.group(1)) < 24 and int(m.group(2)) < 60


class Config:
    """Environment first; values saved on the web settings page (``saved``) win."""

    def __init__(self, saved=None):
        saved = saved or {}
        self.mode = (saved.get("mode") or env("MODE", "report")).lower()
        if self.mode not in ("report", "inject"):
            raise ValueError("MODE must be 'report' or 'inject'")
        self.qbit_url = env("QBIT_URL", "http://qbittorrent:8080").rstrip("/")
        self.qbit_user = env("QBIT_USER")
        self.qbit_pass = env("QBIT_PASS")
        self.prowlarr_url = env("PROWLARR_URL").rstrip("/")
        self.prowlarr_key = env("PROWLARR_APIKEY")
        src = saved["sources"] if "sources" in saved else env("SOURCE_TRACKERS")
        self.sources = [s.strip().lower() for s in src.split(",") if s.strip()]
        self.apikey = env("TORZNAB_APIKEY")
        if "targets" in saved and self.prowlarr_url:
            # [{"id": 2, "name": "..."}] picked from Prowlarr on the settings page
            self.targets = [(t["name"], f"{self.prowlarr_url}/{int(t['id'])}/api")
                            for t in json.loads(saved["targets"])]
            self.apikey = self.prowlarr_key  # guard:allow (attribute, no value)
        else:
            self.targets = parse_targets(env("TARGETS"))
        self.run_at = saved.get("run_at") or env("RUN_AT", "03:30")
        if not valid_time(self.run_at):
            raise ValueError("RUN_AT must be HH:MM")
        self.delay = float(env("SEARCH_DELAY", "30"))
        self.tag = env("TAG", "twinarr")
        self.category = env("INJECT_CATEGORY")  # empty = same category as the source torrent
        self.check_timeout = int(env("CHECK_TIMEOUT", "1800"))
        # qBittorrent can stop answering for minutes while it hash-checks a big file
        self.qbit_timeout = int(env("QBIT_TIMEOUT", "300"))
        # full (default) = qBittorrent checks all the data before a twin starts.
        # spot = Twinarr hashes a few sample pieces itself (needs the data mounted read-only); if they
        # match, the twin is added with "skip hash check" and starts at once, so qBittorrent never
        # re-reads a big file (it can stop answering for minutes while it does).
        self.verify = env("VERIFY", "full").lower()
        if self.verify not in ("spot", "full"):
            raise ValueError("VERIFY must be 'spot' or 'full'")
        self.path_map = parse_path_map(env("DATA_PATH_MAP"))
        self.data_dir = env("DATA_DIR", "/data")
        self.ui_port = int(env("UI_PORT", "8383"))
        self.ui_password = env("UI_PASSWORD")
        # without a UI password: extra host names the page may be opened under (IPs and localhost always work)
        self.allowed_hosts = [h.strip().lower() for h in env("ALLOWED_HOSTS", "").split(",") if h.strip()]
        # .torrent downloads come only from the host of the indexer that was searched; these extra host
        # names (and their subdomains) are allowed too, for indexers whose links point elsewhere
        self.download_hosts = [h.strip().lower() for h in env("DOWNLOAD_HOSTS", "").split(",") if h.strip()]
        # reverse proxies whose X-Forwarded-Proto is believed (IPs or networks); default none, so no
        # client can make Twinarr think it was opened over https
        self.trusted_proxies = parse_networks(env("TRUSTED_PROXIES"))

    def key_for(self, url):
        """API key for one Torznab URL. TORZNAB_APIKEY is the user's own choice for every target. The Prowlarr
        admin key goes only to URLs on PROWLARR_URL's own scheme + host + port, never to another indexer
        listed in TARGETS (2026-12-09 Claude audit). Proven: tests Config.test_prowlarr_key_stays_on_prowlarr."""
        if self.apikey:
            return self.apikey
        if not (self.prowlarr_url and self.prowlarr_key):
            return ""
        try:
            a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(self.prowlarr_url)
            same = (a.scheme.lower(), a.hostname, a.port) == (b.scheme.lower(), b.hostname, b.port)
        except ValueError:
            return ""
        return self.prowlarr_key if same else ""

    def problems(self):
        out = []
        if not self.sources:
            out.append("no main (source) tracker picked")
        if not self.targets:
            out.append("no reseed-to (target) indexer picked")
        return out


# --------------------------------------------------------------------------- bencode

def bdecode(data):
    """Decode bencoded bytes. Returns (value, info_bytes) where info_bytes is the raw
    top-level 'info' dict (needed for the info-hash), or None."""
    info_span = []

    def dec(i, depth):
        c = data[i:i + 1]
        if c == b"i":
            end = data.index(b"e", i)
            return int(data[i + 1:end]), end + 1
        if c == b"l":
            i += 1
            out = []
            while data[i:i + 1] != b"e":
                v, i = dec(i, depth + 1)
                out.append(v)
            return out, i + 1
        if c == b"d":
            i += 1
            out = {}
            while data[i:i + 1] != b"e":
                k, i = dec(i, depth + 1)
                start = i
                v, i = dec(i, depth + 1)
                if depth == 0 and k == b"info":
                    info_span.append((start, i))
                out[k] = v
            return out, i + 1
        if c.isdigit():
            colon = data.index(b":", i)
            n = int(data[i:colon])
            start = colon + 1
            if start + n > len(data):
                raise ValueError("truncated string")
            return data[start:start + n], start + n
        raise ValueError(f"bad bencode at {i}")

    value, end = dec(0, 0)
    if end != len(data):
        raise ValueError("trailing data after bencode")
    info = data[info_span[0][0]:info_span[0][1]] if info_span else None
    return value, info


def _text(b):
    return b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)


def torrent_files(meta):
    """Files of a decoded .torrent as {relative/path: size}, the same way qBittorrent
    lists them with the 'Original' content layout."""
    info = meta[b"info"]
    name = _text(info.get(b"name.utf-8", info[b"name"]))
    if b"files" not in info:
        return {name: int(info[b"length"])}
    out = {}
    for f in info[b"files"]:
        parts = f.get(b"path.utf-8", f[b"path"])
        # BEP 47 padding files are not real data
        if f.get(b"attr", b"").find(b"p") >= 0 or (parts and _text(parts[-1]).startswith(".pad")):
            continue
        out["/".join([name] + [_text(p) for p in parts])] = int(f[b"length"])
    return out


def infohash(info_bytes):
    return hashlib.sha1(info_bytes).hexdigest()


# --------------------------------------------------------------------------- spot check

SPOT_PIECES = 8  # sample pieces read per twin: first, last and random ones in between (new draw every time)
REFUSED_LIMIT = 3  # this many refused adds and none accepted = the run counts as failed
RECHECK_GRACE = 900  # seconds a just-requested recheck may sit queued before 0% counts as a result


def piece_plan(meta):
    """(piece_length, [sha1 per piece], [(relative/path or None for padding, length)]) in torrent order."""
    info = meta[b"info"]
    raw = info[b"pieces"]
    hashes = [raw[i:i + 20] for i in range(0, len(raw), 20)]
    name = _text(info.get(b"name.utf-8", info[b"name"]))
    if b"files" not in info:
        return int(info[b"piece length"]), hashes, [(name, int(info[b"length"]))]
    files = []
    for f in info[b"files"]:
        parts = f.get(b"path.utf-8", f[b"path"])
        pad = f.get(b"attr", b"").find(b"p") >= 0 or (parts and _text(parts[-1]).startswith(".pad"))
        files.append((None if pad else "/".join([name] + [_text(p) for p in parts]), int(f[b"length"])))
    return int(info[b"piece length"]), hashes, files


def spot_pieces(n, count=SPOT_PIECES):
    """Which pieces to hash: first, last and a fresh random draw in between. Random on purpose: fixed sample
    positions let a hostile uploader make a twin that is right only where Twinarr looks (it is then added
    unchecked, and a later recheck would pull the uploader's data into the shared files)."""
    if n <= count:
        return list(range(n))
    return sorted({0, n - 1} | set(secrets.SystemRandom().sample(range(1, n - 1), count - 2)))


def safe_rel(rel):
    """A file path from a .torrent is used only if it stays inside the save folder (no /x, no .., no empty part)."""
    parts = rel.split("/")
    return not rel.startswith("/") and all(p not in ("", ".", "..") for p in parts) and "\\" not in rel


def read_piece(base, files, plen, idx):
    """The bytes of piece ``idx`` read from the files under ``base`` (padding = zero bytes)."""
    start = idx * plen
    end = min(start + plen, sum(length for _, length in files))
    out, off = bytearray(), 0
    for rel, length in files:
        fs, fe = off, off + length
        off = fe
        if fe <= start or fs >= end:
            continue
        a, b = max(start, fs) - fs, min(end, fe) - fs
        if rel is None:
            out += bytes(b - a)
            continue
        with open(os.path.join(base, rel), "rb") as fh:
            fh.seek(a)
            chunk = fh.read(b - a)
        if len(chunk) != b - a:
            raise OSError(f"short read in {rel}")
        out += chunk
    return bytes(out)


def spot_check(meta, save_path, path_map=(), count=SPOT_PIECES):
    """Hash a few sample pieces of the new .torrent against the files already on disk.

    True = every sample matches, False = a sample differs (not the same data),
    None = the files can't be read here (not mounted, other size) -> let qBittorrent check."""
    base = map_path(save_path.rstrip("/"), path_map)
    try:
        plen, hashes, files = piece_plan(meta)
        if any(rel is not None and not safe_rel(rel) for rel, _ in files):
            return False                                   # a path that leaves the save folder: never the same data
        # Broken piece data (no hashes, or not one per piece) proves nothing: without this, an empty list "matched"
        if not hashes or plen <= 0 or len(hashes) != -(-sum(length for _, length in files) // plen):
            return None
        for rel, length in files:
            if rel is not None and os.path.getsize(os.path.join(base, rel)) != length:
                return None
        for i in spot_pieces(len(hashes), count):
            if hashlib.sha1(read_piece(base, files, plen, i)).digest() != hashes[i]:
                return False
    except Exception:  # unreadable files or a malformed .torrent: undecided, so never added unchecked
        return None
    return True


# --------------------------------------------------------------------------- matching

def norm_path(p):
    return p.replace("\\", "/").strip("/")


def files_match(source_files, candidate_files):
    """Strict: identical set of relative paths with identical sizes."""
    a = {norm_path(k): v for k, v in source_files.items()}
    b = {norm_path(k): v for k, v in candidate_files.items()}
    return bool(a) and a == b


def search_query(name):
    """Indexers match words, not full release names. Cut the name down to
    'Title S01E02' / 'Title S01' for TV and 'Title 2024' for movies; the strict file
    check does the real matching."""
    s = re.sub(r"\.(mkv|mp4|avi|m4v|ts|wmv|iso)$", "", name, flags=re.I)
    s = re.sub(r"[._]+", " ", s).strip()
    m = re.search(r"\b(S\d{1,2}(?:E\d{1,3})?)\b", s, flags=re.I)
    if m:
        return (s[:m.start()].strip() + " " + m.group(1).upper()).strip()
    for m in re.finditer(r"\b(19\d{2}|20\d{2})\b", s):
        if m.start() > 0:  # a year at the very start is part of the title
            return s[:m.end()].strip()
    return " ".join(s.split()[:6])


def is_ip(s):
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def host_in(host, names):
    """True when ``host`` is one of ``names`` or a subdomain of one (tracker.example.org is in example.org).
    Whole labels only: notexample.org and example.org.attacker.test are NOT in example.org, and IP
    addresses match only exactly. Proven: tests Matching.test_tracker_matches_whole_host_names and
    DownloadHosts.test_rule."""
    host = (host or "").lower()
    if not host:
        return False
    for n in names:
        n = (n or "").strip().lower()
        if not n:
            continue
        if host == n:
            return True
        if not is_ip(host) and not is_ip(n) and host.endswith("." + n):
            return True
    return False


def tracker_matches(tracker_urls, sources):
    """True when one of the announce URLs is on a source tracker. Only the host name is compared
    (never the path or passkey), as a whole name or parent domain (see host_in)."""
    hosts = []
    for u in tracker_urls:
        try:
            hosts.append((urllib.parse.urlsplit(u).hostname or "").lower())
        except ValueError:
            continue
    return any(host_in(h, sources) for h in hosts)


def size_close(a, b, tolerance=0.01):
    return a > 0 and b > 0 and abs(a - b) <= a * tolerance


# --------------------------------------------------------------------------- HTTP

def http_get(url, timeout=60, max_bytes=20 * 1024 * 1024, opener=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with (opener.open if opener else urllib.request.urlopen)(req, timeout=timeout) as r:
        return r.read(max_bytes + 1)[:max_bytes + 1]


# --- .torrent downloads: where a link from a Torznab answer may point ---
# The download link comes from the indexer's answer, i.e. from outside. Without this check a hostile or
# broken indexer could make Twinarr open any URL (file://, the router, other containers: SSRF).
# Prowlarr and Jackett hand out links on their own host (http://prowlarr:9696/<id>/download?...), so the
# rule is: http/https only, and the host must be the searched indexer's host or a DOWNLOAD_HOSTS entry.
# Every redirect is checked by the same rule. Proven: tests DownloadHosts.

class MagnetRedirect(Exception):
    pass


def download_allowed(url, index_url, extra_hosts=()):
    """True when ``url`` is http(s) on the host of ``index_url`` or on a DOWNLOAD_HOSTS name."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        index_host = urllib.parse.urlsplit(index_url).hostname or ""
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and host_in(host, [index_host, *extra_hosts])


def link_host(url):
    """The host name of a link, for log lines (never the whole URL: it can carry a passkey)."""
    try:
        return urllib.parse.urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to an allowed host; a magnet redirect means "no .torrent here"."""

    def __init__(self, index_url, extra_hosts):
        super().__init__()
        self.index_url, self.extra_hosts = index_url, extra_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if newurl.startswith("magnet:"):
            raise MagnetRedirect(newurl)
        if not download_allowed(newurl, self.index_url, self.extra_hosts):
            raise ValueError(f"download redirected to host {link_host(newurl)!r}, which is not the indexer's "
                             "host (add it to DOWNLOAD_HOSTS if it is right)")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_torrent(url, index_url, extra_hosts=(), timeout=60):
    """Download a .torrent from a search result link. Refuses links and redirects that leave the
    indexer's host (see the section comment above); raises ValueError for anything that is not a .torrent."""
    if not download_allowed(url, index_url, extra_hosts):
        raise ValueError(f"download link on host {link_host(url)!r}, which is not the indexer's host "
                         "(add it to DOWNLOAD_HOSTS if it is right)")
    opener = urllib.request.build_opener(_CheckedRedirect(index_url, extra_hosts))
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with opener.open(req, timeout=timeout) as r:
        data = r.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024 or not data.startswith(b"d"):
        raise ValueError("not a .torrent file")
    return data


def redact(url):
    return re.sub(r"(apikey|passkey|key|token)=[^&]+", r"\1=***", url, flags=re.I)


# --------------------------------------------------------------------------- Torznab

def parse_torznab(xml_bytes):
    """-> [{'title', 'size', 'link'}]"""
    root = ET.fromstring(xml_bytes)
    err = root if root.tag == "error" else root.find("error")
    if err is not None:
        raise RuntimeError(f"torznab error {err.get('code')}: {err.get('description')}")
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        size = 0
        enc = item.find("enclosure")
        link = (item.findtext("link") or "").strip()
        if enc is not None:
            link = enc.get("url") or link
            size = int(enc.get("length") or 0)
        for attr in item.findall(f"{TORZNAB_NS}attr"):
            if attr.get("name") == "size":
                size = int(attr.get("value") or 0)
        size = size or int(item.findtext("size") or 0)
        if link:
            out.append({"title": title, "size": size, "link": link})
    return out


def torznab_search(base_url, apikey, query):
    params = {"t": "search", "q": query}
    if apikey:
        params["apikey"] = apikey
    sep = "&" if "?" in base_url else "?"
    # a search may be redirected only on the indexer's own host (Claude audit 2026-12-09: a target could send
    # Twinarr to any LAN address). Proven: tests DownloadHosts.test_search_redirect_stays_on_indexer
    opener = urllib.request.build_opener(_CheckedRedirect(base_url, ()))
    return parse_torznab(http_get(base_url + sep + urllib.parse.urlencode(params), opener=opener))


# --------------------------------------------------------------------------- qBittorrent

def add_accepted(body):
    """True when qBittorrent accepted /torrents/add.

    4.x answers "Ok." (older 5.x an empty body); newer 5.x answers JSON like
    {"success_count":1,"failure_count":0,"pending_count":0,"added_torrent_ids":[...]}.
    """
    body = (body or b"").strip()
    if body in (b"Ok.", b""):
        return True
    try:
        res = json.loads(body)
    except ValueError:
        return False
    return (isinstance(res, dict) and not res.get("failure_count")
            and (res.get("success_count", 0) + res.get("pending_count", 0)) > 0)


def add_refused(body):
    """True when qBittorrent clearly did not take the torrent: "Fails." (4.x) or JSON that counts only failures.
    Any other unexpected answer is not a refusal: the torrent may be in, so the run must stop and say so."""
    body = (body or b"").strip()
    if body == b"Fails.":
        return True
    try:
        res = json.loads(body)
    except ValueError:
        return False
    return (isinstance(res, dict) and bool(res.get("failure_count"))
            and not res.get("success_count") and not res.get("pending_count"))


def is_timeout(e):
    """True for a request that timed out (raised directly or wrapped in a URLError)."""
    return isinstance(e, TimeoutError) or (isinstance(e, urllib.error.URLError)
                                           and isinstance(e.reason, TimeoutError))


class AddRefused(RuntimeError):
    """qBittorrent answered, but does not want this .torrent (e.g. it finds it invalid)."""


class QBit:
    RETRIES = 3  # attempts per request when qBittorrent is too busy to answer

    def __init__(self, url, user, password, timeout=300):
        self.url = url
        self.timeout = timeout
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.user, self.password = user, password
        if user:
            self.login()

    def login(self):
        body = urllib.parse.urlencode({"username": self.user, "password": self.password}).encode()
        req = urllib.request.Request(self.url + "/api/v2/auth/login", data=body,
                                     headers={"Referer": self.url, "User-Agent": USER_AGENT})
        with self.opener.open(req, timeout=self.timeout) as r:
            body = r.read().strip()
        # qBittorrent 4.x answers "Ok.", 5.x answers 204 with an empty body; both set the SID cookie
        if body not in (b"Ok.", b"") or not any(c.name.endswith("SID") or "SID_" in c.name for c in self.jar):
            raise RuntimeError("qBittorrent login failed (check QBIT_USER / QBIT_PASS)")

    def _req(self, path, data=None, headers=None, raw=False, retry=True):
        """One API call. A timed-out call is tried again (RETRIES attempts) unless retry=False:
        qBittorrent stops answering while it hash-checks, which is not an error."""
        h = {"Referer": self.url, "User-Agent": USER_AGENT}
        h.update(headers or {})
        if isinstance(data, dict):
            data = urllib.parse.urlencode(data).encode()
        attempts = self.RETRIES if retry else 1
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(self.url + path, data=data, headers=h)
            try:
                with self.opener.open(req, timeout=self.timeout) as r:
                    body = r.read()
                break
            except Exception as e:
                if not is_timeout(e) or attempt == attempts:
                    raise
                log.warning("qBittorrent did not answer %s within %ss (busy?), trying again (%d/%d)",
                            path, self.timeout, attempt + 1, attempts)
                time.sleep(10)
        return body if raw else (json.loads(body) if body.strip() else None)

    def wait_for(self, h, seconds):
        """The torrent's info once qBittorrent lists it, or None after `seconds`."""
        deadline = time.time() + seconds
        while True:
            found = self.torrents(h)
            if found:
                return found[0]
            if time.time() > deadline:
                return None
            time.sleep(15)

    def torrents(self, hashes=None):
        q = "?" + urllib.parse.urlencode({"hashes": hashes}) if hashes else ""
        return self._req("/api/v2/torrents/info" + q)

    def trackers(self, h):
        return [t["url"] for t in self._req("/api/v2/torrents/trackers?hash=" + h)
                if t.get("url", "").startswith(("http", "udp"))]

    def files(self, h):
        return {f["name"]: int(f["size"]) for f in self._req("/api/v2/torrents/files?hash=" + h)}

    def add_stopped(self, torrent_bytes, savepath, category, tags, skip_checking=False):
        boundary = uuid.uuid4().hex
        fields = {"savepath": savepath, "category": category, "tags": tags,
                  "paused": "true", "stopped": "true", "skip_checking": "true" if skip_checking else "false",
                  "autoTMM": "false", "contentLayout": "Original", "root_folder": "true"}
        parts = []
        for k, v in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; '
                     f'filename="twin.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n'.encode()
                     + torrent_bytes + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        # never sent twice: a timed-out add may still have been accepted (inject_twin checks)
        try:
            body = self._req("/api/v2/torrents/add", data=b"".join(parts), raw=True, retry=False,
                             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        except urllib.error.HTTPError as e:
            if e.code not in (400, 409, 415):  # others (403 signed out, 5xx) are not about this .torrent
                raise
            raise AddRefused(f"qBittorrent refused the torrent: HTTP {e.code}") from e
        if add_refused(body):
            raise AddRefused(f"qBittorrent refused the torrent: {body[:200]!r}")
        if not add_accepted(body):
            raise RuntimeError(f"qBittorrent gave an unknown answer to an add: {body[:200]!r}")

    def recheck(self, h):
        self._req("/api/v2/torrents/recheck", data={"hashes": h}, raw=True)
        RECHECKED[h.lower()] = time.time()

    def start(self, h):
        try:
            self._req("/api/v2/torrents/start", data={"hashes": h}, raw=True)
        except urllib.error.HTTPError as e:  # qBittorrent 4.x
            if e.code != 404:
                raise
            self._req("/api/v2/torrents/resume", data={"hashes": h}, raw=True)

    def add_tags(self, h, tags):
        self._req("/api/v2/torrents/addTags", data={"hashes": h, "tags": tags}, raw=True)

    def set_share_limits(self, h, ratio, minutes):
        """Per-torrent seed limits; -2 = use qBittorrent's global limit. The stop/remove action
        stays the global one (qBittorrent 5.x needs the last two fields)."""
        self._req("/api/v2/torrents/setShareLimits", raw=True, data={
            "hashes": h, "ratioLimit": ratio, "seedingTimeLimit": minutes, "inactiveSeedingTimeLimit": -2,
            "shareLimitAction": "Default", "shareLimitsMode": "Default"})


# --------------------------------------------------------------------------- seed limits

def seed_limits_from_fields(fields):
    """Prowlarr indexer fields -> (ratio, minutes, pack_minutes); None = not set.
    An empty pack time falls back to the normal seed time, as Sonarr does."""
    f = {x.get("name"): x.get("value") for x in fields}
    ratio = f.get("torrentBaseSettings.seedRatio")
    minutes = f.get("torrentBaseSettings.seedTime")
    pack = f.get("torrentBaseSettings.packSeedTime")
    return ratio, minutes, pack if pack is not None else minutes


def share_limits_for(limits, files):
    """(ratio, minutes) for qBittorrent, -2 for 'global'; None when nothing is set."""
    if not limits:
        return None
    ratio, minutes, pack = limits
    videos = [n for n in files if VIDEO_EXT.search(n)]
    minutes = pack if len(videos) > 1 else minutes
    out = (-2 if ratio is None else float(ratio), -2 if minutes is None else int(minutes))
    return None if out == (-2, -2) else out


def prowlarr_seed_limits(cfg, target_url):
    """Seed limits of the Prowlarr indexer behind a target URL, or None (not a Prowlarr target)."""
    if not (cfg.prowlarr_url and cfg.prowlarr_key):
        return None
    m = re.fullmatch(re.escape(cfg.prowlarr_url) + r"/(\d+)/api", target_url)
    if not m:
        return None
    req = urllib.request.Request(f"{cfg.prowlarr_url}/api/v1/indexer/{m.group(1)}",
                                 headers={"X-Api-Key": cfg.prowlarr_key, "User-Agent": USER_AGENT})  # guard:allow
    with urllib.request.urlopen(req, timeout=20) as r:
        return seed_limits_from_fields(json.loads(r.read()).get("fields", []))


# --------------------------------------------------------------------------- state

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS searches (
        source_hash TEXT, target TEXT, searched_at TEXT, results INTEGER, outcome TEXT,
        PRIMARY KEY (source_hash, target))""",
    """CREATE TABLE IF NOT EXISTS twins (
        twin_hash TEXT PRIMARY KEY, source_hash TEXT, target TEXT, name TEXT,
        added_at TEXT, status TEXT)""",
    "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)",
    """CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT, trigger TEXT, mode TEXT,
        sources INTEGER, searches INTEGER, matches INTEGER, added INTEGER, error TEXT)""",
    # web login (0.5.0): one row; the primary key makes "first person to set it wins" atomic
    """CREATE TABLE IF NOT EXISTS login (
        id INTEGER PRIMARY KEY CHECK (id = 1), user TEXT NOT NULL, pw_hash TEXT NOT NULL,
        session_key TEXT NOT NULL, created_at TEXT)""",
]


def open_db(path):
    db = sqlite3.connect(path, timeout=30)
    for s in SCHEMA:
        db.execute(s)
    db.commit()
    return db


def now():
    return datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- run

def pick_sources(qb, cfg):
    out = []
    for t in qb.torrents():
        if t.get("progress", 0) < 1 or t.get("state") not in SEEDING_STATES:
            continue
        if cfg.tag in [x.strip() for x in (t.get("tags") or "").split(",")]:
            continue
        # 'tracker' is the working announce URL; it is empty while no tracker answers
        if not tracker_matches([t.get("tracker", "")], cfg.sources) and \
                not tracker_matches(qb.trackers(t["hash"]), cfg.sources):
            continue
        out.append(t)
    return out


def run_once(cfg, qb, db):
    known = {t["hash"].lower() for t in qb.torrents()}
    sources = pick_sources(qb, cfg)
    log.info("%d torrents seeding from source trackers; searching %d target(s); mode=%s",
             len(sources), len(cfg.targets), cfg.mode)
    found = added = refused = searches = 0
    first = True
    seed_limits = {}  # target -> Prowlarr seed limits, read once per run
    for src in sources:
        files = qb.files(src["hash"])
        total = sum(files.values())
        query = search_query(src["name"])
        for target, url in cfg.targets:
            # already twinned on this target (by Twinarr or by hand): nothing left to find
            if db.execute("SELECT 1 FROM twins WHERE source_hash=? AND target=? COLLATE NOCASE AND status IN ('seeding','checking','rechecking')",
                          (src["hash"], target)).fetchone() or \
                    db.execute("SELECT 1 FROM searches WHERE source_hash=? AND target=? COLLATE NOCASE AND outcome='already-in-client'",
                               (src["hash"], target)).fetchone():
                continue
            if not first:
                time.sleep(cfg.delay)
            first = False
            searches += 1
            try:
                results = torznab_search(url, cfg.key_for(url), query)
            except Exception as e:
                log.warning("[%s] search failed for %s: %s", target, query, redact(str(e)))
                continue
            outcome = "none"
            for res in results:
                if not size_close(total, res["size"]):
                    continue
                try:
                    data = fetch_torrent(res["link"], url, cfg.download_hosts)
                    meta, info = bdecode(data)
                except MagnetRedirect:
                    continue
                except Exception as e:
                    log.warning("[%s] could not read %s: %s", target, res["title"], redact(str(e)))
                    continue
                # The .torrent comes from outside: a malformed one costs this result only, never the whole run.
                try:
                    if info is None:
                        raise ValueError("no info part")
                    same = files_match(files, torrent_files(meta))
                except Exception as e:
                    log.warning("[%s] skipped a broken .torrent for %s (%s)", target, src["name"], type(e).__name__)
                    if outcome == "none":
                        outcome = "bad-torrent"
                    continue
                if not same:
                    continue
                h = infohash(info)
                if h in known:
                    outcome = "already-in-client"
                    break
                if db.execute("SELECT 1 FROM twins WHERE twin_hash=? AND status='mismatch'", (h,)).fetchone():
                    continue  # failed its data check before: never add it again
                found += 1
                outcome = "match"
                log.info("[%s] MATCH %s", target, src["name"])
                try:
                    if cfg.mode == "inject" and inject_twin(cfg, qb, db, seed_limits, target, url, src, data, h, files):
                        known.add(h)
                        added += 1
                except AddRefused as e:  # nothing was added or recorded, so the next run tries it again
                    log.warning("[%s] %s: %s", target, src["name"], e)
                    outcome = "add-refused"
                    found -= 1
                    refused += 1
                    continue  # another result may be fine
                break
            db.execute("INSERT OR REPLACE INTO searches VALUES (?,?,?,?,?)",
                       (src["hash"], target, now(), len(results), outcome))
            db.commit()
    if refused >= REFUSED_LIMIT and not added:  # not one bad .torrent but e.g. a save path qBittorrent rejects
        raise RuntimeError(f"qBittorrent refused all {refused} twins of this run, see the log")
    log.info("run done: %d match(es), %d added, %d refused%s", found, added, refused,
             "" if cfg.mode == "inject" else " (report mode: nothing added)")
    return {"sources": len(sources), "searches": searches, "matches": found, "added": added}


def inject_twin(cfg, qb, db, seed_limits, target, url, src, data, h, files):
    """Add a matched twin stopped, give it its seed limits, recheck it and record it.
    Returns True when the twin was added.

    VERIFY=spot: sample pieces are hashed against the files on disk first. All match ->
    the twin is added with skip_checking and started at once (no full re-read by
    qBittorrent). A sample differs -> not added, recorded as a mismatch. Files not
    readable here -> the normal full check.

    An add that times out may still have been accepted (qBittorrent busy hash-checking):
    wait for the twin to show up and finish it the same way, so it is never left
    stopped, unchecked and unrecorded."""
    category = cfg.category or src.get("category", "")
    verified = None
    if cfg.verify == "spot":
        try:
            verified = spot_check(bdecode(data)[0], src["save_path"], cfg.path_map)
        except ValueError:
            verified = None
        if verified is False:
            db.execute("INSERT OR REPLACE INTO twins VALUES (?,?,?,?,?,?)",
                       (h, src["hash"], target, src["name"], now(), "mismatch"))
            db.commit()
            log.warning("[%s] sample pieces differ from the files on disk, NOT added: %s", target, src["name"])
            return False
        if verified is None:
            log.info("[%s] files not readable for a spot check, qBittorrent checks them all", target)
    try:
        qb.add_stopped(data, src["save_path"], category, cfg.tag, skip_checking=bool(verified))
    except Exception as e:
        if not is_timeout(e):
            raise
        log.warning("[%s] qBittorrent did not answer the add in time; waiting for the twin to appear", target)
        if qb.wait_for(h, cfg.qbit_timeout) is None:
            raise
        log.info("[%s] twin appeared after all, finishing it", target)
    time.sleep(2)
    apply_seed_limits(cfg, qb, seed_limits, target, url, h, files)
    if verified:
        info = qb.torrents(h)
        if info and float(info[0].get("progress", 0)) >= 1:  # never start below 100%
            qb.start(h)
            db.execute("INSERT OR REPLACE INTO twins VALUES (?,?,?,?,?,?)",
                       (h, src["hash"], target, src["name"], now(), "seeding"))
            db.commit()
            log.info("[%s] %d sample pieces match the files on disk, seeding without a full check: %s",
                     target, SPOT_PIECES, src["name"])
            return True
        log.warning("[%s] skip-check add is not at 100%%, qBittorrent checks it all: %s", target, src["name"])
    qb.recheck(h)
    db.execute("INSERT OR REPLACE INTO twins VALUES (?,?,?,?,?,?)",
               (h, src["hash"], target, src["name"], now(), "checking"))
    db.commit()
    return True


def limits_applied(info, ratio, minutes):
    """True when qBittorrent reports these per-torrent limits for the torrent."""
    return (abs(float(info.get("ratio_limit", -9)) - float(ratio)) < 0.001
            and int(info.get("seeding_time_limit", -9)) == int(minutes))


def apply_seed_limits(cfg, qb, cache, target, url, h, files):
    """Give a new twin the seed ratio/time its Prowlarr indexer has; on any error the twin
    keeps qBittorrent's global limits (logged, never fatal). The limits are read back:
    a change sent while qBittorrent was busy can be lost, so it is sent once more."""
    try:
        if target not in cache:
            cache[target] = prowlarr_seed_limits(cfg, url)
        limits = share_limits_for(cache[target], files)
        if limits:
            for _ in range(2):
                qb.set_share_limits(h, *limits)
                time.sleep(2)
                info = qb.torrents(h)
                if info and limits_applied(info[0], *limits):
                    log.info("[%s] seed limits ratio %s / %s min", target, *limits)
                    break
            else:
                log.warning("[%s] seed limits ratio %s / %s min did not stick (global limits apply)",
                            target, *limits)
    except Exception as e:
        log.warning("[%s] could not set seed limits (global limits apply): %s", target, redact(str(e)))


def settle_checks(cfg, qb, db):
    """Start twins that verified 100%; leave the rest stopped and tag them.

    A twin below 100% gets ONE more recheck before it counts as a mismatch: a recheck
    request can be lost (qBittorrent restarted or busy), which leaves a good twin at 0%.
    A twin whose recheck was asked for moments ago is not judged until qBittorrent has
    actually checked it: a queued check still shows the old 0% (2026-11-27 a good 35 GB
    twin was called a mismatch 15 s after its recheck)."""
    deadline = time.time() + cfg.check_timeout
    seen_checking = set()
    while True:
        status = dict(db.execute("SELECT twin_hash, status FROM twins WHERE status IN ('checking','rechecking')"))
        pending = list(status)
        if not pending:
            return
        info = {t["hash"].lower(): t for t in qb.torrents("|".join(pending))}
        for h in pending:
            t = info.get(h)
            if t is None:
                db.execute("UPDATE twins SET status='gone' WHERE twin_hash=?", (h,))
            elif t["state"] in CHECKING_STATES:
                seen_checking.add(h)
                continue
            elif (t.get("progress", 0) <= 0 and h not in seen_checking
                  and time.time() - RECHECKED.get(h, 0) < RECHECK_GRACE):
                continue  # check asked for but not started yet (queued behind another check)
            elif t.get("progress", 0) >= 1:
                qb.start(h)
                db.execute("UPDATE twins SET status='seeding' WHERE twin_hash=?", (h,))
                log.info("verified 100%%, seeding: %s", t["name"])
            elif status[h] == "checking":
                qb.recheck(h)
                db.execute("UPDATE twins SET status='rechecking' WHERE twin_hash=?", (h,))
                log.info("data check %.1f%%, checking once more: %s", t.get("progress", 0) * 100, t["name"])
            else:
                qb.add_tags(h, cfg.tag + "-mismatch")
                db.execute("UPDATE twins SET status='mismatch' WHERE twin_hash=?", (h,))
                log.warning("data check %.1f%%, left STOPPED (tag %s-mismatch): %s",
                            t.get("progress", 0) * 100, cfg.tag, t["name"])
        db.commit()
        if time.time() > deadline:
            log.warning("check timeout; %d twin(s) still checking, next run settles them", len(pending))
            return
        time.sleep(15)


def next_run(run_at, now_dt=None):
    now_dt = now_dt or datetime.now()
    hh, mm = (int(x) for x in run_at.split(":"))
    t = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return t if t > now_dt else t + timedelta(days=1)


def status(db):
    for r in db.execute("SELECT started_at, trigger, sources, searches, matches, added, error "
                        "FROM runs ORDER BY id DESC LIMIT 1"):
        print("Last run: %s (%s) sources=%s searches=%s matches=%s added=%s %s" % tuple(x or "" for x in r))
    print("Searches by outcome:")
    for o, n in db.execute("SELECT outcome, COUNT(*) FROM searches GROUP BY outcome"):
        print(f"  {o:20} {n}")
    print("Twins by status:")
    for s, n in db.execute("SELECT status, COUNT(*) FROM twins GROUP BY status"):
        print(f"  {s:20} {n}")
    print("Last 10 twins:")
    for row in db.execute("SELECT added_at, target, status, name FROM twins ORDER BY added_at DESC LIMIT 10"):
        print("  " + "  ".join(row))


# --------------------------------------------------------------------------- runner + scheduler

DB_PATH = None
RECHECKED = {}  # twin hash -> time a recheck was asked for (this process)
RUN_LOCK = threading.Lock()
RUNNING = {"since": None}


def db_conn():
    return open_db(DB_PATH)


def load_saved(c):
    return dict(c.execute("SELECT key, value FROM settings"))


def current_config(c=None):
    c = c or db_conn()
    return Config(load_saved(c))


def do_run(trigger):
    """One full pass. Returns False if a run is already going."""
    if not RUN_LOCK.acquire(blocking=False):
        return False
    RUNNING["since"] = now()
    c = db_conn()
    rid = None
    try:
        cfg = current_config(c)
        rid = c.execute("INSERT INTO runs (started_at, trigger, mode) VALUES (?,?,?)",
                        (now(), trigger, cfg.mode)).lastrowid
        c.commit()
        probs = cfg.problems()
        if probs:
            raise RuntimeError("not set up: " + "; ".join(probs))
        qb = QBit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass, cfg.qbit_timeout)
        settle_checks(cfg, qb, c)  # twins left checking by an earlier run
        try:
            st = run_once(cfg, qb, c)
        finally:
            # Also after a failed run: twins it already added must not wait a day to start.
            try:
                settle_checks(cfg, qb, c)
            except Exception as e:
                log.warning("could not settle new twins, next run settles them: %s", redact(str(e)))
        c.execute("UPDATE runs SET finished_at=?, sources=?, searches=?, matches=?, added=? WHERE id=?",
                  (now(), st["sources"], st["searches"], st["matches"], st["added"], rid))
        c.commit()
        return True
    except Exception as e:
        msg = redact(str(e))
        log.error("run failed: %s", msg)
        if rid:
            c.execute("UPDATE runs SET finished_at=?, error=? WHERE id=?", (now(), msg[:500], rid))
            c.commit()
        return True
    finally:
        RUNNING["since"] = None
        c.close()
        RUN_LOCK.release()


def scheduler():
    last_fired = None
    while True:
        try:
            cfg = current_config()
            nxt = next_run(cfg.run_at, datetime.now() - timedelta(seconds=59))
            slot = nxt.strftime("%Y-%m-%d %H:%M")
            if datetime.now() >= nxt and slot != last_fired:
                last_fired = slot
                do_run("schedule")
        except Exception as e:
            log.error("scheduler: %s", redact(str(e)))
        time.sleep(20)


# --------------------------------------------------------------------------- lookups for the web page

def prowlarr_indexers(cfg):
    """[{'id', 'name'}] of enabled torrent indexers, or None when Prowlarr is not configured."""
    if not (cfg.prowlarr_url and cfg.prowlarr_key):
        return None
    req = urllib.request.Request(cfg.prowlarr_url + "/api/v1/indexer",
                                 headers={"X-Api-Key": cfg.prowlarr_key, "User-Agent": USER_AGENT})  # guard:allow
    with urllib.request.urlopen(req, timeout=20) as r:
        rows = json.loads(r.read())
    return sorted(({"id": int(x["id"]), "name": str(x["name"])} for x in rows
                   if x.get("protocol") == "torrent" and x.get("enable", True)), key=lambda x: x["name"].lower())


def tracker_hosts(cfg):
    """{host: number of completed torrents} from qBittorrent's working tracker per torrent."""
    qb = QBit(cfg.qbit_url, cfg.qbit_user, cfg.qbit_pass, cfg.qbit_timeout)
    counts = {}
    for t in qb.torrents():
        host = (urllib.parse.urlsplit(t.get("tracker") or "").hostname or "").lower()
        if host and t.get("progress", 0) >= 1:
            counts[host] = counts.get(host, 0) + 1
    return counts


# --------------------------------------------------------------------------- web UI

CSS = """:root{--bg:#f6f7f9;--fg:#1d2433;--card:#fff;--mut:#667085;--acc:#0e7c66;--line:#e4e7ec;--warn:#b42318;--ok:#067647}
@media (prefers-color-scheme:dark){:root{--bg:#12151c;--fg:#e6e9ef;--card:#1b2029;--mut:#98a2b3;--acc:#3fc9a7;--line:#2a3140;--warn:#f97066;--ok:#47cd89}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}main{max-width:1100px;margin:auto;padding:16px}
a{color:var(--acc)}h1{margin:.2em 0}h1 small{color:var(--mut);font-size:.5em;font-weight:400}nav{margin:4px 0 16px}nav a{margin-right:14px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}.big{font-size:1.4em;font-weight:700;color:var(--acc)}
table{width:100%;border-collapse:collapse;background:var(--card);border-radius:10px;overflow:hidden;margin:8px 0 20px}
td,th{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{color:var(--mut);font-weight:600}
.mut{color:var(--mut)}.wrap{word-break:break-all}.scroll{overflow-x:auto}.warn{background:var(--warn);color:#fff;padding:10px;border-radius:8px;margin:10px 0}
.ok{color:var(--ok);font-weight:600}.bad{color:var(--warn);font-weight:600}.note{background:var(--card);border:1px solid var(--acc);padding:10px;border-radius:8px;margin:10px 0}
form .row{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin:8px 0}
nav form{display:inline}nav button{background:none;color:var(--acc);padding:0;font:inherit;text-decoration:underline}
.login{max-width:360px;margin:40px auto}.login input{width:100%;box-sizing:border-box;margin:4px 0 10px}
input[type=text],input[type=password],input[type=time],select{padding:6px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);max-width:100%}
button{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:10px 18px;font-size:15px;cursor:pointer}button:disabled{opacity:.5;cursor:default}"""

STATUS_LABEL = {"seeding": ("ok", "seeding"), "checking": ("mut", "checking data"),
                "rechecking": ("mut", "checking data again"),
                "mismatch": ("bad", "data check failed, stopped"), "gone": ("mut", "removed from client")}


def esc(v):
    return html.escape("" if v is None else str(v))


def page(title, body, refresh=False, nav=True):
    meta = "<meta http-equiv='refresh' content='15'>" if refresh else ""
    links = ""
    if nav:
        links = "<nav><a href='/'>Status</a><a href='/settings'>Settings</a>"
        if not current_config().ui_password and get_login():
            links += "<form method='post' action='/logout'><button>Sign out</button></form>"
        links += "</nav>"
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>{meta}<title>{esc(title)}</title>"
            f"<style>{CSS}</style></head><body><main>"
            f"{links}{body}"
            f"<p class='mut'>Twinarr {VERSION} · by H0m3Lab</p></main></body></html>")


def fmt_time(iso):
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).strftime("%b %d %H:%M")
    except ValueError:
        return iso


def status_page(msg=""):
    c = db_conn()
    try:
        cfg = current_config(c)
        last = c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        cols = [d[0] for d in c.execute("SELECT * FROM runs LIMIT 0").description]
        runs = [dict(zip(cols, r)) for r in c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 14")]
        twins = c.execute("SELECT added_at, target, status, name FROM twins ORDER BY added_at DESC LIMIT 200").fetchall()
        seeding = c.execute("SELECT COUNT(*) FROM twins WHERE status='seeding'").fetchone()[0]
    finally:
        c.close()
    last = dict(zip(cols, last)) if last else None
    running = RUNNING["since"]
    nxt = next_run(cfg.run_at)
    if running:
        last_txt = f"running since {fmt_time(running)}"
    elif last and last["error"]:
        last_txt = f"<span class='bad'>failed</span> {fmt_time(last['started_at'])}"
    elif last:
        last_txt = (f"{fmt_time(last['started_at'])}<div class='mut'>{last['sources'] or 0} torrents, "
                    f"{last['matches'] or 0} matches, {last['added'] or 0} added</div>")
    else:
        last_txt = "never"
    cards = [("Next run", f"{nxt:%a %b %d %H:%M}"), ("Last run", last_txt), ("Twins seeding", str(seeding)),
             ("Mode", "inject (adds matches)" if cfg.mode == "inject" else "report (only lists matches)")]
    cards_html = "".join(f"<div class='card'><div class='mut'>{k}</div><div class='big'>{v}</div></div>" for k, v in cards)
    warn = "".join(f"<div class='warn'>Not set up: {esc(p)}. Open <a style='color:#fff' href='/settings'>Settings</a>.</div>"
                   for p in cfg.problems())
    note = f"<div class='note'>{esc(msg)}</div>" if msg else ""
    run_btn = (f"<form method='post' action='/run'><button{' disabled' if running else ''}>"
               f"{'Running…' if running else 'Run now'}</button></form>")
    sites = (f"<p>Main: <b>{esc(', '.join(cfg.sources) or 'none')}</b> → reseed to: "
             f"<b>{esc(', '.join(n for n, _ in cfg.targets) or 'none')}</b></p>")
    trows = "".join(
        f"<tr><td>{fmt_time(a)}</td><td>{esc(t)}</td><td class='{STATUS_LABEL.get(s, ('mut', s))[0]}'>"
        f"{esc(STATUS_LABEL.get(s, ('mut', s))[1])}</td><td class='wrap'>{esc(n)}</td></tr>" for a, t, s, n in twins) \
        or "<tr><td class='mut' colspan='4'>No twins added yet.</td></tr>"
    rrows = "".join(
        f"<tr><td>{fmt_time(r['started_at'])}</td><td>{esc(r['trigger'])}</td><td>{esc(r['mode'])}</td>"
        + (f"<td colspan='4' class='bad wrap'>{esc(r['error'])}</td>" if r["error"] else
           f"<td>{r['sources'] if r['sources'] is not None else '…'}</td><td>{r['searches'] or 0}</td>"
           f"<td>{r['matches'] or 0}</td><td>{r['added'] or 0}</td>") + "</tr>" for r in runs) \
        or "<tr><td class='mut' colspan='7'>No runs yet.</td></tr>"
    body = (f"<h1>Twinarr <small>seed what you have on more trackers</small></h1>{warn}{note}"
            f"<div class='cards'>{cards_html}</div>{sites}{run_btn}"
            f"<h2>Added twins</h2><div class='scroll'><table><tr><th>Added</th><th>Site</th><th>Status</th>"
            f"<th>Torrent</th></tr>{trows}</table></div>"
            f"<h2>Runs</h2><div class='scroll'><table><tr><th>Started</th><th>How</th><th>Mode</th>"
            f"<th>Torrents</th><th>Searches</th><th>Matches</th><th>Added</th></tr>{rrows}</table></div>")
    return page("Twinarr", body, refresh=bool(running))


def settings_page(msg=""):
    cfg = current_config()
    errors = []
    try:
        hosts = tracker_hosts(cfg)
    except Exception as e:
        hosts = {}
        errors.append(f"Could not read qBittorrent: {redact(str(e))}")
    try:
        idx = prowlarr_indexers(cfg)
    except Exception as e:
        idx = []
        errors.append(f"Could not read Prowlarr: {redact(str(e))}")
    for s in cfg.sources:  # keep picked hosts visible even with no torrent right now
        if not any(host_in(h, [s]) for h in hosts):
            hosts[s] = 0
    src_rows = "".join(
        f"<tr><td><input type='checkbox' name='src' value='{esc(h)}' id='s{i}'"
        f"{' checked' if host_in(h, cfg.sources) else ''}></td>"
        f"<td><label for='s{i}'>{esc(h)}</label></td><td>{n}</td></tr>"
        for i, (h, n) in enumerate(sorted(hosts.items(), key=lambda x: -x[1]))) \
        or "<tr><td class='mut' colspan='3'>No torrents in qBittorrent.</td></tr>"
    picked = {n.lower() for n, _ in cfg.targets}
    if idx is None:
        tgt = ("<p class='mut'>Set <code>PROWLARR_URL</code> and <code>PROWLARR_APIKEY</code> to pick sites here. "
               f"Now using TARGETS from the environment: <b>{esc(', '.join(picked) or 'none')}</b>.</p>")
    else:
        tgt = "<table><tr><th></th><th>Indexer (Prowlarr)</th></tr>" + ("".join(
            f"<tr><td><input type='checkbox' name='tgt' value='{x['id']}' id='t{x['id']}'"
            f"{' checked' if x['name'].lower() in picked else ''}></td><td><label for='t{x['id']}'>{esc(x['name'])}</label></td></tr>"
            for x in idx) or "<tr><td></td><td class='mut'>No torrent indexers in Prowlarr.</td></tr>") + "</table>"
    note = f"<div class='note'>{esc(msg)}</div>" if msg else ""
    errs = "".join(f"<div class='warn'>{esc(e)}</div>" for e in errors)
    sel = lambda v: " selected" if cfg.mode == v else ""  # noqa: E731
    body = (f"<h1>Settings</h1>{note}{errs}<form method='post' action='/settings'>"
            f"<div class='row'><b>Daily run time</b><br><input type='time' name='run_at' value='{esc(cfg.run_at)}' required>"
            f"<div class='mut'>Container time zone. Every seeding torrent from the main tracker(s) is searched once per run.</div></div>"
            f"<div class='row'><b>Mode</b><br><select name='mode'><option value='report'{sel('report')}>report: only list matches</option>"
            f"<option value='inject'{sel('inject')}>inject: add matches to qBittorrent</option></select>"
            f"<div class='mut'>Added twins start only after qBittorrent's data check reaches 100%.</div></div>"
            f"<div class='row'><b>Main tracker(s)</b> <span class='mut'>where your torrents come from</span>"
            f"<div class='scroll'><table><tr><th></th><th>Tracker (from qBittorrent)</th><th>Torrents</th></tr>{src_rows}</table></div>"
            f"Other (part of a tracker host name): <input type='text' name='src_extra' placeholder='tracker.example'></div>"
            f"<div class='row'><b>Reseed to</b> <span class='mut'>sites to search for twins</span>{tgt}</div>"
            f"<p><button type='submit'>Save</button></p></form>")
    return page("Twinarr settings", body)


def save_settings(form):
    c = db_conn()
    try:
        run_at = (form.get("run_at") or [""])[0].strip()
        if not valid_time(run_at):
            return "Not saved: the run time must be HH:MM."
        mode = (form.get("mode") or ["report"])[0]
        if mode not in ("report", "inject"):
            return "Not saved: unknown mode."
        raw = form.get("src", []) + (form.get("src_extra") or [""])[0].split(",")
        src = [s for s in (x.strip().lower() for x in raw) if re.fullmatch(r"[a-z0-9.-]+", s)]
        rows = [("run_at", run_at), ("mode", mode), ("sources", ",".join(dict.fromkeys(src)))]
        cfg = current_config(c)
        idx = prowlarr_indexers(cfg)
        if idx is not None:
            want = {int(x) for x in form.get("tgt", []) if x.isdigit()}
            rows.append(("targets", json.dumps([x for x in idx if x["id"] in want])))
        c.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)", rows)
        c.commit()
        Config(load_saved(c))  # validate
        log.info("settings saved: run_at=%s mode=%s sources=%s", run_at, mode, ",".join(src))
        return "Saved."
    except Exception as e:
        return f"Not saved: {redact(str(e))}"
    finally:
        c.close()


# --------------------------------------------------------------------------- web login
# 0.5.0: with no UI_PASSWORD, the first person to open the page creates the admin login (user + password);
# everyone after that gets a sign-in page. The password is kept only as a PBKDF2 hash; a signed cookie keeps
# you signed in. `twinarr.py reset-login` clears it, so the next visitor creates a new one.

PBKDF2_ITER = 600_000
SESSION_DAYS = 30
COOKIE = "twinarr_session"
USER_RE = re.compile(r"[A-Za-z0-9._@-]{1,64}")
MIN_PW = 12
FAILS = {}  # client address -> [failed sign-ins, time of the first one]
FAILS_LOCK = threading.Lock()
MAX_FAILS, FAIL_WINDOW = 10, 900


def hash_pw(pw, salt=None, iterations=PBKDF2_ITER):
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def check_pw(pw, stored):
    try:
        algo, iterations, salt, _ = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        return hmac.compare_digest(hash_pw(pw, bytes.fromhex(salt), int(iterations)), stored)
    except ValueError:
        return False


def get_login(c=None):
    """(user, pw_hash, session_key) or None while nobody has set up the login yet."""
    own = c is None
    c = c or db_conn()
    try:
        return c.execute("SELECT user, pw_hash, session_key FROM login WHERE id = 1").fetchone()
    finally:
        if own:
            c.close()


def create_login(user, pw):
    """Save the first login and return its session key, or None if someone already set one (first one wins)."""
    key = secrets.token_hex(32)
    c = db_conn()
    try:
        c.execute("INSERT INTO login VALUES (1, ?, ?, ?, ?)", (user, hash_pw(pw), key, now()))
        c.commit()
        return key
    except sqlite3.IntegrityError:
        return None
    finally:
        c.close()


def end_all_sessions():
    """New session key: every signed-in browser (and any copied cookie) has to sign in again."""
    c = db_conn()
    try:
        c.execute("UPDATE login SET session_key = ? WHERE id = 1", (secrets.token_hex(32),))
        c.commit()
    finally:
        c.close()


def make_session(user, key, days=SESSION_DAYS):
    msg = f"{user}|{int(time.time()) + days * 86400}"
    sig = hmac.new(bytes.fromhex(key), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{msg}|{sig}".encode()).decode()


def session_ok(value, login):
    """True if the cookie was signed with the current login's key, is for its user and has not expired."""
    if not value or not login:
        return False
    try:
        user, exp, sig = base64.urlsafe_b64decode(value.encode()).decode().rsplit("|", 2)
        want = hmac.new(bytes.fromhex(login[2]), f"{user}|{exp}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, want) and user == login[0] and int(exp) > time.time()
    except (ValueError, UnicodeDecodeError):
        return False


def take_attempt(addr):
    """Check and count a sign-in attempt in one step (before the slow password check), so parallel
    attempts cannot pass the limit together. False = over the limit. A successful sign-in clears the count."""
    with FAILS_LOCK:
        n, first = FAILS.get(addr, (0, 0))
        if time.time() - first > FAIL_WINDOW:
            n, first = 0, time.time()
        if n >= MAX_FAILS:
            return False
        FAILS[addr] = (n + 1, first)
        return True


def setup_page(msg=""):
    err = f"<div class='warn'>{esc(msg)}</div>" if msg else ""
    return page("Twinarr: create admin login", (
        "<div class='login'><h1>Welcome to Twinarr</h1>"
        "<p>No login is set up yet. Choose the admin user name and password for this page. "
        "<b>The first person to do this sets it.</b></p>" + err +
        "<form method='post' action='/setup'>"
        "<label>User name<input type='text' name='user' autocomplete='username' required maxlength='64'></label>"
        f"<label>Password (at least {MIN_PW} characters)"
        "<input type='password' name='pw' autocomplete='new-password' required></label>"
        "<label>Password again<input type='password' name='pw2' autocomplete='new-password' required></label>"
        "<button>Create login</button></form></div>"), nav=False)


def login_page(msg=""):
    err = f"<div class='warn'>{esc(msg)}</div>" if msg else ""
    return page("Twinarr: sign in", (
        "<div class='login'><h1>Twinarr</h1>" + err +
        "<form method='post' action='/login'>"
        "<label>User name<input type='text' name='user' autocomplete='username' required></label>"
        "<label>Password<input type='password' name='pw' autocomplete='current-password' required></label>"
        "<button>Sign in</button></form></div>"), nav=False)


CROSS_SITE = ("cross-site request refused (behind an https reverse proxy? add its address to "
              "TRUSTED_PROXIES)")
WARNED_PROXIES = set()


def warn_untrusted_proxy(addr):
    """Log once per address: an https proxy that is not in TRUSTED_PROXIES makes every form post fail."""
    if addr not in WARNED_PROXIES:
        WARNED_PROXIES.add(addr)
        log.warning("web: %s says the page is https (X-Forwarded-Proto) but is not in TRUSTED_PROXIES; "
                    "ignored. If it is your reverse proxy, add its address to TRUSTED_PROXIES", addr)


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30  # a client that stops sending mid-request cannot hold a thread forever

    def log_message(self, *a):
        pass

    def send(self, code, body="", ctype="text/html; charset=utf-8", headers=None):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self, cfg):
        """While no login exists: answer only under an IP address or a known name, so a DNS-rebinding web
        page (its own name pointing at this server) can neither use the page nor claim the first login."""
        host = (urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname or "").lower()
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            pass
        if host == "localhost" or host in cfg.allowed_hosts:
            return True
        self.send(403, f"unknown host name {host!r}: open Twinarr by IP address or add the name to "
                       "ALLOWED_HOSTS", "text/plain")
        return False

    def redirect(self, where, cookie=None):
        self.send(303, "", headers={"Location": where, **({"Set-Cookie": cookie} if cookie else {})})

    def cookie(self):
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return ""
        return jar[COOKIE].value if COOKIE in jar else ""

    def scheme(self):
        """How the browser reached the page. Twinarr itself speaks plain http; "https" only when the request
        came from a TRUSTED_PROXIES address that says so in X-Forwarded-Proto. Any other client could send
        that header, so it is ignored from them. Proven: tests WebLogin.test_forwarded_proto_ignored_from_unknown_peer."""
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if proto in ("http", "https") and peer_trusted(self.client_address[0], current_config().trusted_proxies):
            return proto
        if proto == "https":
            warn_untrusted_proxy(self.client_address[0])
        return "http"

    def session_cookie(self, value, max_age):
        # Secure when the page came through a trusted https reverse proxy (the browser then never sends it over http)
        secure = "; Secure" if self.scheme() == "https" else ""
        return f"{COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

    def read_form(self):
        """The posted form, or None after answering 413 when the size is missing-negative-huge (a cut-off form
        would save cut-off values, and the unread rest would stay on the connection)."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 <= n <= 64 * 1024:
            self.close_connection = True
            self.send(413, "form too large or bad Content-Length", "text/plain", {"Connection": "close"})
            return None
        return urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)

    def authed(self):
        cfg = current_config()
        pw = cfg.ui_password
        if not pw:
            login = get_login()
            if login is None:  # first start: send everyone to "create admin login"
                if self.host_ok(cfg):
                    self.redirect("/setup")
                return False
            if session_ok(self.cookie(), login):
                return True
            self.redirect("/login")
            return False
        # UI_PASSWORD set (older setups): browser basic auth, any user name. The browser sends the header with
        # every request, so only wrong passwords are counted, with the same limit as /login (2026-12-09 Claude
        # audit). Proven: tests WebUI.test_basic_auth_attempt_limit.
        got = self.headers.get("Authorization", "")
        if got.startswith("Basic "):
            addr = self.client_address[0]
            with FAILS_LOCK:
                n, first = FAILS.get(addr, (0, 0))
                if n >= MAX_FAILS and time.time() - first <= FAIL_WINDOW:
                    self.send(429, "Too many failed sign-ins. Wait 15 minutes.", "text/plain")
                    return False
            try:
                user_pw = base64.b64decode(got[6:]).decode("utf-8", "replace")
                if hmac.compare_digest(user_pw.split(":", 1)[-1].encode(), pw.encode()):
                    return True
            except ValueError:
                pass
            take_attempt(addr)
            log.warning("web sign-in failed from %s", addr)
        self.send(401, "login required", "text/plain", {"WWW-Authenticate": 'Basic realm="Twinarr"'})
        return False

    def same_origin(self):
        """Refuse form posts that come from another site: the Origin (or Referer) must be this page's own
        scheme + host + port. The scheme counts too, so an http page on the same name cannot post to the
        https one. Proven: tests WebLogin.test_setup_checks_input_and_origin, test_origin_scheme_must_match."""
        host = self.headers.get("Host", "").lower()
        src = self.headers.get("Origin") or self.headers.get("Referer") or ""
        try:
            parts = urllib.parse.urlsplit(src)
        except ValueError:
            return False
        return bool(src) and bool(host) and (parts.scheme.lower(), parts.netloc.lower()) == (self.scheme(), host)

    def do_GET(self):
        if self.path == "/health":
            return self.send(200, "ok", "text/plain")
        if self.path in ("/setup", "/login"):
            cfg = current_config()
            login = None if cfg.ui_password else get_login()
            if cfg.ui_password:
                return self.redirect("/")
            if self.path == "/setup" and login:
                return self.redirect("/login")
            if self.path == "/login" and not login:
                return self.redirect("/setup")
            if self.path == "/setup":
                return self.send(200, setup_page()) if self.host_ok(cfg) else None
            return self.send(200, login_page())
        if not self.authed():
            return
        try:
            if self.path in ("/", "/index.html"):
                return self.send(200, status_page())
            if self.path == "/settings":
                return self.send(200, settings_page())
            return self.send(404, "not found", "text/plain")
        except Exception as e:
            log.error("web: %s", redact(str(e)))
            return self.send(500, "error, see the container log", "text/plain")

    def do_POST(self):
        if self.path in ("/setup", "/login", "/logout"):
            return self.login_post()
        if not self.authed():
            return
        if not self.same_origin():
            return self.send(403, CROSS_SITE, "text/plain")
        form = self.read_form()
        if form is None:
            return
        if self.path == "/settings":
            return self.send(200, settings_page(save_settings(form)))
        if self.path == "/run":
            if RUNNING["since"]:
                return self.send(200, status_page("A run is already going."))
            threading.Thread(target=do_run, args=("manual",), daemon=True).start()
            time.sleep(0.5)
            return self.send(303, "", headers={"Location": "/"})
        return self.send(404, "not found", "text/plain")

    def login_post(self):
        cfg = current_config()
        if cfg.ui_password:
            return self.redirect("/")
        if not self.same_origin():
            return self.send(403, CROSS_SITE, "text/plain")
        form = self.read_form()
        if form is None:
            return
        field = lambda k: (form.get(k) or [""])[0]  # noqa: E731
        if self.path == "/logout":
            if session_ok(self.cookie(), get_login()):  # only a signed-in browser may sign everyone out
                end_all_sessions()
            return self.redirect("/login", self.session_cookie("", 0))
        if self.path == "/setup":
            if not self.host_ok(cfg):
                return
            if get_login():
                return self.redirect("/login")
            user, pw = field("user").strip(), field("pw")
            if not USER_RE.fullmatch(user):
                return self.send(200, setup_page("User name: 1-64 letters, digits, dot, dash, underscore or @."))
            if len(pw) < MIN_PW:
                return self.send(200, setup_page(f"The password needs at least {MIN_PW} characters."))
            if pw != field("pw2"):
                return self.send(200, setup_page("The two passwords are different."))
            key = create_login(user, pw)
            if not key:
                return self.redirect("/login")  # someone else was a moment faster
            log.info("web login created for user %s", user)
            return self.redirect("/", self.session_cookie(make_session(user, key), SESSION_DAYS * 86400))
        # /login
        login = get_login()
        if not login:
            return self.redirect("/setup")
        addr = self.client_address[0]
        if not take_attempt(addr):
            return self.send(429, login_page("Too many failed sign-ins. Wait 15 minutes."))
        user, pw = field("user").strip(), field("pw")
        if hmac.compare_digest(user.encode(), login[0].encode()) & check_pw(pw, login[1]):
            with FAILS_LOCK:
                FAILS.pop(addr, None)
            return self.redirect("/", self.session_cookie(make_session(login[0], login[2]), SESSION_DAYS * 86400))
        log.warning("web sign-in failed from %s", addr)
        return self.send(200, login_page("Wrong user name or password."))


def reset_login(c):
    c.execute("DELETE FROM login")
    c.commit()


def main(argv=None):
    global DB_PATH
    ap = argparse.ArgumentParser(description="Twinarr: seed the same torrent on more trackers.")
    ap.add_argument("command", nargs="?", default="daemon", choices=["daemon", "once", "status", "reset-login"])
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    data_dir = env("DATA_DIR", "/data")
    os.makedirs(data_dir, exist_ok=True)
    DB_PATH = os.path.join(data_dir, "twinarr.db")
    c = db_conn()
    if args.command == "status":
        status(c)
        return 0
    if args.command == "reset-login":
        reset_login(c)
        print("Web login removed. The next person to open the page creates a new one.")
        return 0
    cfg = current_config(c)
    c.close()
    log.info("Twinarr %s", VERSION)
    if args.command == "once":
        do_run("manual")
        last = db_conn().execute("SELECT error FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return 1 if last and last[0] else 0
    threading.Thread(target=scheduler, daemon=True).start()
    log.info("web UI on port %d%s, daily run at %s", cfg.ui_port,
             "" if cfg.ui_password or get_login() else " (no login yet: the first person to open the page creates it)",
             cfg.run_at)
    ThreadingHTTPServer(("0.0.0.0", cfg.ui_port), Web).serve_forever()


if __name__ == "__main__":
    sys.exit(main())
