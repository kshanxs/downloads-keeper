"""Tests for the page, settings and Recyclarr files (web.py) and the keeper's run status: python3 -m unittest -v"""

import http.client
import json
import os
import shutil
import stat
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="keeper-test-")  # never the real data folder
import keeper  # noqa: E402
import web  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"
HOURLY = ("Checking app settings", "Writing the report")  # every hourly step, due now


class DataDir(unittest.TestCase):
    """Each test starts with an empty data folder."""

    def setUp(self):
        shutil.rmtree(web.DATA, ignore_errors=True)
        web.setup()


class Crypt(unittest.TestCase):
    def test_matches_openssl(self):
        # openssl passwd -5 -salt <salt> <password>
        self.assertEqual(web.sha256_crypt("Hello world!", "saltstring"),
                         "$5$saltstring$5B8vYYiY.CVt1RlTTf8KbXBH3hsxY/GNooZaBBGWEc5")
        self.assertEqual(web.sha256_crypt("a much longer password that goes past thirty-two bytes for sure",
                                          "rounds5000x"),
                         "$5$rounds5000x$5oWIHY9cb5DoOlI0mMxki5uAMlN7aUOwMjn0u.UQ9LD")

    def test_random_salt(self):
        a, b = web.sha256_crypt("same password"), web.sha256_crypt("same password")
        self.assertNotEqual(a, b)
        salt = a.split("$")[2]
        self.assertEqual(web.sha256_crypt("same password", salt), a)


class Keys(unittest.TestCase):
    def test_saved_beats_environment_beats_found(self):
        env = {"RADARR_KEY": "env-radarr", "FOUND_RADARR_KEY": "found-radarr", "FOUND_SONARR_KEY": "found-sonarr"}
        keys = web.api_keys({"radarr": "saved-radarr"}, env)
        self.assertEqual(keys["radarr"], ("saved-radarr", "saved here"))
        self.assertEqual(keys["sonarr"], ("found-sonarr", "found in Sonarr's settings"))
        self.assertEqual(web.api_keys({}, env)["radarr"], ("env-radarr", "environment variable"))
        self.assertEqual(keys["jellyfin"], ("", ""))


class Form(unittest.TestCase):
    def test_saves_valid_key_and_rejects_bad_one(self):
        keys, login, errors = web.apply_form({"radarr": [KEY], "sonarr": ["not a key!"]}, {}, "")
        self.assertEqual(keys, {"radarr": KEY})
        self.assertIsNone(login)
        self.assertEqual(len(errors), 1)
        self.assertIn("Sonarr", errors[0])

    def test_empty_field_keeps_and_forget_removes(self):
        keys, _, errors = web.apply_form({"forget": ["sonarr"]}, {"radarr": KEY, "sonarr": KEY}, "")
        self.assertEqual((keys, errors), ({"radarr": KEY}, []))

    def test_login_needs_a_long_enough_password(self):
        self.assertEqual(web.apply_form({"remote_user": ["me"], "remote_password": ["longenough"]}, {}, "")[1],
                         ("me", "longenough"))
        self.assertTrue(web.apply_form({"remote_user": ["me"], "remote_password": ["short"]}, {}, "")[2])
        self.assertTrue(web.apply_form({"remote_user": ["a:b"], "remote_password": ["longenough"]}, {}, "")[2])

    def test_password_is_at_most_256_bytes(self):
        self.assertEqual(web.apply_form({"remote_user": ["me"], "remote_password": ["é" * 128]}, {}, "")[1:],
                         (("me", "é" * 128), []))
        for password in ("x" * 257, "é" * 129, "x" * 65000):
            login, errors = web.apply_form({"remote_user": ["me"], "remote_password": [password]}, {}, "")[1:]
            self.assertEqual((login, len(errors)), (None, 1))

    def test_the_password_length_is_counted_and_explained_in_bytes(self):
        errors = web.apply_form({"remote_user": ["me"], "remote_password": ["é" * 129]}, {}, "")[2]
        self.assertIn("8 to 256 bytes", errors[0])
        self.assertEqual(web.apply_form({"remote_user": ["me"], "remote_password": ["é" * 4]}, {}, "")[1:],
                         (("me", "é" * 4), []))

    def test_hash_refuses_a_password_over_256_bytes(self):
        with self.assertRaises(ValueError):
            web.sha256_crypt("x" * 257)
        self.assertTrue(web.sha256_crypt("x" * 256).startswith("$5$"))

    def test_renaming_without_password_is_an_error_but_same_name_is_fine(self):
        self.assertTrue(web.apply_form({"remote_user": ["new"]}, {}, "old")[2])
        self.assertEqual(web.apply_form({"remote_user": ["old"]}, {}, "old")[1:], (None, []))


