import hashlib
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import twinarr as t  # noqa: E402


def benc(v):
    if isinstance(v, int):
        return b"i%de" % v
    if isinstance(v, str):
        v = v.encode()
    if isinstance(v, bytes):
        return b"%d:%s" % (len(v), v)
    if isinstance(v, list):
        return b"l" + b"".join(benc(x) for x in v) + b"e"
    if isinstance(v, dict):
        items = sorted((k.encode() if isinstance(k, str) else k, x) for k, x in v.items())
        return b"d" + b"".join(benc(k) + benc(x) for k, x in items) + b"e"
    raise TypeError(v)


MULTI = {"announce": "https://tracker.example.com/a",
         "info": {"name": "Show.S01.1080p.WEB-GRP", "piece length": 16384, "pieces": b"x" * 20,
                  "files": [{"length": 100, "path": ["Show.S01E01.mkv"]},
                            {"length": 7, "path": [".pad", "7"], "attr": "p"},
                            {"length": 200, "path": ["Subs", "en.srt"]}]}}
SINGLE = {"info": {"name": "Show.S01E01.1080p.WEB-GRP.mkv", "length": 1234,
                   "piece length": 16384, "pieces": b"y" * 20}}


class Bencode(unittest.TestCase):
    def test_multi_file_and_infohash(self):
        raw = benc(MULTI)
        meta, info = t.bdecode(raw)
        self.assertEqual(t.infohash(info), hashlib.sha1(benc(MULTI["info"])).hexdigest())
        self.assertEqual(t.torrent_files(meta), {
            "Show.S01.1080p.WEB-GRP/Show.S01E01.mkv": 100,
            "Show.S01.1080p.WEB-GRP/Subs/en.srt": 200})

    def test_single_file(self):
        meta, _ = t.bdecode(benc(SINGLE))
        self.assertEqual(t.torrent_files(meta), {"Show.S01E01.1080p.WEB-GRP.mkv": 1234})

    def test_rejects_garbage(self):
        for bad in (b"", b"d3:abc", b"x", benc(SINGLE) + b"junk"):
            with self.assertRaises(Exception):
                t.bdecode(bad)


class Matching(unittest.TestCase):
    def test_strict_match(self):
        a = {"Dir/a.mkv": 10, "Dir/b.srt": 2}
        self.assertTrue(t.files_match(a, {"Dir/b.srt": 2, "Dir/a.mkv": 10}))
        self.assertTrue(t.files_match({"Dir\\a.mkv": 10}, {"Dir/a.mkv": 10}))
        self.assertFalse(t.files_match(a, {"Dir/a.mkv": 10}))            # missing file
        self.assertFalse(t.files_match(a, {"Dir/a.mkv": 11, "Dir/b.srt": 2}))  # size differs
        self.assertFalse(t.files_match(a, {"Other/a.mkv": 10, "Other/b.srt": 2}))  # folder differs
        self.assertFalse(t.files_match({}, {}))

    def test_query_and_size(self):
        q = t.search_query
        self.assertEqual(q("Some.Show.S01E01.1080p.WEB-GRP.mkv"), "Some Show S01E01")
        self.assertEqual(q("some.show.s03e02.dv.hdr.2160p.web.h265-grp.mkv"), "some show S03E02")
        self.assertEqual(q("Some.Show.S02.1080p.WEB-DL-GRP"), "Some Show S02")
        self.assertEqual(q("A.Movie.Title.2024.2160p.WEB-DL-GRP"), "A Movie Title 2024")
        self.assertEqual(q("2001.A.Film.1968.1080p"), "2001 A Film 1968")
        self.assertEqual(q("Odd_Name_Without_Tags"), "Odd Name Without Tags")
        self.assertTrue(t.size_close(1000, 1005))
        self.assertFalse(t.size_close(1000, 1100))
        self.assertFalse(t.size_close(0, 0))

    def test_tracker_matches_host_only(self):
        urls = ["https://tracker.source.example/abc/announce"]
        self.assertTrue(t.tracker_matches(urls, ["source.example"]))
        self.assertFalse(t.tracker_matches(urls, ["abc"]))  # path/passkey never matches
        self.assertFalse(t.tracker_matches([""], ["source.example"]))


