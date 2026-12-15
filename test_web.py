"""Tests for the page, settings and Recyclarr files (web.py) and the keeper's run status: python3 -m unittest -v"""

import json
import os
import shutil
import stat
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="keeper-test-")  # never the real data folder
import keeper  # noqa: E402
import web  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"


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
        self.report = Path(web.DATA) / "report.md"
        self.report.write_text("## Needs a look\n\n- nothing\n")
        self.server = web.serve(self.report, port=0)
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


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Tick(DataDir):
    def test_without_radarr_key_nothing_runs_and_the_page_says_why(self):
        state = keeper.State(web.STATE_FILE)
        with mock.patch.dict(os.environ, {"RADARR_KEY": "", "FOUND_RADARR_KEY": ""}), \
                mock.patch.object(keeper, "handle_torrents") as handle:
            keeper.tick(state, hourly=True)
        handle.assert_not_called()
        saved = json.loads(web.STATE_FILE.read_text())
        self.assertIn("Radarr API key", saved["problems"])
        self.assertTrue(saved["last_run"])

    def test_a_failing_step_is_reported_and_the_others_still_run(self):
        state = keeper.State(web.STATE_FILE)
        with mock.patch.dict(os.environ, {"RADARR_KEY": "", "FOUND_RADARR_KEY": KEY}), \
                mock.patch.object(keeper, "handle_torrents", side_effect=urllib.error.URLError("down")), \
                mock.patch.object(keeper, "enforce_seed_time") as seed, mock.patch.object(keeper, "tidy"):
            keeper.tick(state, hourly=False)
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
            keeper.tick(state, hourly=True)
            keeper.tick(state, hourly=False)
            self.assertEqual(state.data["problems"], {"Checking app settings": "OSError: Radarr down"})
            fix.side_effect = None
            keeper.tick(state, hourly=True)
        self.assertEqual(state.data["problems"], {})

    def test_state_written_by_another_version_still_loads(self):
        web.STATE_FILE.write_text(json.dumps({"problems": ["old list"], "events": [[1, "kept"]]}))
        state = keeper.State(web.STATE_FILE)
        self.assertEqual((state.data["problems"], state.data["events"]), ({}, [[1, "kept"]]))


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


if __name__ == "__main__":
    unittest.main()