class Origin(unittest.TestCase):
    def test_only_this_page_may_post(self):
        self.assertTrue(web.same_origin({"Sec-Fetch-Site": "same-origin"}))
        self.assertFalse(web.same_origin({"Sec-Fetch-Site": "cross-site"}))
        self.assertFalse(web.same_origin({"Sec-Fetch-Site": "same-site"}))  # another app on the same Umbrel
        self.assertTrue(web.same_origin({"Origin": "http://umbrel.local:9097", "Host": "umbrel.local:9097"}))
        self.assertFalse(web.same_origin({"Origin": "http://evil.example", "Host": "umbrel.local:9097"}))
        self.assertTrue(web.same_origin({}))


class Page(unittest.TestCase):
    REPORT = "# Downloads keeper report\n\nUpdated now.\n\n## Space\n\n| Folder | Size |\n|---|---|\n| Media | 1 GB |\n\n" \
             "## Recent activity\n\n- sorted: <script>x</script>\n"

    def test_report_is_rendered_and_escaped(self):
        out = web.markdown(self.REPORT)
        self.assertIn("<h3>Space</h3>", out)
        self.assertIn("<td>Media</td><td>1 GB</td>", out)
        self.assertNotIn("<td>---</td>", out)
        self.assertIn("<li>sorted: &lt;script&gt;x&lt;/script&gt;</li>", out)
        self.assertNotIn("Downloads keeper report", out)

    def test_page_never_shows_a_key(self):
        keys = web.api_keys({"radarr": KEY}, {"FOUND_SONARR_KEY": "f" * 32})
        out = web.page({"last_run": 100, "problems": {"Tidying Downloads": "OSError: nope"}}, self.REPORT, keys,
                       {"radarr": KEY}, "phone", 160, "1.0.0")
        self.assertNotIn(KEY, out)
        self.assertNotIn("f" * 32, out)
        self.assertIn("saved here", out)
        self.assertIn("found in Sonarr&#x27;s settings", out)
        self.assertIn("Tidying Downloads: OSError: nope", out)
        self.assertIn("<b>phone</b>", out)
        self.assertIn("just now", out)

    def test_missing_key_and_login_are_called_out(self):
        out = web.page({}, "", web.api_keys({}, {}), {}, "", 0, "1.0.0")
        self.assertIn("<td>Radarr</td><td><span class=problem>missing</span>", out)
        self.assertIn('<td>Jellyfin</td><td><span class="muted">not set (optional)</span>', out)
        self.assertIn("port 9092 refuses everyone", out)
        self.assertIn("No report yet", out)


class Files(DataDir):
    def test_setup_makes_empty_login_and_default_recyclarr_config_once(self):
        self.assertEqual(web.HTPASSWD.read_text(), "")
        cfg = web.RECYCLARR / "recyclarr.yml"
        self.assertEqual(cfg.read_text(), web.DEFAULT_RECYCLARR.read_text())
        cfg.write_text("mine\n")
        web.setup()
        self.assertEqual(cfg.read_text(), "mine\n")

    def test_recyclarr_secrets_follow_the_keys(self):
        web.write_recyclarr_secrets({"radarr": KEY, "sonarr": ""})
        path = web.RECYCLARR / "secrets.yml"
        self.assertEqual(path.read_text(), f'radarr_api_key: "{KEY}"\nsonarr_api_key: ""\n')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_default_recyclarr_config_uses_those_secrets(self):
        text = web.DEFAULT_RECYCLARR.read_text()
        self.assertIn("!secret radarr_api_key", text)
        self.assertIn("!secret sonarr_api_key", text)