class Torznab(unittest.TestCase):
    def test_parse(self):
        xml = b"""<?xml version="1.0"?>
<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
<item><title>A</title><link>http://idx.example/dl/1</link><size>500</size></item>
<item><title>B</title><enclosure url="http://idx.example/dl/2" length="0" type="application/x-bittorrent"/>
<torznab:attr name="size" value="900"/></item>
</channel></rss>"""
        self.assertEqual(t.parse_torznab(xml), [
            {"title": "A", "size": 500, "link": "http://idx.example/dl/1"},
            {"title": "B", "size": 900, "link": "http://idx.example/dl/2"}])

    def test_error(self):
        with self.assertRaises(RuntimeError):
            t.parse_torznab(b'<error code="100" description="Invalid API Key"/>')


class SeedLimits(unittest.TestCase):
    def test_from_prowlarr_fields(self):
        f = [{"name": "torrentBaseSettings.seedRatio", "value": 2},
             {"name": "torrentBaseSettings.seedTime", "value": 600},
             {"name": "torrentBaseSettings.packSeedTime", "value": None}, {"name": "x", "value": 1}]
        self.assertEqual(t.seed_limits_from_fields(f), (2, 600, 600))
        self.assertEqual(t.seed_limits_from_fields([]), (None, None, None))

    def test_share_limits(self):
        lim = (1, 2880, 8640)
        self.assertEqual(t.share_limits_for(lim, {"a.mkv": 1, "a.nfo": 1}), (1.0, 2880))
        self.assertEqual(t.share_limits_for(lim, {"S01/e1.mkv": 1, "S01/e2.mkv": 1}), (1.0, 8640))
        self.assertEqual(t.share_limits_for((1, None, None), {"a.mkv": 1}), (1.0, -2))
        self.assertIsNone(t.share_limits_for((None, None, None), {"a.mkv": 1}))
        self.assertIsNone(t.share_limits_for(None, {"a.mkv": 1}))

    def test_only_prowlarr_targets(self):
        cfg = t.Config({"sources": "tracker-a.example"})
        cfg.prowlarr_url, cfg.prowlarr_key = "http://192.0.2.10:9696", "k"
        self.assertIsNone(t.prowlarr_seed_limits(cfg, "http://192.0.2.20/api"))


class QBitAdd(unittest.TestCase):
    def test_add_responses(self):
        self.assertTrue(t.add_accepted(b"Ok."))
        self.assertTrue(t.add_accepted(b""))
        self.assertTrue(t.add_accepted(b'{"added_torrent_ids":["ab"],"failure_count":0,"pending_count":0,"success_count":1}'))
        self.assertTrue(t.add_accepted(b'{"failure_count":0,"pending_count":1,"success_count":0}'))
        self.assertFalse(t.add_accepted(b'{"failure_count":1,"pending_count":0,"success_count":0}'))
        self.assertFalse(t.add_accepted(b"Fails."))


class FakeQB:
    """qBittorrent stand-in for settle_checks: each recheck finishes at once with the next result."""
    def __init__(self, results):
        self.results = list(results)  # progress after each recheck
        self.progress = self.results.pop(0)
        self.started = self.rechecks = 0
        self.tags = []

    def torrents(self, hashes=None):
        return [{"hash": "aa", "name": "Show.S01E01", "progress": self.progress,
                 "state": "stoppedUP" if self.progress >= 1 else "stoppedDL"}]

    def recheck(self, h):
        self.rechecks += 1
        self.progress = self.results.pop(0)

    def start(self, h):
        self.started += 1

    def add_tags(self, h, tag):
        self.tags.append(tag)


