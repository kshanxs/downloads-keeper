"""Unit tests for the pure parts of keeper.py: python3 -m unittest -v"""

import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="keeper-test-")  # never the real data folder
import keeper  # noqa: E402
import web  # noqa: E402

GB = 1024**3
KEY = "0123456789abcdef0123456789abcdef"
HOURLY = ("Checking app settings", "Writing the report")  # every hourly step, due now


class Clock:
    """The keeper's time.time and time.sleep: sleeping moves this clock, so a test can measure how long a run
    would take without waiting."""

    def __init__(self, test: unittest.TestCase):
        self.now = time.time()
        for name in ("time", "sleep"):
            patch = mock.patch.object(keeper.time, name, getattr(self, name))
            patch.start()
            test.addCleanup(patch.stop)

    def time(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += secs


class FakeArr:
    """Radarr or Sonarr offering `items` for a manual import. Every ManualImport command it was given is at
    `status`; a movie has its file once the import completed. With `moves`, the files it is given leave at once."""

    def __init__(self, items: list[dict], status: str = "started", moves: bool = False):
        self.items, self.status, self.posted, self.moves = items, status, [], moves

    def __call__(self, method, path, body=None, **params):
        if path == "/manualimport":
            return self.items
        if (method, path) == ("POST", "/command"):
            self.posted.append(body)
            for f in body["files"] if self.moves else []:
                os.unlink(f["path"])
            return {"id": len(self.posted)}
        if path.startswith("/command/"):
            return {"status": self.status, "message": "Radarr said no" if self.status == "failed" else ""}
        if path.startswith("/movie/"):
            return {"hasFile": self.status == "completed"}
        if path == "/history":
            return {"records": []}
        return {}


def page_words(state: keeper.State, key: str) -> tuple[str, str, str]:
    """How the page says a Needs a look entry: what the activity list says appeared, why, and where to fix it."""
    look = state.data["needs_look"][key]
    event = next(e for e in state.data["events"]
                 if len(e) > 2 and e[2]["kind"] == "needs_look" and e[2].get("name") == look["name"])
    return (web.sentence(event)[0], *web.look_reason(look["kind"], look))


class TV(unittest.TestCase):
    def test_tv_names(self):
        for n in ["Show.S01E02.1080p.mkv", "Show S02 1080p WEB", "Show.1x05.mkv", "Show Season 3 Complete",
                  "Show.Complete.Series.720p", "Anime Episode 12"]:
            self.assertTrue(keeper.is_tv(n), n)

    def test_movie_names_are_not_tv(self):
        for n in ["The.Hitmans.Wifes.Bodyguard.2021.EXTENDED.1080p.WEBRip.DD5.1.x264-NOGRP",
                  "Spider-Man.Brand.New.Day.2026.MULTi.TRUEFRENCH.2160p.4Klight.HDR.DV.WEB-DL.H265-Slay3R.mkv",
                  "American Pie 1999 REMASTERED UNRATED 1080p BluRay HEVC x265 5.1 BONE.mkv",
                  "Movie 1920x1080 2019.mkv", "Se7en 1995 1080p.mkv"]:
            self.assertFalse(keeper.is_tv(n), n)


class Videos(unittest.TestCase):
    def test_skips_small_samples_and_non_video(self):
        files = [{"name": "M/movie.mkv", "size": 4 * GB}, {"name": "M/sample.mkv", "size": 300 * 1024**2},
                 {"name": "M/Sample/movie-sample.mkv", "size": 250 * 1024**2}, {"name": "M/movie.nfo", "size": 1000},
                 {"name": "M/tiny.mp4", "size": 10 * 1024**2}, {"name": "M/Extras/making of.mkv", "size": GB}]
        self.assertEqual([f["name"] for f in keeper.main_videos(files)], ["M/movie.mkv"])


class Match(unittest.TestCase):
    R = [{"title": "American Wedding", "year": 2003, "tmdbId": 1, "alternateTitles": [{"title": "American Pie: The Wedding"}]},
         {"title": "American Pie", "year": 1999, "tmdbId": 2}]

    def test_alternate_title(self):
        self.assertEqual(keeper.pick_match("American Pie The Wedding", 2003, self.R)["tmdbId"], 1)

    def test_year_must_agree(self):
        self.assertIsNone(keeper.pick_match("American Pie", 2012, self.R))

    def test_punctuation_ignored(self):
        r = [{"title": "Spider-Man: Brand New Day", "year": 2026, "tmdbId": 9}]
        self.assertEqual(keeper.pick_match("Spider Man Brand New Day", 2026, r)["tmdbId"], 9)

    def test_no_year_needs_exact(self):
        r = [{"title": "Heat", "year": 1995, "tmdbId": 3}]
        self.assertIsNotNone(keeper.pick_match("Heat", None, r))
        self.assertIsNone(keeper.pick_match("Heath", None, r))

    def test_unrelated_rejected(self):
        r = [{"title": "Totally Different Film", "year": 2020, "tmdbId": 4}]
        self.assertIsNone(keeper.pick_match("My Holiday Video", 2020, r))


class Classify(unittest.TestCase):
    def fake(self, table):
        return mock.patch.object(keeper, "resolve", side_effect=lambda n: table.get(os.path.basename(n)))

    def test_single_movie(self):
        m = {"tmdbId": 1, "title": "X", "year": 2020, "id": 0}
        with self.fake({"X.2020.1080p.mkv": m}):
            c = keeper.classify("X.2020.1080p", [{"name": "X.2020.1080p.mkv", "size": 5 * GB}])
        self.assertEqual(c["kind"], "movie")

    def test_falls_back_to_torrent_name(self):
        m = {"tmdbId": 1, "title": "X", "year": 2020, "id": 0}
        with self.fake({"X (2020) 1080p": m}):
            c = keeper.classify("X (2020) 1080p", [{"name": "X (2020) 1080p/abc123.mkv", "size": 5 * GB}])
        self.assertEqual(c["kind"], "movie")

    def test_pack_partly_recognised_needs_look(self):
        m = {"tmdbId": 1, "title": "A", "year": 2001, "id": 0}
        vids = [{"name": "P/A 2001.mkv", "size": 5 * GB}, {"name": "P/B 2002.mkv", "size": 5 * GB},
                {"name": "P/C 2003.mkv", "size": 5 * GB}]
        with self.fake({"A 2001.mkv": m}):
            self.assertEqual(keeper.classify("P", vids)["kind"], "look")

    def test_tv_is_other(self):
        with self.fake({}):
            c = keeper.classify("Show.S01.1080p", [{"name": "Show.S01E01.mkv", "size": GB}])
        self.assertEqual((c["kind"], c["why"]), ("other", "looks like TV"))

    def test_recognised_tv_goes_to_sonarr(self):
        show = {"tvdbId": 81189, "title": "Breaking Bad", "year": 2008, "id": 0}
        with self.fake({}), mock.patch.object(keeper, "resolve_series", return_value=show):
            c = keeper.classify("Breaking.Bad.S01.1080p", [{"name": "Breaking.Bad.S01E01.mkv", "size": GB}])
        self.assertEqual((c["kind"], c["series"]["title"]), ("tv", "Breaking Bad"))

    def test_no_video_is_other(self):
        self.assertEqual(keeper.classify("Some.Album.FLAC", [])["kind"], "other")

    def test_unknown_without_year_is_other(self):
        with self.fake({}):
            self.assertEqual(keeper.classify("my clips", [{"name": "my clips/a.mp4", "size": GB}])["kind"], "other")


class TransmissionAdapter(unittest.TestCase):
    RAW = {"torrents": [{"hashString": "ABC", "name": "Movie.2020.1080p", "downloadDir": "/downloads/Torrents/Movies/",
                         "percentDone": 1, "status": 6, "metadataPercentComplete": 1, "doneDate": 100, "addedDate": 50,
                         "uploadRatio": 0.5, "wanted": [1, 1],
                         "files": [{"name": "Movie.2020.1080p/m.mkv", "length": 5 * GB},
                                   {"name": "Movie.2020.1080p/setup.exe", "length": 1000}]},
                        {"hashString": "DEF", "name": "magnet", "downloadDir": "/downloads/Torrents", "percentDone": 0,
                         "status": 4, "metadataPercentComplete": 0, "doneDate": 0, "addedDate": 1, "files": []}]}

    def test_shape(self):
        with mock.patch.object(keeper, "transmission", return_value=self.RAW):
            a, b = keeper.torrents()
        self.assertEqual((a["hash"], a["category"], a["content_path"], a["progress"], a["busy"], a["done_at"]),
                         ("abc", "radarr", "/downloads/Torrents/Movies/Movie.2020.1080p", 1, False, 100))
        self.assertEqual((b["category"], b["files"], b["progress"]), ("", [], 0))

    def test_blocked_files_unticked_but_never_all(self):
        calls = []
        with mock.patch.object(keeper, "transmission", side_effect=lambda *a, **k: calls.append(k) or {}):
            t = {"hash": "abc", "wanted": [1, 1], "files": [{"name": "M/m.mkv"}, {"name": "M/Setup.EXE"}]}
            self.assertEqual(keeper.unwant_blocked(t), ["Setup.EXE"])
            self.assertEqual(calls[-1]["files-unwanted"], [1])
            calls.clear()
            self.assertEqual(keeper.unwant_blocked({"hash": "x", "wanted": [1], "files": [{"name": "game.exe"}]}), [])
            self.assertEqual(calls, [])


class Quiet(unittest.TestCase):
    def test_partial_and_recent_files_are_not_finished(self):
        import tempfile
        import time
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            pkg = Path(d) / "pkg"
            pkg.mkdir()
            f = pkg / "Movie.2020.mkv"
            f.write_text("x")
            old = time.time() - 3600
            os.utime(f, (old, old))
            os.utime(pkg, (old, old))
            self.assertTrue(keeper.quiet(pkg, time.time()))
            part = pkg / "Movie.2020.mkv.chunk0"
            part.write_text("x")
            os.utime(part, (old, old))
            os.utime(pkg, (old, old))
            self.assertFalse(keeper.quiet(pkg, time.time()))
            part.unlink()
            os.utime(f, None)  # touched just now
            os.utime(pkg, (old, old))
            self.assertFalse(keeper.quiet(pkg, time.time()))


class Downloads(unittest.TestCase):
    """A throwaway Downloads folder (with the library inside it) and an empty data folder."""

    def setUp(self):
        shutil.rmtree(web.DATA, ignore_errors=True)
        web.setup()
        self.dl = Path(tempfile.mkdtemp(prefix="keeper-downloads-"))
        self.addCleanup(shutil.rmtree, self.dl, True)
        for name, value in {"DOWNLOADS": self.dl, "REPORT": self.dl / "Keeper report.md",
                            "MOVIE_ROOT": str(self.dl / "Media" / "Movies"),
                            "TV_ROOT": str(self.dl / "Media" / "TV")}.items():
            patch = mock.patch.object(keeper, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(keeper, "check_apps")  # asks the real apps over the network
        patch.start()
        self.addCleanup(patch.stop)
        self.state = keeper.State(web.STATE_FILE)


class Seeding(Downloads):
    """A torrent that finished seeding leaves Transmission; its data goes only if Media has every file."""

    def torrent(self, files: dict[str, int], in_library: set[str]) -> dict:
        folder = self.dl / "Torrents" / "Movies" / "Pack"
        library = self.dl / "Media" / "Movies" / "Pack (2020)"
        folder.mkdir(parents=True)
        library.mkdir(parents=True)
        for name in files:
            (folder / name).write_text(name)
            if name in in_library:
                os.link(folder / name, library / f"renamed {name}")
        self.state.data["torrents"]["abc"] = {"name": "Pack", "status": "done"}
        return {"hash": "abc", "name": "Pack", "save_path": str(folder.parent), "content_path": str(folder),
                "category": "radarr", "progress": 1, "busy": False, "stopped": True, "ratio": 2.5, "done_at": 1,
                "files": [{"name": f"Pack/{name}", "size": size} for name, size in files.items()]}

    def removals(self, t: dict) -> list:
        calls = []
        with mock.patch.object(keeper, "torrents", return_value=[t]), \
                mock.patch.object(keeper, "transmission", side_effect=lambda m, write=False, **a: calls.append((m, a)) or {}):
            keeper.enforce_seed_time(self.state)
        return calls


class SeedingDone(Seeding):
    def test_an_unimported_subtitle_keeps_the_data(self):
        t = self.torrent({"movie.mkv": 5 * GB, "movie.en.srt": 50_000}, in_library={"movie.mkv"})
        self.assertEqual(self.removals(t), [("torrent-remove", {"ids": ["abc"], "delete-local-data": False})])
        keeper.report(self.state)
        report = keeper.REPORT.read_text()
        self.assertIn("Torrents/Movies/Pack", report)
        self.assertIn("movie.en.srt", report)

    def test_a_smaller_episode_without_a_library_copy_keeps_the_data(self):
        t = self.torrent({"Show.S01E01.mkv": 2 * GB, "Show.S01E02.mkv": 150 * 1024**2},
                         in_library={"Show.S01E01.mkv"})
        self.assertEqual(self.removals(t), [("torrent-remove", {"ids": ["abc"], "delete-local-data": False})])

    def test_data_is_deleted_when_media_has_every_file(self):
        t = self.torrent({"movie.mkv": 5 * GB, "movie.en.srt": 50_000}, in_library={"movie.mkv", "movie.en.srt"})
        self.assertEqual(self.removals(t), [("torrent-remove", {"ids": ["abc"], "delete-local-data": True})])
        keeper.report(self.state)
        self.assertNotIn("Torrents/Movies/Pack", keeper.REPORT.read_text())

    def test_a_copy_with_the_same_name_and_bytes_counts(self):
        t = self.torrent({"movie.mkv": 5 * GB, "cover.jpg": 2000}, in_library={"movie.mkv"})
        shutil.copy(Path(t["content_path"]) / "cover.jpg", self.dl / "Media" / "Movies" / "Pack (2020)" / "cover.jpg")
        self.assertEqual(self.removals(t), [("torrent-remove", {"ids": ["abc"], "delete-local-data": True})])

    def test_not_in_the_library_yet_stays_in_transmission(self):
        t = self.torrent({"movie.mkv": 5 * GB}, in_library=set())
        self.assertEqual(self.removals(t), [])


class Loose(Downloads):
    """Loose downloads at the top of Downloads, as pyLoad leaves them."""

    def setUp(self):
        super().setUp()
        for patch in (mock.patch.object(keeper, "MIN_VIDEO", 1), mock.patch.object(keeper, "qbit", return_value=[]),
                      mock.patch.object(keeper, "torrents", return_value=[])):
            patch.start()
            self.addCleanup(patch.stop)

    def download(self, name: str, files: list[str]) -> Path:
        folder = self.dl / name
        for rel in files:
            if rel.endswith("/"):
                (folder / rel).mkdir(parents=True, exist_ok=True)
                continue
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text(f"my own {rel}")
        old = time.time() - 3600
        for p in [folder, *folder.rglob("*")]:
            os.utime(p, (old, old))
        return folder

    def sorted(self, app: str, items: list[dict]) -> None:
        """Two runs while Radarr or Sonarr (`app`) moves what it is given at once: the first asks for the import,
        the second finds it completed."""
        with mock.patch.object(keeper, app, side_effect=FakeArr(items, "completed", moves=True)):
            keeper.tidy(self.state)
            keeper.tidy(self.state)


class LooseLeftovers(Loose):
    """After a pyLoad download is imported, what Radarr or Sonarr left behind moves to Files/, never deleted."""

    def test_a_personal_note_next_to_a_movie_moves_to_files(self):
        folder = self.download("Movie.2020.1080p", ["movie.mkv", "notes.txt", "Subs/"])
        (self.dl / "Files" / "Movie.2020.1080p").mkdir(parents=True)  # an older item with the same name
        movie = {"tmdbId": 1, "title": "Movie", "year": 2020, "id": 7}
        with mock.patch.object(keeper, "classify", return_value={"kind": "movie", "why": "",
                                                                 "files": {"Movie.2020.1080p/movie.mkv": movie}}):
            self.sorted("radarr", [{"path": str(folder / "movie.mkv")}])
        self.assertFalse(folder.exists())
        self.assertEqual((self.dl / "Files" / "Movie.2020.1080p (2)" / "notes.txt").read_text(), "my own notes.txt")
        self.assertFalse((self.dl / "Files" / "Movie.2020.1080p (2)" / "Subs").exists())

    def test_photos_next_to_episodes_move_to_files(self):
        folder = self.download("Show.S01.1080p", ["Show.S01E01.mkv", "Photos/beach.jpg"])
        show = {"tvdbId": 1, "title": "Show", "year": 2020, "id": 3}
        with mock.patch.object(keeper, "classify", return_value={"kind": "tv", "why": "", "files": {}, "series": show}):
            self.sorted("sonarr", [{"path": str(folder / "Show.S01E01.mkv"), "episodes": [{"id": 11}]}])
        self.assertEqual((self.dl / "Files" / "Show.S01.1080p" / "Photos" / "beach.jpg").read_text(),
                         "my own Photos/beach.jpg")

    def test_a_folder_left_empty_is_removed(self):
        folder = self.download("Movie.2021", ["movie.mkv", "Subs/"])
        movie = {"tmdbId": 2, "title": "Movie", "year": 2021, "id": 8}
        with mock.patch.object(keeper, "classify", return_value={"kind": "movie", "why": "",
                                                                 "files": {"Movie.2021/movie.mkv": movie}}):
            self.sorted("radarr", [{"path": str(folder / "movie.mkv")}])
        self.assertFalse(folder.exists())
        self.assertEqual(list((self.dl / "Files").iterdir()), [])


class Stop(Exception):
    """Ends keeper.main()'s loop in a test."""


def found_keys(*apps: str):
    return mock.patch.object(web, "api_keys", return_value={app: (KEY, "found") if app in apps else ("", "")
                                                            for app in web.APPS})


class LibraryRoots(Downloads):
    def test_roots_exist_before_radarr_and_sonarr_are_given_them(self):
        exists_when_added = {}

        def arr(app):
            def call(method, path, body=None, **params):
                if (method, path) == ("POST", "/rootfolder"):
                    exists_when_added[app] = os.path.isdir(body["path"])
                    return {}
                return []
            return call

        with mock.patch.dict(keeper.KEYS, clear=True), found_keys("radarr", "sonarr"), \
                mock.patch.object(keeper, "QBIT", ""), \
                mock.patch.object(keeper, "radarr", side_effect=arr("radarr")), \
                mock.patch.object(keeper, "sonarr", side_effect=arr("sonarr")), \
                mock.patch.object(keeper, "transmission", return_value={}):
            keeper.tick(self.state, hourly=HOURLY)
        self.assertEqual(exists_when_added, {"radarr": True, "sonarr": True})
        for root in (keeper.MOVIE_ROOT, keeper.TV_ROOT):
            self.assertEqual(os.stat(root).st_uid, os.getuid())

    def test_roots_exist_after_the_first_tick_while_the_apps_still_start(self):
        down = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        with mock.patch.dict(keeper.KEYS, clear=True), found_keys("radarr", "sonarr"), \
                mock.patch.object(keeper, "QBIT", ""), mock.patch.object(keeper, "transmission", side_effect=down), \
                mock.patch.object(keeper, "radarr", side_effect=down), mock.patch.object(keeper, "sonarr", side_effect=down):
            keeper.tick(self.state, hourly=HOURLY)
        self.assertTrue(os.path.isdir(keeper.MOVIE_ROOT))
        self.assertTrue(os.path.isdir(keeper.TV_ROOT))

    def test_roots_are_made_without_a_radarr_key(self):
        with mock.patch.dict(keeper.KEYS, clear=True), found_keys():
            keeper.tick(self.state, hourly=HOURLY)
        self.assertTrue(os.path.isdir(keeper.MOVIE_ROOT))
        self.assertTrue(os.path.isdir(keeper.TV_ROOT))
        self.assertIn("Radarr API key", self.state.data["problems"])

    def test_the_settings_check_runs_again_next_tick_until_it_works(self):
        """Transmission does not answer the first tick: Radarr is still checked (and given its root folder),
        and the settings check runs again on the next tick, not an hour later. Once it worked it waits for the
        hour. (This fake Radarr never keeps a root folder, so each check adds it again.)"""
        tick, roots_added = [0], []

        def sleep(_):
            tick[0] += 1
            if tick[0] == 3:
                raise Stop

        def transmission(method, write=False, **arguments):
            if tick[0] == 0:
                raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
            return {}

        def radarr(method, path, body=None, **params):
            if (method, path) == ("POST", "/rootfolder"):
                roots_added.append(tick[0])
            return []

        with mock.patch.dict(keeper.KEYS, clear=True), found_keys("radarr"), mock.patch.object(keeper, "QBIT", ""), \
                mock.patch.object(web, "setup"), mock.patch.object(web, "serve"), \
                mock.patch.object(keeper.sys, "argv", ["keeper.py"]), \
                mock.patch.object(keeper, "wait", side_effect=sleep), \
                mock.patch.object(keeper, "transmission", side_effect=transmission), \
                mock.patch.object(keeper, "radarr", side_effect=radarr):
            with self.assertRaises(Stop):
                keeper.main()
        self.assertEqual(roots_added, [0, 1])


def fake_arr(items: list[dict], handed: list | None = None, status: str = "started"):
    """Radarr or Sonarr offering `items` for a manual import; its ManualImport command stays at `status`."""
    def call(method, path, body=None, **params):
        if path == "/manualimport":
            return items
        if (method, path) == ("POST", "/command"):
            if handed is not None:
                handed.extend(f["path"] for f in body["files"])
            return {"id": 5}
        if path == "/command/5":
            return {"status": status}
        if path == "/history":
            return {"records": []}
        return {}
    return call


class SlowImport(Loose):
    """Radarr or Sonarr took longer than the keeper waits: nothing is moved while the import may still run."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(keeper.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_loose_movie_stays_in_downloads_while_radarr_imports(self):
        folder = self.download("Movie.2020.1080p", ["movie.mkv", "notes.txt"])
        movie = {"tmdbId": 1, "title": "Movie", "year": 2020, "id": 7}
        with mock.patch.object(keeper, "classify", return_value={"kind": "movie", "why": "",
                                                                 "files": {"Movie.2020.1080p/movie.mkv": movie}}), \
                mock.patch.object(keeper, "radarr", side_effect=fake_arr([{"path": str(folder / "movie.mkv")}])):
            keeper.tidy(self.state)
        self.assertTrue((folder / "movie.mkv").exists())
        self.assertEqual(list((self.dl / "Files").iterdir()), [])

    def test_a_loose_show_stays_in_downloads_while_sonarr_imports(self):
        folder = self.download("Show.S01.1080p", ["Show.S01E01.mkv", "notes.txt"])
        show = {"tvdbId": 1, "title": "Show", "year": 2020, "id": 3}
        items = [{"path": str(folder / "Show.S01E01.mkv"), "episodes": [{"id": 11}]}]
        with mock.patch.object(keeper, "classify", return_value={"kind": "tv", "why": "", "files": {}, "series": show}), \
                mock.patch.object(keeper, "sonarr", side_effect=fake_arr(items)):
            keeper.tidy(self.state)
        self.assertTrue((folder / "Show.S01E01.mkv").exists())
        self.assertEqual(list((self.dl / "Files").iterdir()), [])


class ImportInFlight(Loose):
    """A ManualImport is asked for once and followed on later runs, which never wait for it: a slow import must
    not hold up unticking, sorting, seeding limits, settings or the report."""

    def setUp(self):
        super().setUp()
        self.clock = Clock(self)

    def runs(self, step, n: int) -> list[float]:
        """Runs `step` n times a minute apart. Returns how long each run took on the keeper's clock."""
        lengths = []
        for _ in range(n):
            start = self.clock.now
            step(self.state)
            lengths.append(self.clock.now - start)
            self.clock.now += 60
        return lengths

    def loose_movie(self):
        folder = self.download("Movie.2020.1080p", ["movie.mkv", "notes.txt"])
        movie = {"tmdbId": 1, "title": "Movie", "year": 2020, "id": 7}
        classify = mock.patch.object(keeper, "classify", return_value={
            "kind": "movie", "why": "", "files": {"Movie.2020.1080p/movie.mkv": movie}})
        return folder, classify, FakeArr([{"path": str(folder / "movie.mkv")}])

    def torrent(self, kind: str) -> tuple[dict, dict]:
        folder = self.dl / "Torrents" / ("Movies" if kind == "movie" else "TV") / "Release.1080p"
        folder.mkdir(parents=True)
        (folder / "video.mkv").write_text("x")
        rec = {"name": "Release.1080p", "status": kind, "completed": 1}
        if kind == "movie":
            rec["files"] = {"Release.1080p/video.mkv": {"movieId": 7, "tmdbId": 1, "title": "Movie", "year": 2020}}
        else:
            rec["seriesId"] = 3
        self.state.data["torrents"]["abc"] = rec
        t = {"hash": "abc", "name": "Release.1080p", "save_path": str(folder.parent), "content_path": str(folder),
             "category": "radarr" if kind == "movie" else "tv-sonarr", "progress": 1, "busy": False,
             "files": [{"name": "Release.1080p/video.mkv", "size": 5 * GB}]}
        return t, rec

    def test_a_slow_loose_import_is_asked_for_once_and_never_waited_for(self):
        folder, classify, radarr = self.loose_movie()
        with classify, mock.patch.object(keeper, "radarr", side_effect=radarr):
            lengths = self.runs(keeper.tidy, 15)
            self.assertLessEqual(max(lengths), 5)
            self.assertEqual(len(radarr.posted), 1)
            self.assertTrue((folder / "movie.mkv").exists())
            self.assertEqual(list((self.dl / "Files").iterdir()), [])
            self.assertIn("still importing", self.state.data["needs_look"]["Movie.2020.1080p"]["text"])
            (folder / "movie.mkv").unlink()  # Radarr moved it into Media
            radarr.status = "completed"
            self.runs(keeper.tidy, 1)
        self.assertEqual(len(radarr.posted), 1)
        self.assertFalse(folder.exists())
        self.assertEqual((self.dl / "Files" / "Movie.2020.1080p" / "notes.txt").read_text(), "my own notes.txt")
        self.assertNotIn("Movie.2020.1080p", self.state.data["needs_look"])

    def test_a_failed_loose_import_leaves_the_folder_and_says_so(self):
        folder, classify, radarr = self.loose_movie()
        radarr.status = "failed"
        with classify, mock.patch.object(keeper, "radarr", side_effect=radarr):
            self.runs(keeper.tidy, 3)
        self.assertEqual(len(radarr.posted), 1)
        self.assertTrue((folder / "movie.mkv").exists())
        self.assertEqual(list((self.dl / "Files").iterdir()), [])
        self.assertIn("Radarr said no", self.state.data["needs_look"]["Movie.2020.1080p"]["text"])

    def test_a_slow_movie_torrent_import_is_asked_for_once_and_never_waited_for(self):
        t, rec = self.torrent("movie")
        radarr = FakeArr([{"path": os.path.join(t["content_path"], "video.mkv")}])
        with mock.patch.object(keeper, "torrents", return_value=[t]), \
                mock.patch.object(keeper, "radarr", side_effect=radarr):
            lengths = self.runs(keeper.handle_torrents, 5)
            self.assertLessEqual(max(lengths), 5)
            self.assertEqual((len(radarr.posted), rec["status"]), (1, "movie"))
            radarr.status = "completed"
            self.runs(keeper.handle_torrents, 1)
        self.assertEqual((len(radarr.posted), rec["status"]), (1, "done"))

    def test_an_import_whose_result_could_not_be_read_is_asked_about_again_not_posted_again(self):
        t, rec = self.torrent("movie")
        radarr, failed = FakeArr([{"path": os.path.join(t["content_path"], "video.mkv")}]), []

        def once_down(method, path, body=None, **params):
            if path.startswith("/movie/") and not failed:
                failed.append(path)
                raise urllib.error.URLError("Radarr restarting")
            return radarr(method, path, body, **params)

        with mock.patch.object(keeper, "torrents", return_value=[t]), \
                mock.patch.object(keeper, "radarr", side_effect=once_down):
            self.runs(keeper.handle_torrents, 1)
            radarr.status = "completed"
            self.runs(keeper.handle_torrents, 2)
        self.assertEqual((len(failed), len(radarr.posted), rec["status"]), (1, 1, "done"))
        self.assertEqual(self.state.data["needs_look"], {})

    def test_a_torrent_still_importing_is_not_done_and_its_note_clears_when_it_is(self):
        t, rec = self.torrent("tv")
        sonarr = FakeArr([{"path": os.path.join(t["content_path"], "video.mkv"), "episodes": [{"id": 11}]}])
        with mock.patch.dict(keeper.KEYS, {"sonarr": KEY}), mock.patch.object(keeper, "torrents", return_value=[t]), \
                mock.patch.object(keeper, "sonarr", side_effect=sonarr):
            lengths = self.runs(keeper.handle_torrents, 15)
            self.assertLessEqual(max(lengths), 5)
            self.assertEqual(len(sonarr.posted), 1)
            self.assertNotEqual(rec["status"], "done")
            self.assertNotIn("tries", rec)
            self.assertIn("still importing", self.state.data["needs_look"]["abc"]["text"])
            sonarr.status = "completed"
            self.runs(keeper.handle_torrents, 1)
        self.assertEqual(rec["status"], "done")
        self.assertNotIn("abc", self.state.data["needs_look"])


    def test_the_page_says_a_loose_import_is_still_running_and_where_to_look(self):
        folder, classify, radarr = self.loose_movie()
        with classify, mock.patch.object(keeper, "radarr", side_effect=radarr):
            self.runs(keeper.tidy, 15)
        what, why, fix = page_words(self.state, "Movie.2020.1080p")
        self.assertEqual(what, "Waiting for Radarr to finish importing Movie.2020.1080p")
        self.assertIn("began importing it over 10 minutes ago", why)
        self.assertIn("It stays in Downloads until it does", why)
        self.assertIn("Radarr > System > Tasks", fix)

    def test_the_page_says_a_failed_loose_import_is_still_in_downloads(self):
        folder, classify, radarr = self.loose_movie()
        radarr.status = "failed"
        with classify, mock.patch.object(keeper, "radarr", side_effect=radarr):
            self.runs(keeper.tidy, 3)
        what, why, fix = page_words(self.state, "Movie.2020.1080p")
        self.assertEqual(what, "Could not sort Movie.2020.1080p")
        self.assertEqual(why, "Radarr could not import it: Radarr import failed: Radarr said no.")
        self.assertTrue(fix.startswith("It is still in Downloads, since Radarr may have moved part of it already."))
        self.assertIn("Check what reached Media/Movies, then import the rest in Radarr > Wanted > Manual Import.", fix)

    def test_the_page_says_a_torrent_still_importing_is_not_sorted_yet(self):
        t, rec = self.torrent("tv")
        sonarr = FakeArr([{"path": os.path.join(t["content_path"], "video.mkv"), "episodes": [{"id": 11}]}])
        with mock.patch.dict(keeper.KEYS, {"sonarr": KEY}), mock.patch.object(keeper, "torrents", return_value=[t]), \
                mock.patch.object(keeper, "sonarr", side_effect=sonarr):
            self.runs(keeper.handle_torrents, 15)
        what, why, fix = page_words(self.state, "abc")
        self.assertEqual(what, "Waiting for Sonarr to finish importing Release.1080p")
        self.assertIn("The torrent is not called sorted until it does", why)
        self.assertIn("Sonarr > System > Tasks", fix)


class BusyTorrents(Loose):
    """A loose item holding a torrent's data, or the folder a torrent saves into, is never touched."""

    def test_a_torrent_saving_deeper_keeps_its_top_folder(self):
        games = self.download("Games", ["Sub/Game.Name/game.bin", "Sub/Game.Name/intro.mkv"])
        music = self.download("Music", ["Album/track.flac"])
        transmission = {"hash": "abc", "name": "Game.Name", "save_path": str(games / "Sub"),
                        "content_path": str(games / "Sub" / "Game.Name")}
        qbittorrent = {"save_path": str(music), "content_path": str(music / "Album")}
        with mock.patch.object(keeper, "torrents", return_value=[transmission]), \
                mock.patch.object(keeper, "qbit", return_value=[qbittorrent]), \
                mock.patch.object(keeper, "classify", return_value={"kind": "other", "files": {}, "why": ""}):
            keeper.tidy(self.state)
        self.assertTrue((games / "Sub" / "Game.Name" / "intro.mkv").exists())
        self.assertTrue((music / "Album" / "track.flac").exists())
        self.assertEqual(list((self.dl / "Files").iterdir()), [])

    def test_a_torrent_saving_at_the_top_of_downloads_holds_only_its_own_data(self):
        self.download("Seeding.Album", ["track.flac"])
        (self.dl / "notes.txt").write_text("mine")
        os.utime(self.dl / "notes.txt", (time.time() - 3600,) * 2)
        qbittorrent = {"save_path": str(self.dl), "content_path": str(self.dl / "Seeding.Album")}
        with mock.patch.object(keeper, "qbit", return_value=[qbittorrent]):
            keeper.tidy(self.state)
        self.assertTrue((self.dl / "Seeding.Album" / "track.flac").exists())
        self.assertEqual((self.dl / "Files" / "notes.txt").read_text(), "mine")


class QbitUnsorted(Loose):
    """A finished qBittorrent movie or show with no category, loose in Torrents/, is listed under Needs you until
    the library has it; the keeper never moves it."""

    def setUp(self):
        super().setUp()
        tor = self.dl / "Torrents"
        for name, value in (("QBIT", "http://qbit"), ("TORRENTS_DIR", str(tor)), ("MOVIES_DL_DIR", str(tor / "Movies")),
                            ("TV_DL_DIR", str(tor / "TV")), ("INCOMPLETE_DIR", str(tor / "_incomplete"))):
            patch = mock.patch.object(keeper, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        tor.mkdir(exist_ok=True)
        self.video = tor / "Some.Movie.2026.1080p.mp4"
        self.video.write_text("video")
        self.t = {"hash": "ABC1", "name": self.video.name, "category": "", "progress": 1,
                  "save_path": str(tor), "content_path": str(self.video)}

    def watch(self, torrents=None, files=None):
        files = [{"name": self.video.name, "size": 5 * GB}] if files is None else files
        answers = lambda path, form=None: files if path.startswith("/torrents/files") else \
            ([self.t] if torrents is None else torrents)
        with mock.patch.object(keeper, "qbit", side_effect=answers):
            keeper.watch_qbittorrent(self.state)

    def test_a_loose_movie_is_listed_with_where_to_import_it(self):
        self.watch()
        what, why, fix = page_words(self.state, "qbit abc1")
        self.assertEqual(what, f"Found {self.video.name} in qBittorrent, not sorted into the library")
        self.assertIn("without the Radarr category", why)
        self.assertNotIn("never moves qBittorrent", why)
        self.assertIn("set its category in qBittorrent to radarr (movies) or tv-sonarr (shows) and the keeper imports it", fix)
        self.assertIn("Radarr > Wanted > Manual Import", fix)
        self.assertTrue(self.video.exists())  # never moved

    def test_categorised_unfinished_sorted_or_non_video_torrents_are_not_listed(self):
        for change in ({"category": "radarr"}, {"progress": 0.5},
                       {"content_path": str(self.dl / "Torrents" / "Movies" / self.video.name)}):
            self.watch([{**self.t, **change}])
            self.assertEqual(self.state.data["needs_look"], {}, change)
        self.watch(files=[{"name": "setup.exe", "size": 5 * GB}])
        self.assertEqual(self.state.data["needs_look"], {})
        os.link(self.video, self.dl / "library-copy.mp4")  # imported as a hardlink
        self.watch()
        self.assertEqual(self.state.data["needs_look"], {})

    def test_the_entry_clears_once_it_is_imported_or_gone(self):
        self.watch()
        self.assertIn("qbit abc1", self.state.data["needs_look"])
        self.watch(torrents=[])
        self.assertEqual(self.state.data["needs_look"], {})
        self.assertEqual(web.sentence(self.state.data["events"][0])[0], f"Took {self.video.name} off Needs you")

    def test_a_dismissed_entry_stays_off_while_it_is_in_qbittorrent(self):
        self.watch()
        ok, message = keeper.do_request(self.state, "dismiss", "look:qbit abc1")
        self.assertTrue(ok, message)
        self.watch()
        self.assertEqual(self.state.data["needs_look"], {})
        self.assertFalse(keeper.do_request(self.state, "retry", "look:qbit abc1")[0])
        self.watch(torrents=[])
        self.assertEqual(self.state.data["qbit_dismissed"], {})

    def test_without_qbittorrent_nothing_is_asked(self):
        with mock.patch.object(keeper, "QBIT", ""), mock.patch.object(keeper, "qbit") as q:
            keeper.watch_qbittorrent(self.state)
        q.assert_not_called()


class OneBadItem(Loose):
    """One torrent or loose item that fails is listed under Needs a look, and the others are still handled."""

    def test_a_failing_torrent_does_not_stop_the_next(self):
        bad = {"hash": "bad", "name": "Bad.Release", "category": "", "wanted": [1],
               "files": [{"name": "Bad.Release/video.mkv", "size": 5 * GB}]}
        good = {"hash": "good", "name": "Good.Release", "category": "", "wanted": [1, 1],
                "files": [{"name": "Good.Release/setup.exe", "size": 10}, {"name": "Good.Release/readme.txt", "size": 10}]}
        other = {"kind": "other", "files": {}, "why": "not a movie"}

        def classify(name, videos):
            if name == "Bad.Release":
                raise IndexError("list index out of range")
            return other

        unticked = []
        with mock.patch.object(keeper, "torrents", return_value=[bad, good]), \
                mock.patch.object(keeper, "classify", side_effect=classify), \
                mock.patch.object(keeper, "transmission",
                                  side_effect=lambda m, write=False, **a: unticked.append(a.get("ids")) or {}):
            keeper.handle_torrents(self.state)
            self.assertEqual(unticked, [["good"]])
            self.assertEqual(self.state.data["torrents"]["good"]["status"], "other")
            self.assertTrue(any("Bad.Release" in v["text"] and "IndexError" in v["text"] for v in self.state.data["needs_look"].values()))
            with mock.patch.object(keeper, "classify", return_value=other):
                keeper.handle_torrents(self.state)
        self.assertEqual(self.state.data["torrents"]["bad"]["status"], "other")
        self.assertEqual(self.state.data["needs_look"], {})

    def test_a_failing_loose_item_does_not_stop_the_next(self):
        self.download("Bad.Movie.2020", ["movie.mkv"])
        (self.dl / "notes.txt").write_text("mine")
        os.utime(self.dl / "notes.txt", (time.time() - 3600,) * 2)
        with mock.patch.object(keeper, "classify", side_effect=IndexError("list index out of range")):
            keeper.tidy(self.state)
        self.assertEqual((self.dl / "Files" / "notes.txt").read_text(), "mine")
        self.assertTrue((self.dl / "Bad.Movie.2020" / "movie.mkv").exists())
        self.assertTrue(any("Bad.Movie.2020" in v["text"] and "IndexError" in v["text"] for v in self.state.data["needs_look"].values()))


    def test_the_page_says_a_failing_item_is_tried_again(self):
        bad = {"hash": "bad", "name": "Bad.Release", "category": "", "wanted": [1],
               "files": [{"name": "Bad.Release/video.mkv", "size": 5 * GB}]}
        self.download("Bad.Movie.2020", ["movie.mkv"])
        with mock.patch.object(keeper, "torrents", return_value=[bad]), mock.patch.object(keeper, "transmission"), \
                mock.patch.object(keeper, "classify", side_effect=IndexError("list index out of range")):
            keeper.handle_torrents(self.state)
            keeper.tidy(self.state)
        for key, name in (("torrent error bad", "Bad.Release"), ("loose error Bad.Movie.2020", "Bad.Movie.2020")):
            with self.subTest(name=name):
                what, why, fix = page_words(self.state, key)
                self.assertEqual(what, f"Could not handle {name} this run")
                self.assertIn("(IndexError: list index out of range)", why)
                self.assertIn("tried again every minute", fix)


class StaleNeeds(Loose):
    """Needs you drops what is gone (a torrent no longer in Transmission, a download no longer where it was left)
    and keeps everything else."""

    def prune(self, hashes=(), down=False):
        reply = {"torrents": [{"hashString": h} for h in hashes]}
        refused = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        with mock.patch.object(keeper, "transmission", side_effect=refused if down else lambda *a, **k: reply):
            keeper.prune_needs(self.state)
        return set(self.state.data["needs_look"])

    def cleared(self) -> list[tuple[str, str]]:
        return [web.sentence(e) for e in self.state.data["events"] if len(e) > 2 and e[2]["kind"] == "need_cleared"]

    def test_a_torrent_need_clears_once_the_torrent_leaves_transmission(self):
        self.state.flag("abc", 'torrent "Kept": has a year but no movie matched', "unmatched", name="Kept",
                        source="torrent", app="Radarr", detail="has a year but no movie matched")
        self.state.flag("torrent error def", 'torrent "Gone": OSError: x (tried again every run)', "error",
                        name="Gone", source="torrent", detail="OSError: x")
        self.state.data["needs_look"]["0ld"] = 'torrent "Older": import failed: Radarr found nothing'  # 1.0.3
        self.assertEqual(self.prune(hashes=["ABC"]), {"abc"})
        self.assertEqual(self.cleared(), [("Took Older off Needs you", "It is no longer in Transmission."),
                                          ("Took Gone off Needs you", "It is no longer in Transmission.")])

    def test_torrent_needs_stay_while_transmission_does_not_answer(self):
        self.state.flag("abc", 'torrent "X": import failed', "import_failed", name="X", source="torrent")
        self.assertEqual(self.prune(down=True), {"abc"})
        self.assertEqual(self.cleared(), [])

    def test_a_loose_need_follows_its_download_into_files_and_clears_once_it_is_gone(self):
        self.download("Holiday.2019", ["movie.mkv"])
        (self.dl / "Files" / "Holiday.2019").mkdir(parents=True)  # an older item with the same name
        with mock.patch.object(keeper, "classify", return_value={"kind": "look", "files": {},
                                                                 "why": "has a year but no movie matched"}):
            keeper.tidy(self.state)
        look = self.state.data["needs_look"]["Holiday.2019"]
        self.assertEqual(look["path"], "Files/Holiday.2019 (2)")
        self.assertIn("It is in Files/Holiday.2019 (2) now.", web.look_reason(look["kind"], look)[1])
        shutil.rmtree(self.dl / "Files" / "Holiday.2019")  # the older item, not this one
        self.assertEqual(self.prune(), {"Holiday.2019"})
        shutil.rmtree(self.dl / "Files" / "Holiday.2019 (2)")  # the owner sorted it
        self.assertEqual(self.prune(), set())
        self.assertEqual(self.cleared(), [("Took Holiday.2019 off Needs you", "It is no longer in Files/.")])

    def test_a_loose_need_stays_while_its_import_runs_or_its_download_is_there(self):
        self.state.data["pyload"]["Moving.2020"] = {"app": "Radarr", "command": 1, "posted": 0, "files": 1,
                                                    "problems": [], "titles": ["Moving (2020)"], "look": ""}
        self.state.flag("Moving.2020", 'loose download "Moving.2020": Radarr is still importing it', "still_importing",
                        name="Moving.2020", source="loose", app="Radarr")  # Radarr already moved the file out
        self.download("Stuck.2021", ["movie.mkv"])
        self.state.flag("loose error Stuck.2021", 'loose download "Stuck.2021": OSError: x', "error", name="Stuck.2021",
                        source="loose", detail="OSError: x")
        self.assertEqual(self.prune(), {"Moving.2020", "loose error Stuck.2021"})

    def test_an_older_loose_need_is_looked_for_in_downloads_and_files(self):
        for name in ("A.2020 (3)", "B (2).mkv"):
            (self.dl / "Files").mkdir(exist_ok=True)
            (self.dl / "Files" / name).write_text("x")
        looks = self.state.data["needs_look"]
        looks["A.2020"] = 'loose download "A.2020": has a year but no movie matched (moved to Files/)'
        looks["B.mkv"] = 'loose download "B.mkv": import failed: Radarr found nothing (moved to Files/)'
        looks["C.2022"] = 'loose download "C.2022": holds symlinks, so it was not imported (moved to Files/)'
        looks["note"] = "something another version wrote"
        self.assertEqual(self.prune(), {"A.2020", "B.mkv", "note"})
        self.assertEqual(self.cleared(), [("Took C.2022 off Needs you", "It is no longer in Downloads.")])

    def test_loose_needs_stay_while_downloads_cannot_be_read(self):
        self.state.flag("Gone.2020", 'loose download "Gone.2020": import failed', "import_failed", name="Gone.2020",
                        source="loose")
        with mock.patch.object(keeper.os, "listdir", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self.prune(), {"Gone.2020"})

    def test_the_header_stops_counting_what_is_gone(self):
        self.state.flag("abc", 'torrent "X": import failed', "import_failed", name="X", source="torrent")
        self.state.data["problems"]["Sorting Transmission torrents"] = "URLError: down"
        now = time.time()
        self.state.data["last_run"] = now
        self.assertEqual(web.overall(self.state.data, web.needs_you(self.state.data, now), now).label,
                         "2 things need you")
        with mock.patch.dict(keeper.KEYS, clear=True), found_keys("radarr"), \
                mock.patch.object(keeper, "check_apps"), mock.patch.object(keeper, "handle_torrents"), \
                mock.patch.object(keeper, "enforce_seed_time"), mock.patch.object(keeper, "tidy"), \
                mock.patch.object(keeper, "transmission", return_value={"torrents": []}):
            keeper.tick(self.state, hourly=())
        now = self.state.data["last_run"]
        self.assertEqual(web.overall(self.state.data, web.needs_you(self.state.data, now), now).label, "All good")

    def test_without_a_radarr_key_only_the_missing_key_needs_you(self):
        self.state.data["problems"] = {"Sorting Transmission torrents": "URLError: down",
                                       "Writing the report": "OSError: disk full"}
        self.state.flag("abc", 'torrent "X": import failed', "import_failed", name="X", source="torrent")
        with mock.patch.dict(keeper.KEYS, clear=True), found_keys(), mock.patch.object(keeper, "check_apps"), \
                mock.patch.object(keeper, "transmission", return_value={"torrents": []}):
            keeper.tick(self.state, hourly=HOURLY)
        now = self.state.data["last_run"]
        self.assertEqual([n.title for n in web.needs_you(self.state.data, now)], ["Radarr has no API key"])


class Settings(Downloads):
    def test_one_unreachable_app_does_not_skip_the_others(self):
        down = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
        roots = []

        def radarr(method, path, body=None, **params):
            if (method, path) == ("POST", "/rootfolder"):
                roots.append(body["path"])
            return {} if method == "POST" else []

        with mock.patch.dict(keeper.KEYS, {"radarr": KEY, "sonarr": KEY}, clear=True), mock.patch.object(keeper, "QBIT", ""), \
                mock.patch.object(keeper, "transmission", side_effect=down), \
                mock.patch.object(keeper, "sonarr", side_effect=down), \
                mock.patch.object(keeper, "radarr", side_effect=radarr):
            with self.assertRaises(Exception) as failed:
                keeper.fix_settings(self.state)
        self.assertEqual(roots, [keeper.MOVIE_ROOT])
        self.assertIn("Transmission", str(failed.exception))
        self.assertIn("Sonarr", str(failed.exception))

    def test_the_report_waits_its_hour_while_the_settings_check_fails(self):
        clock, runs = Clock(self), [0]

        def sleep(secs):
            runs[0] += 1
            clock.now += secs
            if runs[0] == 62:  # 61 minutes
                raise Stop

        with mock.patch.dict(keeper.KEYS, clear=True), found_keys("radarr"), \
                mock.patch.object(web, "setup"), mock.patch.object(web, "serve"), \
                mock.patch.object(keeper.sys, "argv", ["keeper.py"]), \
                mock.patch.object(keeper, "wait", side_effect=sleep), \
                mock.patch.object(keeper, "handle_torrents"), mock.patch.object(keeper, "enforce_seed_time"), \
                mock.patch.object(keeper, "tidy"), mock.patch.object(keeper, "report") as report, \
                mock.patch.object(keeper, "fix_settings", side_effect=OSError("Transmission down")) as fix:
            with self.assertRaises(Stop):
                keeper.main()
        self.assertEqual(fix.call_count, 62)
        self.assertEqual(report.call_count, 2)


class Symlinks(Loose):
    """A symlink in Downloads is never followed: Radarr and Sonarr would move or read what it points at."""

    def old(self, *paths: Path):
        t = time.time() - 3600
        for p in paths:
            os.utime(p, (t, t), follow_symlinks=False)

    def outside(self) -> Path:
        d = Path(tempfile.mkdtemp(prefix="keeper-outside-"))
        self.addCleanup(shutil.rmtree, d, True)
        (d / "secret.mkv").write_text("not yours")
        return d / "secret.mkv"

    def test_a_symlink_inside_a_loose_show_is_never_handed_to_sonarr(self):
        secret = self.outside()
        folder = self.download("Show.S01.1080p", ["Show.S01E01.mkv"])
        os.symlink(secret, folder / "Show.S01E02.mkv")
        self.old(folder / "Show.S01E02.mkv", folder)
        items = [{"path": str(f), "episodes": [{"id": i}]} for i, f in enumerate(sorted(folder.iterdir()), 1)]
        handed = []
        show = {"tvdbId": 1, "title": "Show", "year": 2020, "id": 3}
        with mock.patch.object(keeper, "classify", return_value={"kind": "tv", "why": "", "files": {}, "series": show}), \
                mock.patch.object(keeper, "sonarr", side_effect=fake_arr(items, handed, "completed")), \
                mock.patch.object(keeper.time, "sleep"):
            keeper.tidy(self.state)
        self.assertNotIn(str(folder / "Show.S01E02.mkv"), handed)
        self.assertEqual(secret.read_text(), "not yours")
        self.assertTrue((self.dl / "Files" / "Show.S01.1080p" / "Show.S01E02.mkv").is_symlink())

    def test_a_loose_symlink_is_never_handed_to_radarr(self):
        secret = self.outside()
        link = self.dl / "Movie.2020.1080p.mkv"
        os.symlink(secret, link)
        self.old(link)
        handed = []
        movie = {"tmdbId": 1, "title": "Movie", "year": 2020, "id": 7}
        with mock.patch.object(keeper, "classify", return_value={"kind": "movie", "why": "",
                                                                 "files": {"Movie.2020.1080p.mkv": movie}}), \
                mock.patch.object(keeper, "radarr", side_effect=fake_arr([{"path": str(link)}], handed, "completed")), \
                mock.patch.object(keeper.time, "sleep"):
            keeper.tidy(self.state)
        self.assertEqual(handed, [])
        self.assertEqual(secret.read_text(), "not yours")
        self.assertTrue((self.dl / "Files" / "Movie.2020.1080p.mkv").is_symlink())

    def test_a_broken_symlink_in_files_is_not_replaced(self):
        (self.dl / "Files").mkdir()
        os.symlink(self.dl / "gone", self.dl / "Files" / "notes.txt")
        (self.dl / "notes.txt").write_text("mine")
        self.old(self.dl / "notes.txt")
        keeper.tidy(self.state)
        self.assertTrue((self.dl / "Files" / "notes.txt").is_symlink())
        self.assertEqual((self.dl / "Files" / "notes (2).txt").read_text(), "mine")

    def test_a_broken_symlink_at_the_top_moves_to_files(self):
        link = self.dl / "old link"
        os.symlink(self.dl / "gone", link)
        self.old(link)
        keeper.tidy(self.state)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((self.dl / "Files" / "old link").is_symlink())

    def test_a_folder_whose_only_videos_are_symlinks_gets_a_note(self):
        secret = self.outside()
        folder = self.download("Movie.2020.1080p", ["notes.txt"])
        os.symlink(secret, folder / "movie.mkv")
        self.old(folder / "movie.mkv", folder)
        keeper.tidy(self.state)
        self.assertIn("symlink", self.state.data["needs_look"]["Movie.2020.1080p"]["text"])
        self.assertTrue((self.dl / "Files" / "Movie.2020.1080p" / "movie.mkv").is_symlink())
        self.assertEqual(secret.read_text(), "not yours")

    def test_an_app_folder_holding_only_a_symlink_is_not_empty(self):
        empty_elsewhere = Path(tempfile.mkdtemp(prefix="keeper-outside-"))
        self.addCleanup(shutil.rmtree, empty_elsewhere, True)
        litter = self.dl / "movies"
        litter.mkdir()
        os.symlink(empty_elsewhere, litter / "link")
        self.old(litter / "link", litter)
        keeper.tidy(self.state)
        self.assertFalse(litter.exists())
        self.assertTrue((self.dl / "Files" / "movies" / "link").is_symlink())
        self.assertTrue(empty_elsewhere.is_dir())


class LibrarySymlinks(Seeding):
    """A symlink in Media is not a copy of anything: the torrent's file it stands in for stays."""

    def removals_with_link_in_media(self, target_of) -> list:
        t = self.torrent({"movie.mkv": 5 * GB, "notes.txt": 0}, in_library={"movie.mkv"})
        notes = Path(t["content_path"]) / "notes.txt"
        link = self.dl / "Media" / "Movies" / "Pack (2020)" / "notes.txt"
        target = target_of(notes)
        notes.write_text("x" * len(target))  # the link's own size: a symlink is recorded by lstat
        os.symlink(target, link)
        return self.removals(t)

    def test_a_symlink_to_the_torrents_own_file(self):
        self.assertEqual(self.removals_with_link_in_media(str),
                         [("torrent-remove", {"ids": ["abc"], "delete-local-data": False})])

    def test_a_broken_symlink(self):
        self.assertEqual(self.removals_with_link_in_media(lambda notes: str(self.dl / "gone" / "notes.txt")),
                         [("torrent-remove", {"ids": ["abc"], "delete-local-data": False})])

    def test_a_symlink_to_itself(self):
        self.assertEqual(self.removals_with_link_in_media(lambda notes: "notes.txt"),
                         [("torrent-remove", {"ids": ["abc"], "delete-local-data": False})])

    def test_a_large_copy_that_is_not_a_hardlink_is_kept_without_reading_it(self):
        t = self.torrent({"movie.mkv": 5 * GB, "movie.en.srt": 50_000}, in_library={"movie.mkv"})
        shutil.copy(Path(t["content_path"]) / "movie.en.srt", self.dl / "Media" / "Movies" / "Pack (2020)")
        with mock.patch.object(keeper, "COMPARE_MAX", 4, create=True):  # the subtitle is 12 bytes
            self.assertEqual(self.removals(t), [("torrent-remove", {"ids": ["abc"], "delete-local-data": False})])


class DryRun(Seeding):
    def test_a_dry_run_keeps_no_state(self):
        t = self.torrent({"movie.mkv": 5 * GB, "movie.en.srt": 50_000}, in_library={"movie.mkv"})
        with mock.patch.object(keeper, "DRY_RUN", True), mock.patch.dict(keeper.KEYS, clear=True), \
                found_keys("radarr"), mock.patch.object(keeper, "QBIT", ""), \
                mock.patch.object(keeper, "torrents", return_value=[t]), \
                mock.patch.object(keeper, "transmission", return_value={}):
            keeper.tick(self.state, hourly=())
        self.assertEqual(self.state.data["kept"], {})
        self.assertFalse(web.STATE_FILE.exists())


class Records(Downloads):
    """What the keeper keeps for the page: each event with its facts, and what the owner has to sort by hand."""

    def test_an_event_keeps_its_facts_and_one_from_before_still_reports(self):
        self.state.data["events"] = [[1, "sorted: Old.Movie - imported by Radarr"]]  # 1.0.x
        self.state.event("seeding time reached, stopped: X", "seed_stopped", name="X", days=7)
        self.assertEqual(self.state.data["events"][0][1:],
                         ["seeding time reached, stopped: X", {"kind": "seed_stopped", "name": "X", "days": 7}])
        keeper.report(self.state)
        text = keeper.REPORT.read_text()
        self.assertIn(" Stopped seeding X\n", text)
        self.assertIn(" Sorted: Old.Movie - imported by Radarr\n", text)

    def test_a_flag_keeps_its_facts_and_when_it_was_first_raised(self):
        self.state.data["needs_look"]["old"] = 'torrent "Old": has a year but no movie matched'  # 1.0.x
        self.state.flag("old", 'torrent "Old": has a year but no movie matched', "unmatched", name="Old")
        self.assertEqual(self.state.data["events"], [])  # the same text again is not news
        self.state.flag("h", "loose download: symlinks", "symlinks", name="N", source="loose")
        first = self.state.data["needs_look"]["h"]["ts"]
        with mock.patch.object(keeper.time, "time", return_value=first + 600):
            self.state.flag("h", "loose download: symlinks", "symlinks", name="N", source="loose")
        self.assertEqual(self.state.data["needs_look"]["h"], {"text": "loose download: symlinks", "kind": "symlinks",
                                                             "ts": first, "name": "N", "source": "loose"})
        self.assertEqual([e[2] for e in self.state.data["events"]],
                         [{"kind": "needs_look", "need": "symlinks", "name": "N", "source": "loose"}])
        self.state.data["needs_look"]["older"] = "torrent \"Older\": import failed"
        keeper.report(self.state)
        text = keeper.REPORT.read_text()
        self.assertIn("- loose download: symlinks\n", text)
        self.assertIn('- torrent "Older": import failed\n', text)

    def test_the_report_keeps_folder_sizes_and_old_files_for_the_page(self):
        (self.dl / "Files").mkdir()
        (self.dl / "Files" / "old.iso").write_text("x" * 10)
        os.utime(self.dl / "Files" / "old.iso", (1, 1))
        keeper.report(self.state)
        self.assertEqual((self.state.data["space"], self.state.data["old_files"]), ({"Files": 10}, 1))

    def test_a_finished_import_names_its_titles(self):
        rec = {"name": "Pack.2020", "files": {"a.mkv": {"title": "A", "year": 2020}, "a2.mkv": {"title": "A", "year": 2020},
                                              "b.mkv": {"title": "B", "year": None}}}
        keeper.finish(self.state, "abc", rec, "imported 2 movie(s)", app="Radarr", by="keeper", count=2)
        self.assertEqual(self.state.data["events"][0][2], {"kind": "imported", "name": "Pack.2020", "titles": ["A (2020)", "B"],
                                                           "source": "torrent", "app": "Radarr", "by": "keeper",
                                                           "count": 2})


class SeedingRecords(Seeding):
    def test_what_stayed_in_torrents_is_counted(self):
        self.removals(self.torrent({"movie.mkv": 5 * GB, "movie.en.srt": 50_000}, in_library={"movie.mkv"}))
        self.assertEqual(self.state.data["events"][0][2], {"kind": "seed_done", "name": "Pack", "kept": 1})


class LooseRecords(Loose):
    def test_a_move_into_files_says_why(self):
        (self.dl / "notes.txt").write_text("mine")
        os.utime(self.dl / "notes.txt", (1, 1))
        folder = self.download("Movie.2020.1080p", ["movie.mkv", "notes.txt"])
        movie = {"tmdbId": 1, "title": "Movie", "year": 2020, "id": 7}
        with mock.patch.object(keeper, "classify", return_value={"kind": "movie", "why": "",
                                                                 "files": {"Movie.2020.1080p/movie.mkv": movie}}):
            self.sorted("radarr", [{"path": str(folder / "movie.mkv")}])
        moves = {e[2]["name"]: e[2]["why"] for e in self.state.data["events"] if e[2]["kind"] == "to_files"}
        self.assertEqual(moves, {"notes.txt": "other", "Movie.2020.1080p": "leftover"})


class AppChecks(unittest.TestCase):
    """The page's 'does it run' check, against a real HTTP server that answers with the status in the path."""

    @classmethod
    def setUpClass(cls):
        class Answer(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(int(self.path.strip("/")))
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def state(self, url: str, headers: dict | None, key: str = "") -> str:
        with mock.patch.dict(keeper.KEYS, {"radarr": key}, clear=True):
            return keeper.app_state("radarr", url, headers)["state"]

    def test_an_answer_means_it_runs_unless_it_refuses_the_key(self):
        self.assertEqual(self.state(self.url + "/200", {}), "ok")
        self.assertEqual(self.state(self.url + "/404", {}), "ok")
        self.assertEqual(self.state(self.url + "/401", {}), "no_key")
        self.assertEqual(self.state(self.url + "/403", {}, key=KEY), "bad_key")
        self.assertEqual(self.state(self.url + "/401", None), "ok")  # an app the keeper needs no key for
        self.assertEqual(self.state(self.url + "/503", {}), "down")

    def test_a_closed_port_is_down_and_an_unknown_name_is_not_installed(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.assertEqual(self.state(f"http://127.0.0.1:{port}/", None), "down")
        unknown = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        with mock.patch.object(keeper.urllib.request, "urlopen", side_effect=unknown):
            self.assertEqual(self.state("http://radarr_server_1:7878/", {}), "absent")
        self.assertEqual(self.state("", None), "absent")  # QBIT_URL empty: not installed

    def test_every_app_is_recorded(self):
        state = keeper.State(Path(tempfile.mkdtemp(prefix="keeper-state-")) / "state.json")
        checks = {"radarr": (self.url + "/200", {}), "sonarr": (self.url + "/503", {}), "qbittorrent": ("", None)}
        with mock.patch.object(keeper, "app_checks", return_value=checks):
            keeper.check_apps(state)
        self.assertEqual({app: rec["state"] for app, rec in state.data["apps"].items()},
                         {"radarr": "ok", "sonarr": "down", "qbittorrent": "absent"})
        with mock.patch.object(keeper, "QBIT", ""):
            self.assertEqual(set(keeper.app_checks()), {"transmission", "radarr", "sonarr", "prowlarr", "jellyfin",
                                                        "qbittorrent", "jellyseerr", "pyload"})
            self.assertEqual(keeper.app_checks()["qbittorrent"][0], "")


class SettingsRecords(unittest.TestCase):
    def fix(self, state, session=None, keys=None, jellyfin=None):
        with mock.patch.dict(keeper.KEYS, keys or {}, clear=True), mock.patch.object(keeper, "QBIT", ""), \
                mock.patch.object(keeper, "transmission", return_value=session or {}), \
                mock.patch.object(keeper, "fix_clients", return_value=[]), \
                mock.patch.object(keeper, "radarr", return_value=[]), mock.patch.object(keeper, "DRY_RUN", True), \
                mock.patch.object(keeper, "jellyfin", side_effect=jellyfin):
            keeper.fix_settings(state)

    def test_a_put_back_setting_is_named(self):
        state = keeper.State(Path(tempfile.mkdtemp(prefix="keeper-state-")) / "state.json")
        good = {"download-dir": keeper.TORRENTS_DIR, "incomplete-dir": keeper.INCOMPLETE_DIR,
                "incomplete-dir-enabled": True, "seedRatioLimited": True, "seedRatioLimit": keeper.RATIO,
                "port-forwarding-enabled": False, "rename-partial-files": True}
        self.fix(state, good | {"seedRatioLimit": 5.0})
        self.assertEqual(state.data["events"][0][2], {"kind": "settings", "app": "Transmission", "keys": ["seedRatioLimit"]})
        self.assertEqual(web.sentence(state.data["events"][0])[0], "Put back Transmission's seeding ratio")

    def test_a_jellyfin_library_on_all_of_downloads_is_noted_once_each_time(self):
        state = keeper.State(Path(tempfile.mkdtemp(prefix="keeper-state-")) / "state.json")
        answers, notes, lasting = [[{"Locations": ["/downloads"]}]] * 2 + [[]] + [[{"Locations": ["/downloads"]}]], [], []
        for answer in answers:
            self.fix(state, keys={"jellyfin": KEY}, jellyfin=lambda *a, answer=answer: answer)
            notes.append(sum(e[2]["kind"] == "jellyfin_library" for e in state.data["events"]))
            lasting.append(state.data["jellyfin_all_downloads"])
        self.assertEqual((notes, lasting), ([1, 1, 1, 2], [True, True, False, True]))
        self.fix(state)  # the key is gone: nothing is known about the libraries any more
        self.assertNotIn("jellyfin_all_downloads", state.data)

    def test_qbittorrent_categories_are_created_and_fixed_hourly(self):
        state = keeper.State(Path(tempfile.mkdtemp(prefix="keeper-state-")) / "state.json")
        good_prefs = {"save_path": keeper.TORRENTS_DIR, "temp_path_enabled": True, "temp_path": keeper.INCOMPLETE_DIR,
                      "auto_tmm_enabled": True, "category_changed_tmm_enabled": True,
                      "torrent_changed_tmm_enabled": True, "upnp": False}
        # First: missing both categories -> createCategory for each
        calls = []

        def qbit_create(path, form=None):
            calls.append((path, form))
            if path == "/app/preferences":
                return good_prefs
            if path == "/torrents/categories":
                return {}
            return None

        good_tr = {"download-dir": keeper.TORRENTS_DIR, "incomplete-dir": keeper.INCOMPLETE_DIR,
                   "incomplete-dir-enabled": True, "seedRatioLimited": True, "seedRatioLimit": keeper.RATIO,
                   "port-forwarding-enabled": False, "rename-partial-files": True}
        rad = lambda method, path, body=None, **p: [{"path": keeper.MOVIE_ROOT}] if path == "/rootfolder" else []
        with mock.patch.dict(keeper.KEYS, {"radarr": KEY}, clear=True), \
                mock.patch.object(keeper, "QBIT", "http://qbit"), \
                mock.patch.object(keeper, "qbit", side_effect=qbit_create), \
                mock.patch.object(keeper, "transmission", return_value=good_tr), \
                mock.patch.object(keeper, "fix_clients", return_value=[]), \
                mock.patch.object(keeper, "radarr", side_effect=rad):
            keeper.fix_settings(state)
        self.assertEqual(calls, [
            ("/app/preferences", None),
            ("/torrents/categories", None),
            ("/torrents/createCategory", {"category": keeper.CATEGORY, "savePath": keeper.MOVIES_DL_DIR}),
            ("/torrents/createCategory", {"category": keeper.TV_CATEGORY, "savePath": keeper.TV_DL_DIR}),
        ])
        self.assertEqual(state.data["events"][0][2],
                         {"kind": "settings", "app": "qBittorrent", "keys": ["movie_category", "tv_category"]})
        self.assertEqual(web.sentence(state.data["events"][0])[0],
                         "Put back qBittorrent's movie category and TV category")

        # Second: drifted savePath on tv-sonarr -> editCategory only for that one
        calls.clear()

        def qbit_edit(path, form=None):
            calls.append((path, form))
            if path == "/app/preferences":
                return good_prefs
            if path == "/torrents/categories":
                return {keeper.CATEGORY: {"name": keeper.CATEGORY, "savePath": keeper.MOVIES_DL_DIR},
                        keeper.TV_CATEGORY: {"name": keeper.TV_CATEGORY, "savePath": "/downloads/wrong"}}
            return None

        with mock.patch.dict(keeper.KEYS, {"radarr": KEY}, clear=True), \
                mock.patch.object(keeper, "QBIT", "http://qbit"), \
                mock.patch.object(keeper, "qbit", side_effect=qbit_edit), \
                mock.patch.object(keeper, "transmission", return_value=good_tr), \
                mock.patch.object(keeper, "fix_clients", return_value=[]), \
                mock.patch.object(keeper, "radarr", side_effect=rad):
            keeper.fix_settings(state)
        self.assertEqual(calls, [
            ("/app/preferences", None),
            ("/torrents/categories", None),
            ("/torrents/editCategory", {"category": keeper.TV_CATEGORY, "savePath": keeper.TV_DL_DIR}),
        ])
        self.assertEqual(state.data["events"][0][2],
                         {"kind": "settings", "app": "qBittorrent", "keys": ["tv_category"]})

        # Third: categories already right -> no create/edit calls
        calls.clear()

        def qbit_ok(path, form=None):
            calls.append((path, form))
            if path == "/app/preferences":
                return good_prefs
            if path == "/torrents/categories":
                return {keeper.CATEGORY: {"name": keeper.CATEGORY, "savePath": keeper.MOVIES_DL_DIR},
                        keeper.TV_CATEGORY: {"name": keeper.TV_CATEGORY, "savePath": keeper.TV_DL_DIR}}
            return None

        with mock.patch.dict(keeper.KEYS, {"radarr": KEY}, clear=True), \
                mock.patch.object(keeper, "QBIT", "http://qbit"), \
                mock.patch.object(keeper, "qbit", side_effect=qbit_ok), \
                mock.patch.object(keeper, "transmission", return_value=good_tr), \
                mock.patch.object(keeper, "fix_clients", return_value=[]), \
                mock.patch.object(keeper, "radarr", side_effect=rad):
            keeper.fix_settings(state)
        self.assertEqual(calls, [("/app/preferences", None), ("/torrents/categories", None)])


class QbitCategories(Downloads):
    """Finished qBittorrent torrents in radarr/tv-sonarr are imported once as a copy (hardlink) while
    qBittorrent keeps seeding; unfinished, already-in-library, and other categories stay untouched."""

    def setUp(self):
        super().setUp()
        self.clock = Clock(self)
        tor = self.dl / "Torrents"
        for name, value in (("QBIT", "http://qbit"), ("TORRENTS_DIR", str(tor)),
                            ("MOVIES_DL_DIR", str(tor / "Movies")), ("TV_DL_DIR", str(tor / "TV")),
                            ("INCOMPLETE_DIR", str(tor / "_incomplete")), ("MIN_VIDEO", 1)):
            patch = mock.patch.object(keeper, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        (tor / "Movies").mkdir(parents=True)
        (tor / "TV").mkdir(parents=True)
        self.tor = tor

    def make_torrent(self, subdir: str, name: str, filename: str, category: str, h: str = "H1",
                     progress: float = 1) -> tuple[dict, Path]:
        save = self.tor / subdir
        folder = save / name
        folder.mkdir(parents=True, exist_ok=True)
        video = folder / filename
        video.write_text("video")
        t = {"hash": h, "name": name, "category": category, "progress": progress,
             "save_path": str(save), "content_path": str(folder)}
        return t, video

    def run_qbit(self, torrents_list, files_by_hash, radarr_arr=None, sonarr_arr=None, classify_ret=None):
        qbit_calls = []

        def qbit_call(path, form=None):
            qbit_calls.append((path, form))
            if path == "/torrents/info":
                return torrents_list
            if path.startswith("/torrents/files?hash="):
                return files_by_hash.get(path.split("=", 1)[1], [])
            raise AssertionError(f"unexpected qbit call: {path} {form}")

        rad = radarr_arr or FakeArr([])
        son = sonarr_arr or FakeArr([])
        cls_patch = mock.patch.object(keeper, "classify", return_value=classify_ret) if classify_ret else mock.patch.object(keeper, "classify", wraps=keeper.classify)
        with mock.patch.object(keeper, "qbit", side_effect=qbit_call), \
                mock.patch.dict(keeper.KEYS, {"radarr": KEY, "sonarr": KEY}, clear=True), \
                mock.patch.object(keeper, "radarr", side_effect=rad), \
                mock.patch.object(keeper, "sonarr", side_effect=son), cls_patch:
            keeper.handle_qbit(self.state)
        return qbit_calls

    def test_finished_radarr_torrent_is_imported_once_as_copy_and_followed_to_completion(self):
        t, video = self.make_torrent("Movies", "Film.2024.1080p", "film.mkv", keeper.CATEGORY, h="ABC1")
        movie = {"tmdbId": 42, "title": "Film", "year": 2024, "id": 7}
        cls = {"kind": "movie", "why": "1 movie(s)", "files": {"Film.2024.1080p/film.mkv": movie}}
        rad = FakeArr([{"path": str(video)}], status="started")
        son = mock.MagicMock()

        calls1 = self.run_qbit([t], {"abc1": [{"name": "Film.2024.1080p/film.mkv", "size": 5 * GB}]},
                               radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        self.assertEqual(len(rad.posted), 1)
        self.assertEqual(rad.posted[0]["importMode"], "copy")
        self.assertEqual(rad.posted[0]["files"][0]["path"], str(video))
        son.assert_not_called()
        self.assertIn("abc1", self.state.data["qbit"])
        self.assertEqual(self.state.data["qbit"]["abc1"]["status"], "movie")
        self.assertTrue(video.exists())

        # Still running -> asked once, not posted again; after IMPORT_NOTE flags still_importing
        self.clock.now += keeper.IMPORT_NOTE + 10
        calls2 = self.run_qbit([t], {"abc1": [{"name": "Film.2024.1080p/film.mkv", "size": 5 * GB}]},
                               radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        self.assertEqual(len(rad.posted), 1)
        self.assertIn("qbit:abc1", self.state.data["needs_look"])
        self.assertEqual(self.state.data["needs_look"]["qbit:abc1"]["kind"], "still_importing")

        # Completed -> done, still_importing cleared, imported event with source="qbit"
        rad.status = "completed"
        calls3 = self.run_qbit([t], {"abc1": [{"name": "Film.2024.1080p/film.mkv", "size": 5 * GB}]},
                               radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        self.assertEqual(len(rad.posted), 1)
        self.assertEqual(self.state.data["qbit"]["abc1"]["status"], "done")
        self.assertNotIn("qbit:abc1", self.state.data["needs_look"])
        imported_ev = next(e for e in self.state.data["events"] if len(e) > 2 and e[2]["kind"] == "imported")
        self.assertEqual(imported_ev[2]["source"], "qbit")
        self.assertIn("from qBittorrent", web.sentence(imported_ev)[0])

        # Subsequent tick -> done, never re-imported, only reads /torrents/info
        calls4 = self.run_qbit([t], {"abc1": [{"name": "Film.2024.1080p/film.mkv", "size": 5 * GB}]},
                               radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        self.assertEqual(len(rad.posted), 1)
        for path, form in calls1 + calls2 + calls3 + calls4:
            self.assertIsNone(form)
            self.assertIn(path.split("?")[0], ("/torrents/info", "/torrents/files"))

    def test_tv_sonarr_category_goes_to_sonarr_as_copy(self):
        t, video = self.make_torrent("TV", "Show.S01.1080p", "Show.S01E01.mkv", keeper.TV_CATEGORY, h="TV1")
        show = {"tvdbId": 99, "title": "Show", "year": 2023, "id": 12}
        cls = {"kind": "tv", "why": "TV: Show", "files": {}, "series": show}
        rad = mock.MagicMock()
        son = FakeArr([{"path": str(video), "episodes": [{"id": 101}]}], status="completed")

        calls = self.run_qbit([t], {"tv1": [{"name": "Show.S01.1080p/Show.S01E01.mkv", "size": 2 * GB}]},
                              radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        self.run_qbit([t], {"tv1": [{"name": "Show.S01.1080p/Show.S01E01.mkv", "size": 2 * GB}]},
                      radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        rad.assert_not_called()
        self.assertEqual(len(son.posted), 1)
        self.assertEqual(son.posted[0]["importMode"], "copy")
        self.assertEqual(self.state.data["qbit"]["tv1"]["status"], "done")
        self.assertTrue(all(form is None for _, form in calls))

    def test_unfinished_already_in_library_and_other_category_torrents_are_untouched(self):
        unfinished, _ = self.make_torrent("Movies", "Downloading.2024", "a.mkv", keeper.CATEGORY, h="U1", progress=0.5)
        in_lib, lib_vid = self.make_torrent("Movies", "Already.2024", "b.mkv", keeper.CATEGORY, h="L1", progress=1)
        lib_dir = self.dl / "Media" / "Movies" / "Already (2024)"
        lib_dir.mkdir(parents=True)
        os.link(lib_vid, lib_dir / "Already (2024).mkv")
        other, _ = self.make_torrent("Games", "Ubuntu.ISO", "ubuntu.mkv", "games", h="O1", progress=1)
        uncat, _ = self.make_torrent("", "Loose.2024", "loose.mkv", "", h="N1", progress=1)
        uncat["save_path"] = str(self.tor)
        uncat["content_path"] = str(self.tor / "Loose.2024")

        rad = mock.MagicMock()
        son = mock.MagicMock()
        calls = self.run_qbit(
            [unfinished, in_lib, other, uncat],
            {"u1": [{"name": "Downloading.2024/a.mkv", "size": GB}],
             "l1": [{"name": "Already.2024/b.mkv", "size": GB}],
             "o1": [{"name": "Ubuntu.ISO/ubuntu.mkv", "size": GB}],
             "n1": [{"name": "Loose.2024/loose.mkv", "size": GB}]},
            radarr_arr=rad, sonarr_arr=son,
        )
        rad.assert_not_called()
        son.assert_not_called()
        self.assertEqual(self.state.data["qbit"], {})
        self.assertEqual(self.state.data["events"], [])
        self.assertEqual(calls, [("/torrents/info", None), ("/torrents/files?hash=l1", None)])

    def test_failed_import_is_listed_under_needs_you_and_cleared_when_gone(self):
        t, video = self.make_torrent("Movies", "Bad.Movie.2024", "bad.mkv", keeper.CATEGORY, h="F1")
        movie = {"tmdbId": 42, "title": "Bad Movie", "year": 2024, "id": 7}
        cls = {"kind": "movie", "why": "1 movie(s)", "files": {"Bad.Movie.2024/bad.mkv": movie}}
        rad = FakeArr([{"path": str(video)}], status="failed")

        self.run_qbit([t], {"f1": [{"name": "Bad.Movie.2024/bad.mkv", "size": 5 * GB}]},
                      radarr_arr=rad, classify_ret=cls)
        self.run_qbit([t], {"f1": [{"name": "Bad.Movie.2024/bad.mkv", "size": 5 * GB}]},
                      radarr_arr=rad, classify_ret=cls)
        what, why, fix = page_words(self.state, "qbit:f1")
        self.assertEqual(what, "Could not sort Bad.Movie.2024")
        self.assertIn("Radarr could not import it", why)
        self.assertIn("Radarr > Wanted > Manual Import", fix)
        self.assertEqual(self.state.data["needs_look"]["qbit:f1"]["source"], "qbit")

        # Needs you entry stays while qBittorrent is unreachable, clears once torrent leaves qBittorrent
        with mock.patch.object(keeper, "transmission", return_value={"torrents": []}), \
                mock.patch.object(keeper, "qbit", side_effect=urllib.error.URLError("down")):
            keeper.prune_needs(self.state)
        self.assertIn("qbit:f1", self.state.data["needs_look"])

        with mock.patch.object(keeper, "transmission", return_value={"torrents": []}), \
                mock.patch.object(keeper, "qbit", return_value=[]):
            keeper.prune_needs(self.state)
        self.assertNotIn("qbit:f1", self.state.data["needs_look"])

    def test_classify_disagreeing_with_category_follows_classify_and_notes_it(self):
        t, video = self.make_torrent("Movies", "Show.S01.1080p", "Show.S01E01.mkv", keeper.CATEGORY, h="M1")
        show = {"tvdbId": 77, "title": "Show", "year": 2024, "id": 5}
        cls = {"kind": "tv", "why": "TV: Show", "files": {}, "series": show}
        rad = mock.MagicMock()
        son = FakeArr([{"path": str(video), "episodes": [{"id": 201}]}], status="completed")

        self.run_qbit([t], {"m1": [{"name": "Show.S01.1080p/Show.S01E01.mkv", "size": 2 * GB}]},
                      radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        self.run_qbit([t], {"m1": [{"name": "Show.S01.1080p/Show.S01E01.mkv", "size": 2 * GB}]},
                      radarr_arr=rad, sonarr_arr=son, classify_ret=cls)
        rad.assert_not_called()
        self.assertEqual(len(son.posted), 1)
        self.assertEqual(son.posted[0]["importMode"], "copy")
        mismatch = next(e for e in self.state.data["events"] if len(e) > 2 and e[2]["kind"] == "qbit_mismatch")
        self.assertEqual(mismatch[2]["app"], "Sonarr")
        self.assertIn("despite its radarr category", web.sentence(mismatch)[0])


if __name__ == "__main__":
    unittest.main()