class Server(DataDir):
    def setUp(self):
        super().setUp()
        web.REPORT_FILE.write_text("## Needs a look\n\n- nothing\n")
        self.server = web.serve(port=0)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, form: str, site: str = "same-origin"):
        req = urllib.request.Request(self.url + "/settings", data=form.encode(), method="POST",
                                     headers={"Sec-Fetch-Site": site})
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(req) as r:
                return r.status, r.headers, r.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.headers, e.read().decode()

    def test_status_page(self):
        with urllib.request.urlopen(self.url + "/") as r:
            body = r.read().decode()
        self.assertEqual(r.status, 200)
        self.assertIn("<h3>Needs a look</h3>", body)

    def test_saving_keys_and_login(self):
        status, headers, _ = self.post(f"radarr={KEY}&remote_user=phone&remote_password=correct+horse")
        self.assertEqual((status, headers["Location"]), (303, "./?saved=1"))
        self.assertEqual(json.loads(web.KEYS_FILE.read_text()), {"radarr": KEY})
        self.assertEqual(stat.S_IMODE(web.KEYS_FILE.stat().st_mode), 0o600)
        user, hashed = web.HTPASSWD.read_text().strip().split(":", 1)
        self.assertEqual(user, "phone")
        self.assertEqual(web.sha256_crypt("correct horse", hashed.split("$")[2]), hashed)
        self.assertEqual(stat.S_IMODE(web.HTPASSWD.stat().st_mode), 0o644)
        self.assertEqual(web.api_keys(env={})["radarr"], (KEY, "saved here"))

    def test_bad_form_saves_nothing(self):
        status, _, body = self.post("radarr=nope&remote_user=phone&remote_password=short")
        self.assertEqual(status, 400)
        self.assertIn("Radarr API key", body)
        self.assertFalse(web.KEYS_FILE.exists())
        self.assertEqual(web.HTPASSWD.read_text(), "")

    def test_cross_site_post_is_refused(self):
        self.assertEqual(self.post(f"radarr={KEY}", site="cross-site")[0], 403)
        self.assertFalse(web.KEYS_FILE.exists())

    def test_a_huge_password_is_refused_quickly(self):
        start = time.monotonic()
        status, _, body = self.post("remote_user=phone&remote_password=" + "x" * 65000)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(status, 400)
        self.assertIn("256", body)
        self.assertEqual(web.HTPASSWD.read_text(), "")

    def test_the_page_shows_the_apps_own_report_not_the_one_in_downloads(self):
        downloads = Path(tempfile.mkdtemp(prefix="keeper-downloads-"))
        self.addCleanup(shutil.rmtree, downloads, True)
        web.KEYS_FILE.write_text(json.dumps({"radarr": KEY}))
        (downloads / "Keeper report.md").symlink_to(web.KEYS_FILE)
        with mock.patch.object(keeper, "DOWNLOADS", downloads), \
                mock.patch.object(keeper, "REPORT", downloads / "Keeper report.md"):
            keeper.report(keeper.State(web.STATE_FILE))
        (downloads / "Keeper report.md").write_text(f"## Planted\n\n- {KEY}\n")
        with urllib.request.urlopen(self.url + "/") as r:
            body = r.read().decode()
        self.assertIn("<h3>Recent activity</h3>", body)
        self.assertNotIn("Planted", body)
        self.assertNotIn(KEY, body)