class SettleChecks(unittest.TestCase):
    def settle(self, results):
        db = t.open_db(":memory:")
        db.execute("INSERT INTO twins VALUES ('aa','bb','SiteA','Show.S01E01','2026-01-01T00:00:00','checking')")
        qb = FakeQB(results)
        cfg = t.Config({})
        cfg.check_timeout = 60
        orig, t.time.sleep = t.time.sleep, lambda s: None
        try:
            t.settle_checks(cfg, qb, db)
        finally:
            t.time.sleep = orig
        return qb, db.execute("SELECT status FROM twins").fetchone()[0]

    def test_lost_check_gets_one_more(self):
        qb, status = self.settle([0.0, 1.0])  # first check never ran, second verifies
        self.assertEqual((status, qb.rechecks, qb.started), ("seeding", 1, 1))

    def test_real_mismatch_stays_stopped(self):
        qb, status = self.settle([0.4, 0.4])
        self.assertEqual((status, qb.rechecks, qb.started), ("mismatch", 1, 0))
        self.assertEqual(len(qb.tags), 1)

    def test_good_twin_no_extra_check(self):
        qb, status = self.settle([1.0])
        self.assertEqual((status, qb.rechecks, qb.started), ("seeding", 0, 1))

    def test_failed_run_still_starts_its_twins(self):
        """A run that times out after adding a twin must still start it, not leave it for tomorrow."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "twinarr.db")
        qb = FakeQB([1.0])
        cfg = t.Config({})
        cfg.check_timeout = 60
        cfg.problems = lambda: []

        def failing_run(cfg, qb, db):
            db.execute("INSERT INTO twins VALUES ('aa','bb','SiteA','Show.S01E01','2026-01-01T00:00:00','checking')")
            db.commit()
            raise TimeoutError("timed out")

        saved = (t.DB_PATH, t.current_config, t.QBit, t.run_once, t.time.sleep)
        t.DB_PATH, t.current_config = path, lambda c=None: cfg
        t.QBit, t.run_once, t.time.sleep = (lambda *a: qb), failing_run, (lambda s: None)
        try:
            with self.assertLogs("twinarr", level="ERROR"):
                t.do_run("test")
        finally:
            t.DB_PATH, t.current_config, t.QBit, t.run_once, t.time.sleep = saved
        db = t.open_db(path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT status FROM twins").fetchone()[0], "seeding")
        self.assertEqual(qb.started, 1)
        self.assertIn("timed out", db.execute("SELECT error FROM runs").fetchone()[0])


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


class BusyOpener:
    """Times out `stalls` times, then answers."""
    def __init__(self, stalls, body=b"[]"):
        self.stalls, self.body, self.calls = stalls, body, 0

    def open(self, req, timeout=None):
        self.calls += 1
        if self.calls <= self.stalls:
            raise t.urllib.error.URLError(TimeoutError("timed out"))
        return FakeResponse(self.body)


class BusyQBit(unittest.TestCase):
    def call(self, stalls, retry=True):
        qb = t.QBit("http://qbit.example", "", "", timeout=1)
        qb.opener = BusyOpener(stalls)
        orig, t.time.sleep = t.time.sleep, lambda s: None
        try:
            with self.assertLogs("twinarr", level="WARNING") if stalls and retry else nullcontext():
                return qb, qb._req("/api/v2/torrents/info", retry=retry)
        finally:
            t.time.sleep = orig

    def test_busy_qbit_is_asked_again(self):
        qb, res = self.call(2)
        self.assertEqual((res, qb.opener.calls), ([], 3))

    def test_gives_up_after_retries(self):
        with self.assertRaises(t.urllib.error.URLError):
            self.call(5)

    def test_no_retry_when_asked(self):
        with self.assertRaises(t.urllib.error.URLError):
            self.call(1, retry=False)


class InjectQB:
    """qBittorrent stand-in for inject_twin / apply_seed_limits."""
    def __init__(self, add_times_out=False, appears=True, lost_limit_sets=0):
        self.add_times_out, self.appears = add_times_out, appears
        self.lost = lost_limit_sets
        self.limit_sets = self.rechecks = 0
        self.limits = (-2, -2)
        self.skip, self.progress, self.started = None, 0.0, 0

    def add_stopped(self, *a, skip_checking=False):
        self.skip = skip_checking
        if self.add_times_out:
            raise TimeoutError("timed out")

    def wait_for(self, h, seconds):
        return {"hash": h} if self.appears else None

    def torrents(self, hashes=None):
        return [{"hash": "aa", "ratio_limit": self.limits[0], "seeding_time_limit": self.limits[1],
                 "progress": self.progress}]

    def start(self, h):
        self.started += 1

    def set_share_limits(self, h, ratio, minutes):
        self.limit_sets += 1
        if self.limit_sets > self.lost:
            self.limits = (ratio, minutes)

    def recheck(self, h):
        self.rechecks += 1


class InjectTwin(unittest.TestCase):
    SRC = {"hash": "bb", "name": "Show.S01E01", "save_path": "/media/tv", "category": "tv"}
    FILES = {"Show.S01E01.mkv": 100}

    def inject(self, qb):
        db = t.open_db(":memory:")
        cfg = t.Config({})
        cfg.qbit_timeout = 1
        cache = {"SiteA": (1.0, 4320, 4320)}  # seed limits, no Prowlarr lookup
        orig, t.time.sleep = t.time.sleep, lambda s: None
        try:
            with self.assertLogs("twinarr", level="INFO"):
                t.inject_twin(cfg, qb, db, cache, "SiteA", "http://idx.example/1/api",
                              self.SRC, b"", "aa", self.FILES)
        finally:
            t.time.sleep = orig
            self.rows = db.execute("SELECT twin_hash, status FROM twins").fetchall()

    def test_normal_add(self):
        qb = InjectQB()
        self.inject(qb)
        self.assertEqual((self.rows, qb.rechecks, qb.limits), ([("aa", "checking")], 1, (1.0, 4320)))

    def test_timed_out_add_that_was_accepted_is_finished(self):
        """qBittorrent too busy to answer the add, but it took the twin: limits, recheck, record."""
        qb = InjectQB(add_times_out=True)
        self.inject(qb)
        self.assertEqual((self.rows, qb.rechecks, qb.limits), ([("aa", "checking")], 1, (1.0, 4320)))

    def test_timed_out_add_that_never_appears_fails(self):
        qb = InjectQB(add_times_out=True, appears=False)
        with self.assertRaises(TimeoutError):
            self.inject(qb)
        self.assertEqual((self.rows, qb.rechecks), ([], 0))

    def test_lost_seed_limits_are_sent_again(self):
        qb = InjectQB(lost_limit_sets=1)
        self.inject(qb)
        self.assertEqual((qb.limit_sets, qb.limits), (2, (1.0, 4320)))


def make_torrent(files, plen=64):
    """files = [(name parts or None for padding, bytes)] -> (meta dict for benc, {path: bytes})."""
    blob = b"".join(d for _, d in files)
    pieces = b"".join(hashlib.sha1(blob[i:i + plen]).digest() for i in range(0, len(blob), plen))
    info = {"name": "Movie.2026.1080p-GRP", "piece length": plen, "pieces": pieces, "files": []}
    disk = {}
    for parts, data in files:
        if parts is None:
            info["files"].append({"length": len(data), "path": [".pad", str(len(data))], "attr": "p"})
        else:
            info["files"].append({"length": len(data), "path": parts})
            disk["/".join(["Movie.2026.1080p-GRP"] + parts)] = data
    return {"info": info}, disk


class SpotCheck(unittest.TestCase):
    FILES = [(["Movie.mkv"], bytes(range(256)) * 5), (None, b"\0" * 20), (["Subs", "en.srt"], b"subtitle " * 30)]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        meta, disk = make_torrent(self.FILES)
        self.meta = t.bdecode(benc(meta))[0]
        for rel, data in disk.items():
            path = os.path.join(self.tmp.name, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        self.disk = disk

    def test_same_data_passes(self):
        self.assertTrue(t.spot_check(self.meta, self.tmp.name, count=100))  # every piece, across file + pad edges

    def test_changed_byte_fails(self):
        path = os.path.join(self.tmp.name, "Movie.2026.1080p-GRP", "Movie.mkv")
        with open(path, "r+b") as f:
            f.seek(0)
            f.write(b"\xff")
        self.assertIs(t.spot_check(self.meta, self.tmp.name), False)

    def test_missing_or_other_size_is_unknown(self):
        self.assertIsNone(t.spot_check(self.meta, os.path.join(self.tmp.name, "elsewhere")))
        with open(os.path.join(self.tmp.name, "Movie.2026.1080p-GRP", "Subs", "en.srt"), "ab") as f:
            f.write(b"x")
        self.assertIsNone(t.spot_check(self.meta, self.tmp.name))

    def test_path_map(self):
        pm = t.parse_path_map("/media/movies=" + self.tmp.name)
        self.assertTrue(t.spot_check(self.meta, "/media/movies", pm))
        self.assertEqual(t.map_path("/media/moviesX/a", pm), "/media/moviesX/a")

    def test_sample_spread(self):
        self.assertEqual(t.spot_pieces(3, 8), [0, 1, 2])
        got = t.spot_pieces(1000, 8)
        self.assertEqual((len(got), got[0], got[-1]), (8, 0, 999))
        self.assertNotEqual(got, t.spot_pieces(1000, 8))   # a fresh draw each time (equal twice: ~1 in 10^15)

    def test_twin_right_only_at_the_old_fixed_samples_fails(self):
        """Audit 2026-12-08: the samples used to depend only on the piece count, so an uploader could make a twin
        whose every other piece is wrong. Now the in-between samples are random."""
        info = self.meta[b"info"]
        n = len(info[b"pieces"]) // 20
        old = {round(i * (n - 1) / 7) for i in range(8)}
        info[b"pieces"] = b"".join(info[b"pieces"][i * 20:(i + 1) * 20] if i in old else b"\x00" * 20 for i in range(n))
        self.assertIs(t.spot_check(self.meta, self.tmp.name), False)

    def test_paths_leaving_the_save_folder_fail(self):
        for bad in ("/etc", "..", "a/../../b", "a//b", "."):
            self.assertFalse(t.safe_rel(bad), bad)
        self.assertTrue(t.safe_rel("Movie.2026.1080p-GRP/Subs/en.srt"))
        self.meta[b"info"][b"files"][0][b"path"] = [b"..", b"..", b"Movie.mkv"]
        self.assertIs(t.spot_check(self.meta, self.tmp.name), False)


class SpotInject(unittest.TestCase):
    """VERIFY=spot: a twin whose samples match is added with skip_checking and started, no recheck."""
    def run_inject(self, tamper=False, progress=1.0):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        meta, disk = make_torrent([(["Movie.mkv"], os.urandom(1000))])
        for rel, data in disk.items():
            os.makedirs(os.path.join(tmp.name, os.path.dirname(rel)), exist_ok=True)
            with open(os.path.join(tmp.name, rel), "wb") as f:
                f.write(b"\0" * len(data) if tamper else data)
        qb = InjectQB()
        qb.progress = progress
        db = t.open_db(":memory:")
        cfg = t.Config({})
        cfg.verify = "spot"
        src = {"hash": "bb", "name": "Movie.2026", "save_path": tmp.name, "category": "movies"}
        orig, t.time.sleep = t.time.sleep, lambda s: None
        try:
            with self.assertLogs("twinarr", level="INFO"):
                added = t.inject_twin(cfg, qb, db, {"SiteA": (1.0, 4320, 4320)}, "SiteA",
                                      "http://idx.example/1/api", src, benc(meta), "aa", {"Movie.mkv": 1000})
        finally:
            t.time.sleep = orig
        return added, qb, db.execute("SELECT status FROM twins").fetchall()

    def test_match_starts_without_recheck(self):
        added, qb, rows = self.run_inject()
        self.assertEqual((added, qb.skip, qb.rechecks, qb.started, rows), (True, True, 0, 1, [("seeding",)]))

    def test_mismatch_is_never_added(self):
        added, qb, rows = self.run_inject(tamper=True)
        self.assertEqual((added, qb.skip, qb.started, rows), (False, None, 0, [("mismatch",)]))

    def test_not_100_falls_back_to_full_check(self):
        added, qb, rows = self.run_inject(progress=0.0)
        self.assertEqual((added, qb.rechecks, qb.started, rows), (True, 1, 0, [("checking",)]))


class QueuedRecheck(unittest.TestCase):
    def test_queued_recheck_is_not_a_mismatch(self):
        """The recheck sits queued (still 0%, not 'checking') for a few polls, then verifies."""
        class SlowQB(FakeQB):
            polls = 0

            def recheck(self, h):
                self.rechecks += 1
                t.RECHECKED[h] = t.time.time()
                self.polls = 3

            def torrents(self, hashes=None):
                if self.polls:
                    self.polls -= 1
                    if not self.polls:
                        self.progress = 1.0
                return super().torrents(hashes)

        db = t.open_db(":memory:")
        db.execute("INSERT INTO twins VALUES ('aa','bb','SiteA','Show.S01E01','2026-01-01T00:00:00','checking')")
        qb = SlowQB([0.0])
        cfg = t.Config({})
        cfg.check_timeout = 60
        orig, t.time.sleep = t.time.sleep, lambda s: None
        try:
            with self.assertLogs("twinarr", level="INFO"):
                t.settle_checks(cfg, qb, db)
        finally:
            t.time.sleep = orig
            t.RECHECKED.clear()
        self.assertEqual((db.execute("SELECT status FROM twins").fetchone()[0], qb.rechecks, qb.started),
                         ("seeding", 1, 1))


class Config(unittest.TestCase):
    def test_targets(self):
        self.assertEqual(t.parse_targets("one|http://p.example/1/api, two|https://p.example/2/api"),
                         [("one", "http://p.example/1/api"), ("two", "https://p.example/2/api")])
        for bad in ("noname", "x|ftp://a", "|http://a"):
            with self.assertRaises(ValueError):
                t.parse_targets(bad)

    def test_redact(self):
        self.assertEqual(t.redact("http://x/api?apikey=SECRET&q=1"), "http://x/api?apikey=***&q=1")

    def test_next_run(self):
        base = datetime(2030, 1, 1, 4, 0)
        self.assertEqual(t.next_run("03:30", base), datetime(2030, 1, 2, 3, 30))
        self.assertEqual(t.next_run("05:00", base), datetime(2030, 1, 1, 5, 0))


class SavedSettings(unittest.TestCase):
    def setUp(self):
        self.old = dict(os.environ)
        os.environ.update({"SOURCE_TRACKERS": "env-src.example", "TARGETS": "envt|http://idx.example/1/api",
                           "PROWLARR_URL": "http://prowlarr.example:9696", "PROWLARR_APIKEY": "k"})

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old)

    def test_env_only(self):
        cfg = t.Config({})
        self.assertEqual(cfg.sources, ["env-src.example"])
        self.assertEqual(cfg.targets, [("envt", "http://idx.example/1/api")])
        self.assertEqual(cfg.problems(), [])

    def test_saved_wins(self):
        cfg = t.Config({"sources": "a.example,b.example", "run_at": "05:15", "mode": "inject",
                        "targets": '[{"id": 7, "name": "Seven"}]'})
        self.assertEqual(cfg.sources, ["a.example", "b.example"])
        self.assertEqual(cfg.targets, [("Seven", "http://prowlarr.example:9696/7/api")])
        self.assertEqual((cfg.run_at, cfg.mode, cfg.apikey), ("05:15", "inject", "k"))

    def test_problems(self):
        cfg = t.Config({"sources": "", "targets": "[]"})
        self.assertEqual(len(cfg.problems()), 2)

    def test_valid_time(self):
        self.assertTrue(t.valid_time("03:30"))
        for bad in ("24:00", "3:7", "aa:bb", ""):
            self.assertFalse(t.valid_time(bad))


class WebUI(unittest.TestCase):
    """Start the real web server on a free port with a temp database (no qBittorrent needed)."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        import threading
        cls.tmp = tempfile.mkdtemp()
        cls.old = dict(os.environ)
        os.environ.update({"SOURCE_TRACKERS": "", "TARGETS": "", "QBIT_URL": "http://127.0.0.1:9",
                           "UI_PASSWORD": "pw"})
        os.environ.pop("PROWLARR_URL", None)
        t.DB_PATH = os.path.join(cls.tmp, "twinarr.db")
        t.db_conn().close()
        cls.srv = t.ThreadingHTTPServer(("127.0.0.1", 0), t.Web)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        os.environ.clear()
        os.environ.update(cls.old)

    def req(self, path, data=None, auth=True, origin=True):
        import base64
        import urllib.error
        import urllib.parse
        import urllib.request
        h = {}
        if auth:
            h["Authorization"] = "Basic " + base64.b64encode(b"x:pw").decode()
        if origin:
            h["Origin"] = self.base
        body = urllib.parse.urlencode(data, doseq=True).encode() if data is not None else None
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, data=body, headers=h)) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_auth_and_pages(self):
        self.assertEqual(self.req("/", auth=False)[0], 401)
        self.assertEqual(self.req("/health", auth=False)[0], 200)
        code, body = self.req("/")
        self.assertEqual(code, 200)
        self.assertIn("Not set up", body)
        code, body = self.req("/settings")
        self.assertEqual(code, 200)
        self.assertIn("Could not read qBittorrent", body)

    def test_settings_post(self):
        self.assertEqual(self.req("/settings", {"run_at": "04:45", "mode": "report"}, origin=False)[0], 403)
        code, body = self.req("/settings", {"run_at": "04:45", "mode": "inject", "src": ["One.Example"],
                                            "src_extra": "two.example, bad host!"})
        self.assertIn("Saved.", body)
        cfg = t.current_config()
        self.assertEqual((cfg.run_at, cfg.mode, cfg.sources), ("04:45", "inject", ["one.example", "two.example"]))
        self.assertIn("Not saved", self.req("/settings", {"run_at": "99:00", "mode": "report"})[1])

    def test_non_ascii_ui_password(self):
        import base64
        import http.client
        os.environ["UI_PASSWORD"] = "pässwörd"
        try:
            for pw, want in (("pässwörd", 200), ("wrong", 401)):
                c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
                c.request("GET", "/settings", headers={
                    "Authorization": "Basic " + base64.b64encode(("x:" + pw).encode()).decode()})
                r = c.getresponse()
                r.read()
                c.close()
                self.assertEqual(r.status, want)
        finally:
            os.environ["UI_PASSWORD"] = "pw"

    def test_no_password_refuses_unknown_host_names(self):
        """Without UI_PASSWORD and before the first login only IPs, localhost and ALLOWED_HOSTS work."""
        import http.client
        old = os.environ.get("ALLOWED_HOSTS")
        os.environ.update({"UI_PASSWORD": "", "ALLOWED_HOSTS": "twinarr.lan"})
        try:
            def get(host):
                c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
                c.request("GET", "/", headers={"Host": host})
                r = c.getresponse()
                r.read()
                c.close()
                return r.status
            # no login yet: known names are sent to "create admin login", unknown names are refused
            self.assertEqual(get("rebind.attacker.example:8383"), 403)
            self.assertEqual(get("127.0.0.1:8383"), 303)
            self.assertEqual(get("localhost"), 303)
            self.assertEqual(get("TwinArr.lan:8383"), 303)
        finally:
            if old is None:
                os.environ.pop("ALLOWED_HOSTS", None)
            else:
                os.environ["ALLOWED_HOSTS"] = old
            os.environ["UI_PASSWORD"] = "pw"


