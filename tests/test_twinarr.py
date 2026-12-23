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

    def test_tracker_matches_whole_host_names(self):
        # 0.5.2: a source is a host name or a parent domain, never a piece of one
        m = t.tracker_matches
        self.assertTrue(m(["https://source.example/announce"], ["source.example"]))
        self.assertTrue(m(["https://Tracker.Source.Example/announce"], ["source.example"]))
        self.assertFalse(m(["https://notsource.example/announce"], ["source.example"]))
        self.assertFalse(m(["https://source.example.attacker.test/announce"], ["source.example"]))
        self.assertFalse(m(["https://tracker.source.example/announce"], ["source"]))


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

    def test_prowlarr_key_stays_on_prowlarr(self):
        os.environ["TARGETS"] = "p|http://prowlarr.example:9696/3/api, other|https://idx.example/api"
        os.environ.pop("TORZNAB_APIKEY", None)
        cfg = t.Config({})
        self.assertEqual(cfg.key_for("http://prowlarr.example:9696/3/api"), "k")
        self.assertEqual(cfg.key_for("https://idx.example/api"), "")
        self.assertEqual(cfg.key_for("http://prowlarr.example.evil.test:9696/3/api"), "")
        self.assertEqual(cfg.key_for("http://prowlarr.example:9697/3/api"), "")
        os.environ["TORZNAB_APIKEY"] = "own"
        self.assertEqual(t.Config({}).key_for("https://idx.example/api"), "own")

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

    def test_basic_auth_attempt_limit(self):
        import base64
        import urllib.error
        import urllib.request
        def get(pw):
            h = {"Authorization": "Basic " + base64.b64encode(f"x:{pw}".encode()).decode()}
            try:
                with urllib.request.urlopen(urllib.request.Request(self.base + "/", headers=h)) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        t.FAILS.clear()
        try:
            for _ in range(10):
                self.assertEqual(get("pw"), 200, "right password is never counted")
            codes = [get("wrong") for _ in range(t.MAX_FAILS + 2)]
            self.assertEqual(codes[:t.MAX_FAILS], [401] * t.MAX_FAILS)
            self.assertEqual(codes[-1], 429)
            self.assertEqual(get("pw"), 429, "locked out for the window even with the right password")
        finally:
            t.FAILS.clear()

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

    def call(self, method, path, form=None, cookie=None, origin=True, host=None, headers=None):
        import http.client
        import urllib.parse
        h = {"Host": host or f"127.0.0.1:{self.port}", **(headers or {})}
        if origin:
            h["Origin"] = origin if isinstance(origin, str) else self.origin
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

    def test_logo_served_without_login(self):
        """0.5.7: the logo and home-screen icon load before sign-in, as images, with no active content."""
        import http.client
        import re
        for path, ctype in (("/logo.svg", "image/svg+xml"), ("/apple-touch-icon.png", "image/png")):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
            r = c.getresponse()
            self.assertTrue(r.read())
            c.close()
            self.assertEqual((r.status, r.getheader("Content-Type"), r.getheader("X-Content-Type-Options")), (200, ctype, "nosniff"))
        self.assertIsNone(re.search(rb"<script|foreignObject|href=|@import|\son[a-z]+=", t.LOGO_SVG, re.I))
        self.assertEqual((t.TOUCH_ICON_PNG[1:4], int.from_bytes(t.TOUCH_ICON_PNG[16:20], "big")), (b"PNG", 180))
        status, _, _, text = self.call("GET", "/setup")
        self.assertIn("<link rel='icon' type='image/svg+xml' href='/logo.svg'>", text)
        self.assertEqual(self.call("GET", "/settings")[:2], (303, "/setup"))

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
        os.environ["TRUSTED_PROXIES"] = "127.0.0.1"
        try:
            https = f"https://127.0.0.1:{self.port}"
            code, _, set_cookie, _ = self.setup(origin=https, headers={"X-Forwarded-Proto": "https"})
            self.assertEqual(code, 303)
            self.assertIn("; Secure", set_cookie)
            # the same trusted proxy over plain http: no Secure flag
            code, _, set_cookie, _ = self.call("POST", "/login", {"user": "owner", "pw": "correct horse battery"})
            self.assertEqual(code, 303)
            self.assertNotIn("Secure", set_cookie)
        finally:
            os.environ.pop("TRUSTED_PROXIES", None)

    def test_forwarded_proto_ignored_from_unknown_peer(self):
        # 0.5.2: any client could send X-Forwarded-Proto; only TRUSTED_PROXIES are believed
        code, _, set_cookie, _ = self.setup(headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(code, 303)
        self.assertNotIn("Secure", set_cookie)

    def test_origin_scheme_must_match(self):
        # 0.5.2: same host name but another scheme is another origin
        self.assertEqual(self.setup(origin=f"https://127.0.0.1:{self.port}")[0], 403)
        self.assertEqual(self.setup(origin=f"https://127.0.0.1:{self.port}",
                                    headers={"X-Forwarded-Proto": "https"})[0], 403)  # untrusted peer
        self.assertIsNone(t.get_login())
        os.environ["TRUSTED_PROXIES"] = "127.0.0.1"
        try:  # behind a trusted https proxy the http origin is the foreign one
            self.assertEqual(self.setup(headers={"X-Forwarded-Proto": "https"})[0], 403)
            self.assertIsNone(t.get_login())
        finally:
            os.environ.pop("TRUSTED_PROXIES", None)

    def test_trusted_proxies_setting(self):
        os.environ["TRUSTED_PROXIES"] = "192.0.2.10, 198.51.100.0/24, not-an-ip"
        try:
            nets = t.Config().trusted_proxies
        finally:
            os.environ.pop("TRUSTED_PROXIES", None)
        self.assertTrue(t.peer_trusted("192.0.2.10", nets))
        self.assertTrue(t.peer_trusted("198.51.100.7", nets))
        self.assertFalse(t.peer_trusted("192.0.2.11", nets))
        self.assertFalse(t.peer_trusted("::ffff:192.0.2.11", nets))
        self.assertTrue(t.peer_trusted("::ffff:192.0.2.10", nets))
        self.assertFalse(t.peer_trusted("192.0.2.10", t.Config().trusted_proxies))  # default: none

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

    def test_headers_on_every_page(self):
        import http.client
        for path in ("/setup", "/health", "/", "/nope"):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
            r = c.getresponse()
            r.read()
            c.close()
            self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy"), path)
            self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff", path)

    def test_chunked_form_refused(self):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request("POST", "/login", body=iter([b"user=a"]), encode_chunked=True,
                  headers={"Host": f"127.0.0.1:{self.port}", "Origin": self.origin, "Transfer-Encoding": "chunked"})
        self.assertEqual(c.getresponse().status, 411)
        c.close()

    def test_unread_form_is_not_the_next_request(self):
        """A refused post closes the connection, so a request hidden in its body is never answered."""
        import socket
        hidden = f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n"
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall((f"POST /login HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: http://evil.example\r\n"
                   f"Content-Length: {len(hidden)}\r\n\r\n{hidden}").encode())
        out = b""
        while True:
            try:
                chunk = s.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            out += chunk
        s.close()
        self.assertEqual(out.count(b"HTTP/1.1 "), 1)
        self.assertIn(b" 403 ", out)

    def test_health_checks_the_database(self):
        import sqlite3
        from unittest import mock
        with mock.patch.object(t, "db_conn", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertEqual(self.call("GET", "/health")[0], 503)
        self.assertEqual(self.call("GET", "/health")[0], 200)

    def test_foreign_database_still_starts(self):
        """The file mode cannot be changed (other owner, network share): a warning, and the command still works."""
        import contextlib
        import io
        from unittest import mock
        with mock.patch.dict(os.environ, {"DATA_DIR": self.tmp}), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(t.os, "chmod", side_effect=PermissionError("not the owner")) as ch:
            self.assertEqual(t.main(["reset-login"]), 0)
            ch.assert_called_once()

    def test_interrupted_run_is_shown(self):
        c = t.db_conn()
        c.execute("INSERT INTO runs (started_at, trigger, mode) VALUES ('2026-01-01T00:00:00', 'schedule', 'report')")
        c.execute("INSERT INTO runs (started_at, finished_at, trigger) VALUES ('2026-01-01T00:00:00', 'x', 'manual')")
        t.close_interrupted_runs(c)
        self.assertEqual([r[0] for r in c.execute("SELECT error FROM runs ORDER BY id DESC LIMIT 2")],
                         [None, "interrupted by a restart"])
        c.execute("DELETE FROM runs")
        c.commit()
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


class DownloadHosts(unittest.TestCase):
    """0.5.2: a Torznab answer cannot make Twinarr open any URL it likes (SSRF into the local network).
    One local server stands for both the indexer (as 127.0.0.1) and an internal service (as localhost)."""

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import BaseHTTPRequestHandler
        hits = cls.hits = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append((self.headers.get("Host", "").split(":")[0], self.path))
                if self.path.startswith("/1/go"):
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost:{cls.port}/internal-redirected")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"not a torrent"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.srv = t.ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    class QB:
        def torrents(self, hashes=None):
            return [{"hash": "aa", "name": "Show.S01E01.mkv", "progress": 1, "state": "uploading", "tags": "",
                     "tracker": "https://tracker.source.example/a/announce"}]

        def trackers(self, h):
            return []

        def files(self, h):
            return {"Show.S01E01.mkv": 1000}

    def test_search_redirect_stays_on_indexer(self):
        self.hits.clear()
        with self.assertRaises(ValueError):
            t.torznab_search(f"http://127.0.0.1:{self.port}/1/go", "", "Show")
        self.assertNotIn(("localhost", "/internal-redirected"), self.hits)
        self.assertIn(("127.0.0.1", "/1/go?t=search&q=Show"), self.hits)

    def run_with(self, links, download_hosts=()):
        from types import SimpleNamespace
        cfg = SimpleNamespace(sources=["source.example"], targets=[("idx", f"http://127.0.0.1:{self.port}/1/api")],
                              delay=0, mode="report", tag="twinarr", apikey="",
                              download_hosts=list(download_hosts), key_for=lambda url: "")
        old = t.torznab_search
        t.torznab_search = lambda url, key, q: [{"title": "x", "size": 1000, "link": u} for u in links]
        self.hits.clear()
        try:
            with self.assertLogs("twinarr", "INFO"):
                t.run_once(cfg, self.QB(), t.open_db(":memory:"))
        finally:
            t.torznab_search = old
        return list(self.hits)

    def test_link_to_another_host_is_never_opened(self):
        hits = self.run_with([f"http://localhost:{self.port}/internal", f"http://127.0.0.1:{self.port}/1/download"])
        self.assertNotIn(("localhost", "/internal"), hits)
        self.assertIn(("127.0.0.1", "/1/download"), hits)  # the indexer's own download link still works

    def test_redirect_to_another_host_is_not_followed(self):
        hits = self.run_with([f"http://127.0.0.1:{self.port}/1/go"])
        self.assertIn(("127.0.0.1", "/1/go"), hits)
        self.assertNotIn(("localhost", "/internal-redirected"), hits)

    def test_download_hosts_setting_allows_more_hosts(self):
        hits = self.run_with([f"http://127.0.0.1:{self.port}/1/go"], download_hosts=["localhost"])
        self.assertIn(("localhost", "/internal-redirected"), hits)

    def test_rule(self):
        ok = t.download_allowed
        idx = "http://prowlarr:9696/2/api"
        self.assertTrue(ok("http://prowlarr:9696/2/download?apikey=k&link=x", idx, []))
        self.assertTrue(ok("HTTPS://PROWLARR/2/download", idx, []))
        self.assertFalse(ok("file:///etc/passwd", idx, []))
        self.assertFalse(ok("ftp://prowlarr/x.torrent", idx, []))
        self.assertFalse(ok("http://169.254.169.254/latest/meta-data", idx, []))
        self.assertFalse(ok("http://prowlarr.attacker.test/x", idx, []))
        self.assertFalse(ok("http://evilprowlarr/x", idx, []))
        self.assertFalse(ok("http://[bad/x", idx, []))
        self.assertFalse(ok("", idx, []))
        self.assertTrue(ok("https://dl.tracker-b.example/t/1", idx, ["tracker-b.example"]))
        self.assertFalse(ok("https://tracker-b.example.attacker.test/t/1", idx, ["tracker-b.example"]))
        self.assertTrue(ok("http://192.0.2.10/x", idx, ["192.0.2.10"]))
        self.assertFalse(ok("http://1.192.0.2.10/x", idx, ["192.0.2.10"]))  # IPs match exactly



class BadIndexerAnswers(unittest.TestCase):
    """0.5.6: one broken .torrent (or one add qBittorrent refuses) costs only that result, never the whole run."""

    class QB:
        def __init__(self, refuse=()):
            self.refuse, self.added = list(refuse), []

        def torrents(self, hashes=None):
            if hashes:
                return [{"hash": hashes, "progress": 0, "ratio_limit": -2, "seeding_time_limit": -2}]
            return [{"hash": "aa", "name": "Show.S01E01.1080p.WEB-GRP.mkv", "progress": 1, "state": "uploading",
                     "tags": "", "tracker": "https://tracker.source.example/a", "save_path": "/data", "category": ""}]

        def files(self, h):
            return {"Show.S01E01.1080p.WEB-GRP.mkv": 1234}

        def add_stopped(self, data, *a, **k):
            if self.refuse:
                raise self.refuse.pop(0)
            self.added.append(data)

        def recheck(self, h):
            pass

    def run_with(self, torrents, qb=None, targets=("one",)):
        from types import SimpleNamespace
        cfg = SimpleNamespace(sources=["source.example"], targets=[(x, "http://idx.example/api") for x in targets],
                              delay=0, mode="inject", tag="twinarr", category="", verify="full", path_map=(),
                              qbit_timeout=1, download_hosts=[], prowlarr_url="", prowlarr_key="",
                              key_for=lambda url: "")
        qb, db = qb or self.QB(), t.open_db(":memory:")
        saved = (t.torznab_search, t.fetch_torrent, t.time.sleep)
        t.torznab_search = lambda *a: [{"title": str(i), "size": 1234, "link": i} for i in range(len(torrents))]
        t.fetch_torrent = lambda i, *a: torrents[i]
        t.time.sleep = lambda s: None
        try:
            with self.assertLogs("twinarr", "INFO"):
                stats = t.run_once(cfg, qb, db)
        finally:
            t.torznab_search, t.fetch_torrent, t.time.sleep = saved
        return stats, qb, [r[0] for r in db.execute("SELECT outcome FROM searches ORDER BY target")]

    def test_different_data_is_no_match_and_the_next_result_is_tried(self):
        from unittest import mock
        with mock.patch.object(t, "inject_twin", side_effect=[False, True]) as inject:   # False = spot check failed
            stats, _, outcome = self.run_with([benc(SINGLE), benc(SINGLE)])
        self.assertEqual((inject.call_count, stats["added"], stats["matches"], outcome), (2, 1, 1, ["match"]))
        with mock.patch.object(t, "inject_twin", side_effect=[False]):
            stats, _, outcome = self.run_with([benc(SINGLE)])
        self.assertEqual((stats["added"], stats["matches"], outcome), (0, 0, ["mismatch"]))

    BROKEN = [{"info": {}},                                            # no name, no files
              {"info": {"name": "x", "files": [{"length": 1}]}},       # file without a path
              {"info": {"name": "x", "files": 5}},
              {"info": {"name": "x", "files": ["x"]}},
              {"info": {"name": "x", "length": "big"}},
              {"info": "text"},
              ["not", "a", "dict"]]

    def test_broken_torrent_is_skipped_and_the_good_one_is_still_used(self):
        for bad in self.BROKEN:
            with self.subTest(bad=bad):
                stats, qb, outcome = self.run_with([benc(bad), benc(SINGLE)])
                self.assertEqual((stats["added"], outcome), (1, ["match"]))
                self.assertEqual(qb.added, [benc(SINGLE)])

    def test_only_a_broken_torrent_is_recorded_and_the_run_goes_on(self):
        stats, qb, outcome = self.run_with([benc({"info": {}})], targets=("one", "two"))
        self.assertEqual((stats["searches"], outcome, qb.added), (2, ["bad-torrent", "bad-torrent"], []))

    def test_deeply_nested_torrent_is_skipped(self):
        stats, _, outcome = self.run_with([b"l" * 100000, benc(SINGLE)])
        self.assertEqual((stats["added"], outcome), (1, ["match"]))

    def test_refused_add_does_not_end_the_run(self):
        qb = self.QB(refuse=[t.AddRefused("no")])
        stats, qb, outcome = self.run_with([benc(SINGLE)], qb, targets=("one", "two"))
        self.assertEqual((stats["added"], outcome), (1, ["add-refused", "match"]))

    def test_after_a_refusal_the_next_result_is_tried(self):
        stats, qb, outcome = self.run_with([benc(SINGLE), benc(SINGLE)], self.QB(refuse=[t.AddRefused("no")]))
        self.assertEqual((stats["added"], stats["matches"], outcome), (1, 1, ["match"]))

    def test_every_add_refused_makes_the_run_fail_visibly(self):
        with self.assertRaisesRegex(RuntimeError, "refused all 3"):
            self.run_with([benc(SINGLE)], self.QB(refuse=[t.AddRefused("no")] * 3), targets=("a", "b", "c"))

    def test_spot_mode_leaves_a_torrent_without_hashes_to_qbittorrent(self):
        from types import SimpleNamespace
        seen = []
        qb = self.QB()
        qb.add_stopped = lambda *a, **k: seen.append(k["skip_checking"])
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "f.mkv"), "wb") as fh:
                fh.write(b"z" * 100)
            data = benc({"info": {"name": "f.mkv", "length": 100, "piece length": 64, "pieces": b""}})
            cfg = SimpleNamespace(verify="spot", path_map=(), category="", tag="x", qbit_timeout=1,
                                  prowlarr_url="", prowlarr_key="")
            saved, t.time.sleep = t.time.sleep, lambda s: None
            try:
                t.inject_twin(cfg, qb, t.open_db(":memory:"), {}, "one", "http://idx.example/api",
                              {"hash": "aa", "name": "f", "save_path": d}, data, "bb", {"f.mkv": 100})
            finally:
                t.time.sleep = saved
        self.assertEqual(seen, [False])

    def test_qbittorrent_being_down_still_ends_the_run(self):
        with self.assertRaises(ConnectionError):
            self.run_with([benc(SINGLE)], self.QB(refuse=[ConnectionError("down")]))

    def test_a_broken_connection_after_the_add_still_finishes_the_twin(self):
        import http.client
        import urllib.error
        for e in (http.client.RemoteDisconnected("gone"), urllib.error.URLError(ConnectionResetError("reset")), TimeoutError()):
            with self.subTest(e=e):
                qb = self.QB(refuse=[e])
                qb.wait_for = lambda h, s: {"hash": h}      # it is in the list after all
                stats, _, outcome = self.run_with([benc(SINGLE)], qb)
                self.assertEqual((stats["added"], outcome), (1, ["match"]))
        qb = t.QBit("http://qb.example", "", "")       # restarting: refuses once, then lists the twin
        answers = [urllib.error.URLError(ConnectionRefusedError()), [{"hash": "bb"}]]
        def answer(h):
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        qb.torrents = answer
        saved, t.time.sleep = t.time.sleep, lambda s: None
        try:
            self.assertEqual(qb.wait_for("bb", 60), {"hash": "bb"})
        finally:
            t.time.sleep = saved
        self.assertFalse(t.answer_lost(urllib.error.URLError(ConnectionRefusedError())))
        self.assertFalse(t.answer_lost(urllib.error.HTTPError("http://qb.example", 500, "x", None, None)))

    def test_which_add_answers_are_a_refusal(self):
        import urllib.error
        qb = t.QBit("http://qb.example", "", "")
        for code, refused in ((415, True), (409, True), (403, False), (500, False)):
            def fail(*a, code=code, **k):
                raise urllib.error.HTTPError("http://qb.example", code, "x", None, None)
            qb._req = fail
            with self.subTest(code=code), self.assertRaises(t.AddRefused if refused else urllib.error.HTTPError):
                qb.add_stopped(b"x", "/data", "", "")
        for body in (b"Fails.", b'{"success_count":0,"failure_count":1,"pending_count":0}'):
            qb._req = lambda *a, body=body, **k: body
            with self.assertRaises(t.AddRefused):
                qb.add_stopped(b"x", "/data", "", "")
        # an answer we don't know may mean it was added: the run must end loudly, not file it as refused
        for body in (b"<html>", b"{}", b'{"success_count":1,"failure_count":1}'):
            qb._req = lambda *a, body=body, **k: body
            with self.subTest(body=body), self.assertRaises(RuntimeError) as got:
                qb.add_stopped(b"x", "/data", "", "")
            self.assertNotIsInstance(got.exception, t.AddRefused)

    def test_spot_check_never_passes_on_bad_piece_data(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "f.mkv"), "wb") as fh:
                fh.write(b"z" * 100)
            good = hashlib.sha1(b"z" * 64).digest() + hashlib.sha1(b"z" * 36).digest()
            for pieces, plen, want in ((good, 64, True), (b"", 64, None), (good[:20], 64, None), (good, 0, None),
                                       (good, -1, None), (7, 64, None), (good[:25], 64, False)):
                meta = t.bdecode(benc({"info": {"name": "f.mkv", "length": 100, "piece length": plen,
                                                "pieces": pieces}}))[0]
                with self.subTest(pieces=pieces, plen=plen):
                    self.assertIs(t.spot_check(meta, d), want)


