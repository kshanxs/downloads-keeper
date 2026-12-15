"""Unit tests for the pure parts of keeper.py: python3 -m unittest -v"""

import os
import tempfile
import unittest
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="keeper-test-")  # never the real data folder
import keeper  # noqa: E402

GB = 1024**3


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


if __name__ == "__main__":
    unittest.main()