class ReportInDownloads(DataDir):
    def test_a_symlink_there_is_replaced_never_followed(self):
        downloads = Path(tempfile.mkdtemp(prefix="keeper-downloads-"))
        self.addCleanup(shutil.rmtree, downloads, True)
        web.KEYS_FILE.write_text(json.dumps({"radarr": KEY}))
        link = downloads / "Keeper report.md"
        link.symlink_to(web.KEYS_FILE)
        with mock.patch.object(keeper, "DOWNLOADS", downloads), mock.patch.object(keeper, "REPORT", link):
            keeper.report(keeper.State(web.STATE_FILE))
        self.assertEqual(json.loads(web.KEYS_FILE.read_text()), {"radarr": KEY})
        self.assertFalse(link.is_symlink())
        self.assertTrue(link.read_text().startswith("# Downloads keeper report"))
        self.assertEqual(stat.S_IMODE(link.stat().st_mode), 0o644)
        self.assertEqual([p.name for p in downloads.iterdir()], ["Keeper report.md"])  # no temporary file left


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Tick(DataDir):
    def setUp(self):
        super().setUp()
        for name in ("MOVIE_ROOT", "TV_ROOT"):  # the library roots are made on every tick
            patch = mock.patch.object(keeper, name, str(web.DATA / name))
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(keeper, "check_apps")  # asks the real apps over the network
        patch.start()
        self.addCleanup(patch.stop)

    def test_without_radarr_key_nothing_runs_and_the_page_says_why(self):
        state = keeper.State(web.STATE_FILE)
        with mock.patch.dict(os.environ, {"RADARR_KEY": "", "FOUND_RADARR_KEY": ""}), \
                mock.patch.object(keeper, "handle_torrents") as handle:
            keeper.tick(state, hourly=HOURLY)
        handle.assert_not_called()
        keeper.check_apps.assert_called_once_with(state)  # the page still learns which apps answer
        saved = json.loads(web.STATE_FILE.read_text())
        self.assertIn("Radarr API key", saved["problems"])
        self.assertTrue(saved["last_run"])

    def test_a_failing_step_is_reported_and_the_others_still_run(self):
        state = keeper.State(web.STATE_FILE)
        with mock.patch.dict(os.environ, {"RADARR_KEY": "", "FOUND_RADARR_KEY": KEY}), \
                mock.patch.object(keeper, "handle_torrents", side_effect=urllib.error.URLError("down")), \
                mock.patch.object(keeper, "enforce_seed_time") as seed, mock.patch.object(keeper, "tidy"):
            keeper.tick(state, hourly=())
        seed.assert_called_once()
        self.assertEqual(state.data["problems"], {"Sorting Transmission torrents": "URLError: <urlopen error down>"})
        self.assertEqual(keeper.KEYS["radarr"], KEY)
        self.assertIn(f'radarr_api_key: "{KEY}"', (web.RECYCLARR / "secrets.yml").read_text())

    def test_an_hourly_failure_stays_listed_until_that_step_runs_fine(self):
        state = keeper.State(web.STATE_FILE)
        with mock.patch.dict(os.environ, {"RADARR_KEY": "", "FOUND_RADARR_KEY": KEY}), \
                mock.patch.object(keeper, "handle_torrents"), mock.patch.object(keeper, "enforce_seed_time"), \
                mock.patch.object(keeper, "tidy"), mock.patch.object(keeper, "report"), \
                mock.patch.object(keeper, "fix_settings", side_effect=OSError("Radarr down")) as fix:
            keeper.tick(state, hourly=HOURLY)
            keeper.tick(state, hourly=())
            self.assertEqual(state.data["problems"], {"Checking app settings": "OSError: Radarr down"})
            fix.side_effect = None
            keeper.tick(state, hourly=HOURLY)
        self.assertEqual(state.data["problems"], {})

    def test_state_written_by_another_version_still_loads(self):
        web.STATE_FILE.write_text(json.dumps({"problems": ["old list"], "events": [[1, "kept"]]}))
        state = keeper.State(web.STATE_FILE)
        self.assertEqual((state.data["problems"], state.data["events"]), ({}, [[1, "kept"]]))

    def test_a_state_that_is_not_an_object_is_set_aside_and_reported(self):
        downloads = Path(tempfile.mkdtemp(prefix="keeper-downloads-"))
        self.addCleanup(shutil.rmtree, downloads, True)
        for text in ("null", "[[\"torrents\", 1]]", "{not json"):
            with self.subTest(text=text):
                for old in web.DATA.glob("state.json*"):
                    old.unlink()
                web.STATE_FILE.write_text(text)
                state = keeper.State(web.STATE_FILE)
                self.assertEqual((state.data["torrents"], state.data["problems"]), ({}, {}))
                bad = list(web.DATA.glob("state.json.bad-*"))
                self.assertEqual([b.read_text() for b in bad], [text])
                with mock.patch.object(keeper, "DOWNLOADS", downloads), \
                        mock.patch.object(keeper, "REPORT", downloads / "Keeper report.md"):
                    keeper.report(state)
                self.assertIn(bad[0].name, web.REPORT_FILE.read_text())