class SettingsSourceMatch(unittest.TestCase):
    """2026-12-09 Antigravity audit: the settings page pre-ticked any tracker whose name merely CONTAINED a source
    name (notexample.org for example.org), so saving the page made it a source tracker."""

    def test_only_whole_names_are_ticked(self):
        from unittest import mock
        tmp = tempfile.mkdtemp()
        old_db, old_env = t.DB_PATH, dict(os.environ)
        try:
            t.DB_PATH = os.path.join(tmp, "twinarr.db")
            t.db_conn().close()
            os.environ.update({"SOURCE_TRACKERS": "example.org", "TARGETS": "", "QBIT_URL": "http://127.0.0.1:9"})
            os.environ.pop("PROWLARR_URL", None)
            hosts = {"tracker.example.org": 3, "notexample.org": 2, "example.org.attacker.test": 1}
            with mock.patch.object(t, "tracker_hosts", return_value=dict(hosts)):
                page = t.settings_page()
            ticked = lambda h: f"value='{h}'" in page and f"value='{h}' id" in page and \
                page.split(f"value='{h}'", 1)[1].split(">", 1)[0].strip().endswith("checked")
            self.assertTrue(ticked("example.org"))
            self.assertIn("<td>3</td>", page, "the count of its hosts")
            self.assertFalse(ticked("notexample.org"))
            self.assertFalse(ticked("example.org.attacker.test"))
            self.assertNotIn("value='tracker.example.org'", page, "one row for the name as typed, not one per host")
        finally:
            t.DB_PATH = old_db
            os.environ.clear()
            os.environ.update(old_env)