class WebLogin(unittest.TestCase):
    """0.5.0: no UI_PASSWORD -> the first visitor creates the admin login, then a sign-in page."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        import threading
        cls.tmp = tempfile.mkdtemp()
        cls.old = dict(os.environ)
        os.environ.update({"SOURCE_TRACKERS": "", "TARGETS": "", "QBIT_URL": "http://127.0.0.1:9",
                           "UI_PASSWORD": "", "ALLOWED_HOSTS": ""})
        os.environ.pop("PROWLARR_URL", None)
        cls.old_db = t.DB_PATH
        t.DB_PATH = os.path.join(cls.tmp, "twinarr.db")
        t.db_conn().close()
        cls.srv = t.ThreadingHTTPServer(("127.0.0.1", 0), t.Web)
        cls.port = cls.srv.server_address[1]
        cls.origin = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        t.DB_PATH = cls.old_db
        os.environ.clear()
        os.environ.update(cls.old)

    def setUp(self):
        c = t.db_conn()
        t.reset_login(c)
        c.close()
        t.FAILS.clear()

    def call(self, method, path, form=None, cookie=None, origin=True, host=None):
        import http.client
        import urllib.parse
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        if origin:
            h["Origin"] = self.origin
        if cookie:
            h["Cookie"] = f"{t.COOKIE}={cookie}"
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        text = r.read().decode()
        c.close()
        return r.status, r.getheader("Location"), r.getheader("Set-Cookie") or "", text

    def setup(self, user="owner", pw="correct horse battery", pw2=None, **kw):
        return self.call("POST", "/setup", {"user": user, "pw": pw, "pw2": pw if pw2 is None else pw2}, **kw)

    @staticmethod
    def cookie_value(set_cookie):
        return set_cookie.split(";", 1)[0].split("=", 1)[1]

    def test_first_start_sends_everyone_to_setup(self):
        self.assertEqual(self.call("GET", "/")[:2], (303, "/setup"))
        self.assertEqual(self.call("POST", "/run")[:2], (303, "/setup"))
        self.assertEqual(self.call("GET", "/health")[0], 200)
        code, _, _, body = self.call("GET", "/setup")
        self.assertEqual(code, 200)
        self.assertIn("first person", body)
        self.assertEqual(self.call("GET", "/login")[:2], (303, "/setup"))

    def test_setup_checks_input_and_origin(self):
        self.assertEqual(self.setup(origin=False)[0], 403)
        self.assertIn("at least 12", self.setup(pw="short")[3])
        self.assertIn("different", self.setup(pw2="something else entirely")[3])
        self.assertIn("User name", self.setup(user="bad name<x>")[3])
        self.assertIsNone(t.get_login())

    def test_rebinding_page_cannot_claim_the_login(self):
        self.assertEqual(self.setup(host="rebind.attacker.example")[0], 403)
        self.assertEqual(self.call("GET", "/setup", host="rebind.attacker.example")[0], 403)
        self.assertIsNone(t.get_login())

    def test_first_person_wins_and_gets_signed_in(self):
        code, where, set_cookie, _ = self.setup()
        self.assertEqual((code, where), (303, "/"))
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        self.assertEqual(self.call("GET", "/", cookie=self.cookie_value(set_cookie))[0], 200)
        # a second person cannot replace it
        self.assertEqual(self.setup(user="intruder", pw="another password!!")[:2], (303, "/login"))
        self.assertEqual(self.call("GET", "/setup")[:2], (303, "/login"))
        self.assertEqual(t.get_login()[0], "owner")
        self.assertFalse(t.create_login("intruder", "another password!!"))

    def test_password_is_stored_hashed(self):
        self.setup()
        stored = t.get_login()[1]
        self.assertNotIn("correct horse battery", stored)
        self.assertTrue(stored.startswith("pbkdf2_sha256$600000$"))
        self.assertTrue(t.check_pw("correct horse battery", stored))
        self.assertFalse(t.check_pw("correct horse batterx", stored))

    def test_sign_in_page_and_cookies(self):
        self.setup()
        self.assertEqual(self.call("GET", "/")[:2], (303, "/login"))
        self.assertEqual(self.call("GET", "/", cookie="forged")[:2], (303, "/login"))
        login = t.get_login()
        self.assertEqual(self.call("GET", "/", cookie=t.make_session("owner", login[2], days=-1))[0], 303)
        self.assertEqual(self.call("GET", "/", cookie=t.make_session("owner", "00" * 32))[0], 303)
        self.assertEqual(self.call("GET", "/settings", cookie=t.make_session("owner", login[2]))[0], 200)
        self.assertIn("Wrong", self.call("POST", "/login", {"user": "owner", "pw": "nope nope nope"})[3])
        self.assertIn("Wrong", self.call("POST", "/login", {"user": "other", "pw": "correct horse battery"})[3])
        self.assertEqual(self.call("POST", "/login", {"user": "owner", "pw": "correct horse battery"},
                                   origin=False)[0], 403)
        code, where, set_cookie, _ = self.call("POST", "/login", {"user": "owner", "pw": "correct horse battery"})
        self.assertEqual((code, where), (303, "/"))
        self.assertEqual(self.call("GET", "/", cookie=self.cookie_value(set_cookie))[0], 200)
        code, where, set_cookie, _ = self.call("POST", "/logout")
        self.assertEqual((code, where), (303, "/login"))
        self.assertIn("Max-Age=0", set_cookie)

    def test_reset_login_drops_old_cookies(self):
        _, _, set_cookie, _ = self.setup()
        c = t.db_conn()
        t.reset_login(c)
        c.close()
        self.setup(user="owner", pw="a brand new password")
        self.assertEqual(self.call("GET", "/", cookie=self.cookie_value(set_cookie))[0], 303)

    def test_sign_out_ends_copied_sessions(self):
        _, _, set_cookie, _ = self.setup()
        mine = self.cookie_value(set_cookie)
        copied = t.make_session("owner", t.get_login()[2])
        self.call("POST", "/logout", cookie="forged")  # not signed in: changes nothing
        self.assertEqual(self.call("GET", "/", cookie=copied)[0], 200)
        self.call("POST", "/logout", cookie=mine)
        self.assertEqual(self.call("GET", "/", cookie=copied)[0], 303)

    def test_secure_cookie_behind_https_proxy(self):
        import http.client
        import urllib.parse
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("POST", "/setup", body=urllib.parse.urlencode(
            {"user": "owner", "pw": "correct horse battery", "pw2": "correct horse battery"}),
            headers={"Host": f"127.0.0.1:{self.port}", "Origin": self.origin, "X-Forwarded-Proto": "https",
                     "Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse()
        r.read()
        c.close()
        self.assertIn("; Secure", r.getheader("Set-Cookie"))
        self.assertNotIn("Secure", self.call("POST", "/login", {"user": "owner", "pw": "correct horse battery"})[2])

    def test_bad_content_length_does_not_hang(self):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("POST", "/login", skip_host=True)
        c.putheader("Host", f"127.0.0.1:{self.port}")
        c.putheader("Origin", self.origin)
        c.putheader("Content-Length", "-1")
        c.endheaders()
        self.assertEqual(c.getresponse().status, 413)  # refused at once, no waiting for a body
        c.close()

    def test_oversized_form_refused(self):
        _, _, set_cookie, _ = self.setup()
        before = t.current_config().run_at
        code = self.call("POST", "/settings", {"run_at": "04:45", "mode": "report", "pad": "x" * 70000},
                         cookie=self.cookie_value(set_cookie))[0]
        self.assertEqual(code, 413)
        self.assertEqual(t.current_config().run_at, before)

    def test_attempt_limit_is_atomic(self):
        import threading
        t.FAILS["127.0.0.1"] = (t.MAX_FAILS - 1, __import__("time").time())
        got = []
        threads = [threading.Thread(target=lambda: got.append(t.take_attempt("127.0.0.1"))) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(got.count(True), 1)

    def test_too_many_failed_sign_ins(self):
        self.setup()
        t.FAILS["127.0.0.1"] = (t.MAX_FAILS, __import__("time").time())
        code, _, _, body = self.call("POST", "/login", {"user": "owner", "pw": "correct horse battery"})
        self.assertEqual(code, 429)
        self.assertIn("Too many", body)


if __name__ == "__main__":
    unittest.main()