class IndexerProxy(DataDir):
    def test_noted_once_each_time_it_appears(self):
        state = keeper.State(web.STATE_FILE)
        answers = [[{"name": "FlareSolverr"}], [{"name": "FlareSolverr"}], [], [{"name": "FlareSolverr"}]]
        notes = []
        with mock.patch.dict(keeper.KEYS, {"prowlarr": KEY}), \
                mock.patch.object(keeper, "http", side_effect=lambda *a, **k: answers.pop(0)), \
                mock.patch.object(keeper, "transmission", return_value={}), \
                mock.patch.object(keeper, "fix_clients", return_value=[]), \
                mock.patch.object(keeper, "radarr", return_value=[]), mock.patch.object(keeper, "QBIT", ""), \
                mock.patch.object(keeper, "DRY_RUN", True):
            for _ in range(4):
                keeper.fix_settings(state)
                notes.append(sum("indexer proxy" in t for _, t in state.data["fixes"]))
        self.assertEqual(notes, [1, 1, 1, 2])


class NoQbittorrent(unittest.TestCase):
    def test_qbittorrent_is_skipped_when_not_installed(self):
        with mock.patch.object(keeper, "QBIT", ""), mock.patch.object(keeper, "http") as http:
            self.assertIsNone(keeper.qbit("/torrents/info"))
        http.assert_not_called()