class SettingsSave(unittest.TestCase):
    """0.5.9: saving an unrelated setting changes neither the sites nor the source names."""

    def setUp(self):
        import json
        self.old = (t.DB_PATH, dict(os.environ))
        t.DB_PATH = os.path.join(tempfile.mkdtemp(), "twinarr.db")
        os.environ.update({"PROWLARR_URL": "http://127.0.0.1:9", "PROWLARR_APIKEY": "k", "QBIT_URL": "http://127.0.0.1:9",
                           "SOURCE_TRACKERS": "", "TARGETS": ""})
        self.idx = [{"id": 2, "name": "One"}, {"id": 3, "name": "Two"}]
        c = t.db_conn()
        c.execute("INSERT INTO settings VALUES ('targets', ?)", (json.dumps(self.idx),))
        c.execute("INSERT INTO settings VALUES ('sources', 'example.org,a.example.net')")
        c.commit()
        c.close()

    def tearDown(self):
        t.DB_PATH = self.old[0]
        os.environ.clear()
        os.environ.update(self.old[1])

    def round_trip(self, at_open, at_save, change=lambda f: f):
        """Open the page, send its form back as a browser does, return the saved (targets, sources)."""
        import html
        import json
        import re
        from unittest import mock
        with mock.patch.object(t, "tracker_hosts", return_value={"b.example.org": 4, "a.example.net": 1, "other.test": 2}):
            with mock.patch.object(t, "prowlarr_indexers", **at_open):
                page = t.settings_page()
        form = {"run_at": ["05:00"], "mode": ["report"], "src_extra": [""]}
        for tag in re.findall(r"<input type='(?:checkbox|hidden)'[^>]*>", page):
            if "hidden" in tag or tag.endswith(" checked>"):
                name, value = re.search(r"name='([^']+)' value='([^']*)'", tag).groups()
                form.setdefault(name, []).append(html.unescape(value))
        with mock.patch.object(t, "prowlarr_indexers", **at_save):
            self.assertEqual(t.save_settings(change(form)), "Saved.")
        c = t.db_conn()
        saved = t.load_saved(c)
        c.close()
        return [x["id"] for x in json.loads(saved["targets"])], saved["sources"].split(",")

    def test_prowlarr_down_when_opened_keeps_the_sites(self):
        self.assertEqual(self.round_trip({"side_effect": OSError("down")}, {"return_value": self.idx})[0], [2, 3])

    def test_empty_list_when_opened_keeps_the_sites(self):
        self.assertEqual(self.round_trip({"return_value": []}, {"return_value": self.idx})[0], [2, 3])

    def test_parent_name_stays_as_typed(self):
        ids, sources = self.round_trip({"return_value": self.idx}, {"return_value": self.idx})
        self.assertEqual((ids, sorted(sources)), ([2, 3], ["a.example.net", "example.org"]))

    def test_all_sites_can_still_be_unticked(self):
        self.assertEqual(self.round_trip({"return_value": self.idx}, {"return_value": self.idx},
                                         lambda f: {k: v for k, v in f.items() if k != "tgt"})[0], [])


if __name__ == "__main__":
    unittest.main()
