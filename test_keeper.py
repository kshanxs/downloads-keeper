"""Unit tests for the pure parts of keeper.py: python3 -m unittest -v"""

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="keeper-test-")  # never the real data folder
import keeper  # noqa: E402
import web  # noqa: E402

GB = 1024**3
KEY = "0123456789abcdef0123456789abcdef"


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
        self.state = keeper.State(web.STATE_FILE)


class SeedingDone(Downloads):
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


class LooseLeftovers(Downloads):
    """After a pyLoad download is imported, what Radarr or Sonarr left behind moves to Files/, never deleted."""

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

    def imported(self, video: Path):
        """What a successful import does: Radarr or Sonarr moves the video out."""
        def run(*args, **kwargs):
            video.unlink()
            return 1, []
        return run

    def test_a_personal_note_next_to_a_movie_moves_to_files(self):
        folder = self.download("Movie.2020.1080p", ["movie.mkv", "notes.txt", "Subs/"])
        (self.dl / "Files" / "Movie.2020.1080p").mkdir(parents=True)  # an older item with the same name
        movie = {"tmdbId": 1, "title": "Movie", "year": 2020, "id": 7}
        with mock.patch.object(keeper, "classify", return_value={"kind": "movie", "why": "",
                                                                 "files": {"Movie.2020.1080p/movie.mkv": movie}}), \
                mock.patch.object(keeper, "manual_import", side_effect=self.imported(folder / "movie.mkv")):
            keeper.tidy(self.state)
        self.assertFalse(folder.exists())
        self.assertEqual((self.dl / "Files" / "Movie.2020.1080p (2)" / "notes.txt").read_text(), "my own notes.txt")
        self.assertFalse((self.dl / "Files" / "Movie.2020.1080p (2)" / "Subs").exists())

    def test_photos_next_to_episodes_move_to_files(self):
        folder = self.download("Show.S01.1080p", ["Show.S01E01.mkv", "Photos/beach.jpg"])
        show = {"tvdbId": 1, "title": "Show", "year": 2020, "id": 3}
        with mock.patch.object(keeper, "classify", return_value={"kind": "tv", "why": "", "files": {}, "series": show}), \
                mock.patch.object(keeper, "sonarr_import", side_effect=self.imported(folder / "Show.S01E01.mkv")):
            keeper.tidy(self.state)
        self.assertEqual((self.dl / "Files" / "Show.S01.1080p" / "Photos" / "beach.jpg").read_text(),
                         "my own Photos/beach.jpg")

    def test_a_folder_left_empty_is_removed(self):
        folder = self.download("Movie.2021", ["movie.mkv", "Subs/"])
        movie = {"tmdbId": 2, "title": "Movie", "year": 2021, "id": 8}
        with mock.patch.object(keeper, "classify", return_value={"kind": "movie", "why": "",
                                                                 "files": {"Movie.2021/movie.mkv": movie}}), \
                mock.patch.object(keeper, "manual_import", side_effect=self.imported(folder / "movie.mkv")):
            keeper.tidy(self.state)
        self.assertFalse(folder.exists())
        self.assertEqual(list((self.dl / "Files").iterdir()), [])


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

        with mock.patch.dict(keeper.KEYS, {"sonarr": KEY}, clear=True), mock.patch.object(keeper, "QBIT", ""), \
                mock.patch.object(keeper, "radarr", side_effect=arr("radarr")), \
                mock.patch.object(keeper, "sonarr", side_effect=arr("sonarr")), \
                mock.patch.object(keeper, "transmission", return_value={}), \
                mock.patch.object(keeper, "fix_clients", return_value=[]):
            keeper.fix_settings(self.state)
        self.assertEqual(exists_when_added, {"radarr": True, "sonarr": True})
        for root in (keeper.MOVIE_ROOT, keeper.TV_ROOT):
            self.assertEqual(os.stat(root).st_uid, os.getuid())


if __name__ == "__main__":
    unittest.main()