class BadInput(DataDir):
    def post_with_length(self, length: str) -> int:
        server = web.serve(port=0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest("POST", "/settings")
        conn.putheader("Content-Length", length)
        conn.putheader("Sec-Fetch-Site", "same-origin")
        conn.endheaders()
        return conn.getresponse().status

    def test_a_negative_or_unreadable_content_length_is_refused(self):
        for length in ("-1", "ten"):
            with self.subTest(length=length):
                self.assertEqual(self.post_with_length(length), 400)
        self.assertFalse(web.KEYS_FILE.exists())

    def test_a_password_holding_a_nul_byte_is_refused(self):
        login, errors = web.apply_form({"remote_user": ["me"], "remote_password": ["long\0enough"]}, {}, "")[1:]
        self.assertEqual((login, len(errors)), (None, 1))

    def test_a_table_of_only_a_separator_line_renders(self):
        self.assertIn("<p>after</p>", web.markdown("## Space\n\n|---|---|\n\nafter\n"))


class Sentences(unittest.TestCase):
    """Each kind of event the keeper records, as the page says it."""

    CASES = [  # (event data, what happened, part of why)
        (dict(kind="unticked", name="Dune.2021", files=["setup.exe", "a.lnk"], count=3),
         "Unticked 3 files in Dune.2021: setup.exe, a.lnk and 1 more", "malware"),
        (dict(kind="movie_added", name="Dune.2021.2160p", titles=["Dune (2021)"]),
         "Recognised Dune.2021.2160p as Dune (2021) and handed it to Radarr", "until ratio 2 or 7 days"),
        (dict(kind="show_added", name="Severance.S02", title="Severance"),
         "Recognised Severance.S02 as Severance and handed it to Sonarr", "Torrents/TV"),
        (dict(kind="imported", name="Dune.2021", titles=["Dune (2021)"], source="torrent", app="Radarr", by="app"),
         "Radarr imported Dune (2021) into Media/Movies", "hardlink"),
        (dict(kind="imported", name="Pack", titles=["A (2020)", "B (2021)"], source="torrent", app="Radarr",
              by="keeper", count=2, notes=["c.mkv: not a movie"]),
         "Imported A (2020) and B (2021) into Media/Movies through Radarr", "3 minutes"),
        (dict(kind="imported", name="Show.S01", titles=["Show"], source="loose", app="Sonarr", by="keeper", count=8),
         "Moved 8 episode files of Show from Downloads into Media/TV through Sonarr", "pyLoad"),
        (dict(kind="seed_stopped", name="X", days=7), "Stopped seeding X", "7 days"),
        (dict(kind="seed_done", name="X", kept=0), "Removed X from Transmission after seeding", "library copy stays"),
        (dict(kind="seed_done", name="X", kept=2),
         "Removed X from Transmission after seeding, and left its files in Torrents/", "no copy of 2 files"),
        (dict(kind="to_files", name="notes.txt", dest="notes (2).txt", why="other"),
         "Moved notes.txt into Files/ as notes (2).txt", "not a movie or show"),
        (dict(kind="needs_look", need="unmatched", name="X", app="Radarr", detail="has a year but no movie matched"),
         "Could not sort X", "found no match for its name"),
        (dict(kind="settings", app="Transmission", keys=["seedRatioLimited", "seedRatioLimit", "download-dir"]),
         "Put back Transmission's seeding ratio and download folder", "Umbrel's media set-up"),
        (dict(kind="client", app="Sonarr", client="qBittorrent"), "Turned qBittorrent off in Sonarr again",
         "through Transmission"),
        (dict(kind="client", app="Radarr", client="Transmission", folder="/downloads/Torrents/Movies"),
         "Put back Radarr's Transmission download client, saving to Torrents/Movies", "Umbrel's media set-up"),
        (dict(kind="root_added", app="Radarr", folder="Media/Movies"), "Put back Media/Movies as Radarr's root folder",
         "files the library there"),
        (dict(kind="root_removed", app="Radarr", folder="/downloads/movies"), "Removed movies from Radarr's root folders",
         "No movie was in it"),
        (dict(kind="indexer_proxy"), "Prowlarr has an indexer proxy (FlareSolverr) again", "Prowlarr > Settings > Indexers"),
        (dict(kind="jellyfin_library"), "A Jellyfin library points at all of Downloads", "Media/Movies"),
        (dict(kind="check_failed", app="Prowlarr", error="timed out"), "Could not reach Prowlarr for the hourly check",
         "timed out"),
        (dict(kind="state_reset", bad="state.json.bad-1"),
         "Set an unreadable state.json aside as state.json.bad-1 and started fresh", "files are untouched"),
    ]

    def test_every_kind_reads_as_a_sentence(self):
        self.assertEqual({d["kind"] for d, _, _ in self.CASES}, set(web.SENTENCES))
        for data, what, why in self.CASES:
            with self.subTest(kind=data["kind"], what=what):
                got_what, got_why = web.sentence([1, "raw text", data])
                self.assertEqual(got_what, what)
                self.assertIn(why, got_why)

    def test_an_event_from_before_or_from_another_version_reads_as_its_text(self):
        self.assertEqual(web.sentence([1, "sorted: X - imported by Radarr"]), ("Sorted: X - imported by Radarr", ""))
        self.assertEqual(web.sentence([1, "raw text", {"kind": "imported"}]), ("Raw text", ""))  # facts missing
        self.assertEqual(web.sentence([1, "raw text", {"kind": "a later kind"}]), ("Raw text", ""))

    def test_entries_in_a_shape_it_cannot_read_are_skipped(self):
        self.assertEqual(web.events({"events": [[2, "b", {}], "junk", [None, "x"], [1], [1, "a"]]}),
                         [[2, "b", {}], [1, "a"]])
        self.assertEqual(web.events({"events": None}), [])

    def test_the_words_use_the_keepers_own_limits(self):
        self.assertEqual((web.SEED_RATIO, web.SEED_MINUTES, web.RADARR_GRACE, web.IMPORT_NOTE),
                         (keeper.RATIO, keeper.SEED_MINUTES, keeper.RADARR_GRACE, keeper.IMPORT_NOTE))


if __name__ == "__main__":
    unittest.main()
