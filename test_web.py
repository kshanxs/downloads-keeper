"""Tests for the page, settings and Recyclarr files (web.py) and the keeper's run status: python3 -m unittest -v"""

import http.client
import json
import os
import re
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


def look(kind: str, **facts) -> dict:
    return {"text": "the keeper's own words", "kind": kind, "ts": 1000, **facts}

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
        self.assertIn('<label for="radarr">Radarr</label><span class="src missing">missing</span>', out)
        self.assertIn('<label for="jellyfin">Jellyfin</label><span class="src">not set (optional)</span>', out)
        self.assertIn("port 9092 refuses everyone", out)
        self.assertIn("No report yet", out)


    STATE = {"last_run": 1000, "apps": {"radarr": {"state": "ok"}, "sonarr": {"state": "down", "detail": "Connection refused"},
                                        "qbittorrent": {"state": "absent"}},
             "needs_look": {"h": look("unmatched", name="Dune.2021", source="torrent", app="Radarr",
                                      detail="has a year but no movie matched")},
             "events": [[1000, "movie torrent: Dune.2021 -> Dune (2021)",
                         {"kind": "movie_added", "name": "Dune.2021", "titles": ["Dune (2021)"]}],
                        [900, "sorted: <script>x</script> - imported by Radarr"]],
             "space": {"Media": 3 * 1024**4, "Torrents": 2 * 1024**3}}

    def test_the_page_says_what_happened_what_needs_the_owner_and_how_apps_connect(self):
        keys = web.api_keys({}, {"FOUND_RADARR_KEY": KEY})
        out = web.page(self.STATE, "", keys, {}, "", 1060, "1.1.0")
        self.assertIn('<span class="headline">Sonarr is unreachable</span><a class="detail" href="#needs">2 things need you</a>',
                      out)
        self.assertIn("Recognised Dune.2021 as Dune (2021) and handed it to Radarr", out)
        self.assertIn("Fix:</b>Pick the title in Radarr › Wanted › Manual Import.", out)
        self.assertIn("<span>Unreachable</span><span class=\"muted\">Connection refused</span>", out)
        self.assertIn("Not installed", out)
        self.assertIn("Media 3.0 TB", out)
        self.assertIn("Sorted: &lt;script&gt;x&lt;/script&gt; - imported by Radarr", out)  # an old event, escaped
        self.assertNotIn(KEY, out)
        for part, html_ in web.live_parts(self.STATE, keys, "", 1060).items():  # app.js swaps these in
            self.assertIn(f'<div id="{part}" data-h="{web.digest(html_)}"', out)

    def test_the_page_is_a_single_flow_of_five_sections_with_sticky_nav(self):
        out = web.page(self.STATE, "", web.api_keys({}, {"FOUND_RADARR_KEY": KEY}), {}, "", 1060, "1.1.0")
        self.assertEqual(re.findall(r'<section id="([a-z]+)" class="panel"', out),
                         ["needs", "now", "flow", "activity", "settings"])
        nav = re.findall(r'<nav class="tabs".*?</nav>', out, re.S)[0]
        self.assertEqual(nav.count("<a "), 5)
        for sec in ("needs", "now", "flow", "activity", "settings"):
            self.assertIn(f'<a href="#{sec}">', nav)
        self.assertIn('action="settings#settings"', out)
        self.assertIn('href="#needs"', out)
        self.assertEqual(out.count("<script"), 1)
        self.assertIn('<script src="app.js" defer></script>', out)
        self.assertIn('<div class="top-band">', out)
        calm = web.page({"last_run": 1000}, "", web.api_keys({}, {"FOUND_RADARR_KEY": KEY}), {}, "", 1060, "1.1.0")
        self.assertIn('<div class="top-band is-calm">', calm)

    def test_now_shows_active_pipeline_storage_and_grouped_app_pills(self):
        keys = web.api_keys({}, {"FOUND_RADARR_KEY": KEY})
        apps = web.render_apps(self.STATE, keys, "", 1060)
        self.assertEqual(len(re.findall(r'class="app-pill ', apps)), 10)
        self.assertIn('class="app-pill bad" data-node="sonarr"', apps)
        self.assertIn('data-node="qbittorrent"', apps)
        rich = {
            "last_run": 1000,
            "torrents": {"a1": {"name": "Movie.2024", "status": "movie", "ts": 900,
                                "import": {"app": "Radarr", "command": 1}}},
            "pyload": {"Show.S01": {"app": "Sonarr", "posted": 950}},
            "needs_look": {"qbit h1": {"kind": "qbit_unsorted", "name": "Qbit.Movie.2024", "source": "qbit",
                                       "app": "Radarr", "ts": 970, "path": "Torrents/Qbit.Movie.2024"}},
            "space": {"Media": 3 * 1024**4, "Torrents": 2 * 1024**3, "Files": 1024**3},
            "old_files": 4,
        }
        now_html = web.render_now(rich, 1060)
        self.assertIn('data-count="3"', now_html)
        self.assertIn("Movie.2024", now_html)
        self.assertIn("Radarr importing", now_html)
        self.assertIn("Show.S01", now_html)
        self.assertIn("Loose in Torrents/ (qBittorrent)", now_html)
        self.assertIn("4 items in Files/ untouched 90+ days", now_html)
        self.assertIn("Pipeline idle", web.render_now({}, 1060))

    def test_what_stops_the_keeper_is_open_and_the_rest_is_one_line_each(self):
        needs = web.needs_you(self.STATE, 1060)
        out = web.render_needs(needs)
        self.assertEqual(out.count("<details "), len(needs))
        self.assertEqual(out.count(" open>"), len([n for n in needs if n.tone == "bad"]))
        self.assertIn('<details data-k="sonarr" open><summary class="need-h">', out)

    def test_an_activity_line_keeps_its_reason_one_tap_away(self):
        out = web.render_activity(self.STATE, 1060)
        dune = out.split("Recognised Dune.2021")[0].rsplit("<li>", 1)[1]
        self.assertTrue(dune.startswith("<details data-k="))
        self.assertIn('data-cat="import"', dune)
        self.assertIn('<p class="why">It seeds from Torrents/Movies', out)
        self.assertIn('<div class="line" data-cat="import"><time', out)  # an old event has no reason: a plain line

    def test_flowchart_renders_all_nodes_live_counts_and_qbit_warning_path(self):
        keys = web.api_keys({"radarr": KEY}, {"FOUND_SONARR_KEY": KEY})
        state = {
            "last_run": 1000,
            "apps": {"radarr": {"state": "ok"}, "sonarr": {"state": "down", "detail": "Connection refused"},
                     "qbittorrent": {"state": "ok"}, "transmission": {"state": "ok"},
                     "pyload": {"state": "ok"}, "jellyfin": {"state": "no_key"}},
            "torrents": {
                "h1": {"name": "Movie.2024", "status": "movie", "ts": 900, "import": {"app": "Radarr"}},
                "h2": {"name": "Grab.2024", "status": "radarr", "ts": 920},
            },
            "pyload": {"Show.S01": {"app": "Sonarr", "posted": 950}},
            "needs_look": {
                "qbit abc": {"kind": "qbit_unsorted", "name": "Qbit.Film.2024", "source": "qbit", "app": "Radarr",
                             "ts": 960, "path": "Torrents/Qbit.Film.2024"},
            },
            "kept": {"k1": {"name": "Pack", "path": "/downloads/Torrents/Movies/Pack", "ts": 800, "files": ["a.mkv"]}},
            "space": {"Media": 2 * 1024**4, "Torrents": 100 * 1024**3, "Files": 10 * 1024**3},
            "old_files": 3,
            "fixes": [[900, "Put back Transmission"]],
            "indexer_proxy": True,
            "jellyfin_all_downloads": True,
            "events": [[980, "unticked", {"kind": "unticked", "name": "Movie.2024", "files": ["bad.exe"], "count": 1}]],
        }
        flow_html = web.render_flow(state, keys, "phone", 1060)
        self.assertNotIn("flow-list", flow_html)
        self.assertNotIn(KEY, flow_html)
        self.assertIn('<svg id="flow-edges"', flow_html)
        self.assertIn('<aside id="flow-inspector"', flow_html)
        node_ids = re.findall(r'class="fnode[^"]*" data-node="([^"]+)"', flow_html)
        expected_nodes = [
            "jellyseerr", "transmission", "pyload", "qbittorrent",
            "arr_bypass", "untick_classify", "top_downloads", "qbit_check",
            "radarr", "sonarr", "needs_node",
            "torrents_movies", "torrents_tv", "torrents_other", "files_dir",
            "media_movies", "media_tv", "jellyfin",
            "hourly_repair", "recyclarr", "hourly_report",
        ]
        self.assertEqual(node_ids, expected_nodes)
        data = web.flow_data(state, keys, "phone", 1060)
        by_id = {n["id"]: n for n in data["nodes"]}
        self.assertIn("2 tracked", [b["text"] for b in by_id["transmission"]["badges"]])
        self.assertIn("1 unticked", [b["text"] for b in by_id["untick_classify"]["badges"]])
        self.assertIn("1 importing", [b["text"] for b in by_id["radarr"]["badges"]])
        self.assertIn("1 importing", [b["text"] for b in by_id["sonarr"]["badges"]])
        self.assertIn("1 no-category", [b["text"] for b in by_id["qbit_check"]["badges"]])
        self.assertIn("1 loose qBit", [b["text"] for b in by_id["torrents_other"]["badges"]])
        self.assertIn("1 kept", [b["text"] for b in by_id["torrents_movies"]["badges"]])
        self.assertIn("3 aged 90d+", [b["text"] for b in by_id["files_dir"]["badges"]])
        self.assertIn("FlareSolverr proxy", [b["text"] for b in by_id["hourly_repair"]["badges"]])
        # Honest qBittorrent paths: radarr/tv-sonarr join Radarr/Sonarr (solid movie/tv), other stays dashed (other), uncategorized warns to Needs you (gap)
        edges = {(e["from"], e["to"]): e for e in data["edges"]}
        self.assertEqual(edges[("qbit_check", "radarr")]["kind"], "movie")
        self.assertEqual(edges[("qbit_check", "sonarr")]["kind"], "tv")
        self.assertEqual(edges[("qbit_check", "torrents_other")]["kind"], "other")
        self.assertEqual(edges[("qbit_check", "needs_node")]["kind"], "gap")
        qbit_trace = data["traces"]["look:qbit abc"]
        self.assertEqual(qbit_trace["nodes"], ["qbittorrent", "qbit_check", "needs_node"])
        self.assertEqual(qbit_trace["current"], "needs_node")
        self.assertIn("e-qb-needs", qbit_trace["edges"])
        # Needs you renders qbit_unsorted with qBittorrent origin and trace button
        needs_html = web.render_needs(web.needs_you(state, 1060))
        self.assertIn("Unsorted in Torrents/", needs_html)
        self.assertIn("qBittorrent · 1 min ago", needs_html)
        self.assertIn('data-trace="look:qbit abc"', needs_html)

    def test_no_inline_script_or_event_handlers_in_rendered_page(self):
        keys = web.api_keys({"radarr": KEY}, {"FOUND_SONARR_KEY": KEY})
        out = web.page(self.STATE, self.REPORT, keys, {"radarr": KEY}, "phone", 1060, "1.1.0")
        self.assertEqual(out.count("<script"), 1)
        self.assertIn('<script src="app.js" defer></script>', out)
        body = out.split("<body>", 1)[1]
        self.assertNotRegex(body, r"\son[a-z]+\s*=")
        self.assertNotIn(KEY, out)

    def test_flowchart_live_counts_update_for_empty_and_populated_states(self):
        keys = web.api_keys({"radarr": KEY}, {"FOUND_SONARR_KEY": KEY})
        empty = web.flow_data({"last_run": 1000, "apps": {a: {"state": "ok"} for a in web.FLOW_APPS}}, keys, "", 1060)
        empty_nodes = {n["id"]: n for n in empty["nodes"]}
        self.assertEqual([b["text"] for b in empty_nodes["needs_node"]["badges"]], ["0 open"])
        self.assertEqual([b["text"] for b in empty_nodes["radarr"]["badges"]], ["0 importing"])
        self.assertEqual(empty["traces"], {})
        rich = web.flow_data({
            "last_run": 1000,
            "apps": {a: {"state": "ok"} for a in web.FLOW_APPS},
            "torrents": {"t1": {"name": "Show.S01", "status": "tv", "ts": 900, "import": {"app": "Sonarr"}}},
            "pyload": {"Film.2024": {"app": "Radarr", "posted": 950}},
            "space": {"Media": 5 * 1024**4, "Torrents": 10 * 1024**3, "Files": 2 * 1024**3},
            "old_files": 2,
        }, keys, "phone", 1060)
        rich_nodes = {n["id"]: n for n in rich["nodes"]}
        self.assertIn("1 seeding", [b["text"] for b in rich_nodes["torrents_tv"]["badges"]])
        self.assertIn("1 importing", [b["text"] for b in rich_nodes["sonarr"]["badges"]])
        self.assertIn("1 importing", [b["text"] for b in rich_nodes["radarr"]["badges"]])
        self.assertIn("Media 5.0 TB", [b["text"] for b in rich_nodes["media_movies"]["badges"]])
        self.assertIn("2 aged 90d+", [b["text"] for b in rich_nodes["files_dir"]["badges"]])
        self.assertEqual(set(rich["traces"]), {"torrent:t1", "pyload:Film.2024"})

    def test_qbit_unsorted_path_in_needs_now_and_flowchart(self):
        state = {
            "last_run": 1000,
            "apps": {"qbittorrent": {"state": "ok"}},
            "needs_look": {
                "qbit deadbeef": {"kind": "qbit_unsorted", "name": "Movie.2024", "source": "qbit",
                                  "app": "Radarr", "ts": 940, "path": "Torrents/Movie.2024"},
            },
        }
        need, = web.needs_you(state, 1060)
        self.assertEqual(need.kind, "qbit_unsorted")
        self.assertEqual(need.meta, "qBittorrent · 2 min ago")
        self.assertNotIn("never moves qBittorrent", need.why)
        self.assertIn("set its category in qBittorrent to radarr (movies) or tv-sonarr (shows) and the keeper imports it", need.fix)
        now_html = web.render_now(state, 1060)
        self.assertIn("Loose in Torrents/ (qBittorrent)", now_html)
        flow_html = web.render_flow(state, web.api_keys({}, {}), "", 1060)
        self.assertIn("1 no-category", flow_html)
        self.assertIn("1 loose qBit", flow_html)

    def test_qbit_categorized_import_appears_in_now_and_flowchart_traces(self):
        state = {
            "last_run": 1000,
            "apps": {a: {"state": "ok"} for a in web.FLOW_APPS},
            "qbit": {
                "qh1": {"name": "Qbit.Film.2024", "status": "movie", "category": "radarr", "ts": 950,
                        "import": {"app": "Radarr", "command": 2}},
                "qh2": {"name": "Qbit.Show.S01", "status": "done", "category": "tv-sonarr", "ts": 900,
                        "series": "Show"},
            },
            "needs_look": {
                "qbit:qh3": {"kind": "import_failed", "name": "Bad.Qbit.2024", "source": "qbit", "app": "Radarr",
                             "ts": 960, "detail": "Radarr said no"},
            },
        }
        now_html = web.render_now(state, 1060)
        self.assertIn("Qbit.Film.2024", now_html)
        self.assertIn("Radarr importing (qBittorrent)", now_html)
        data = web.flow_data(state, web.api_keys({"radarr": KEY}, {"FOUND_SONARR_KEY": KEY}), "", 1060)
        by_id = {n["id"]: n for n in data["nodes"]}
        self.assertIn("2 tracked", [b["text"] for b in by_id["qbittorrent"]["badges"]])
        self.assertIn("1 importing", [b["text"] for b in by_id["radarr"]["badges"]])
        self.assertEqual(data["traces"]["qbit:qh1"]["nodes"],
                         ["qbittorrent", "qbit_check", "radarr", "media_movies", "jellyfin"])
        self.assertIn("e-qb-rad", data["traces"]["qbit:qh1"]["edges"])
        self.assertEqual(data["traces"]["qbit:qh2"]["nodes"],
                         ["qbittorrent", "qbit_check", "sonarr", "media_tv", "jellyfin"])
        self.assertIn("e-qb-son", data["traces"]["qbit:qh2"]["edges"])
        self.assertEqual(data["traces"]["look:qbit:qh3"]["nodes"],
                         ["qbittorrent", "qbit_check", "radarr", "needs_node"])

    def test_activity_is_grouped_by_day(self):
        now = time.mktime((2026, 12, 15, 12, 0, 0, 0, 0, -1))
        state = {"events": [[now - 60, "a"], [now - 86400, "b"], [now - 3 * 86400, "c"]]}
        out = web.render_activity(state, now)
        days = [line.split("</h3>")[0] for line in out.split('<h3 class="day">')[1:]]
        self.assertEqual(days, ["Today", "Yesterday", "Sat 12 Dec"])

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
        self.assertEqual((status, headers["Location"]), (303, "./?saved=1#settings"))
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


    def get(self, path: str):
        with urllib.request.urlopen(self.url + path) as r:
            return r.headers, r.read().decode()

    def test_live_parts_for_app_js(self):
        web.KEYS_FILE.write_text(json.dumps({"jellyfin": KEY}))
        headers, body = self.get("/live")
        self.assertEqual(headers["Content-Type"], "application/json")
        parts = json.loads(body)
        self.assertEqual(set(parts), set(web.LIVE))
        for part in parts.values():
            self.assertEqual(part["h"], web.digest(part["html"]))
        self.assertNotIn(KEY, body)
        _, page = self.get("/")
        self.assertNotIn(KEY, page)

    def test_the_script_is_the_only_one_the_page_may_run(self):
        headers, body = self.get("/app.js")
        self.assertTrue(headers["Content-Type"].startswith("text/javascript"))
        self.assertIn('fetch("live"', body)
        csp = dict(d.strip().split(" ", 1) for d in headers["Content-Security-Policy"].split(";"))
        self.assertEqual((csp["script-src"], csp["connect-src"], csp["default-src"]), ("'self'", "'self'", "'none'"))
        _, page = self.get("/")
        self.assertIn('<script src="app.js" defer></script>', page)
        self.assertEqual(page.count("<script"), 1)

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
        for step in ("check_apps", "handle_qbit", "watch_qbittorrent"):  # they ask the real apps over the network
            patch = mock.patch.object(keeper, step)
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
        (dict(kind="imported", name="Qbit.2024", titles=["Qbit (2024)"], source="qbit", app="Radarr", by="keeper", count=1),
         "Imported Qbit (2024) from qBittorrent into Media/Movies through Radarr", "qBittorrent keeps seeding"),
        (dict(kind="qbit_mismatch", name="Show.S01", category="radarr", app="Sonarr"),
         "Sent qBittorrent download Show.S01 to Sonarr despite its radarr category", "followed what the files are"),
        (dict(kind="seed_stopped", name="X", days=7), "Stopped seeding X", "7 days"),
        (dict(kind="seed_done", name="X", kept=0), "Removed X from Transmission after seeding", "library copy stays"),
        (dict(kind="seed_done", name="X", kept=2),
         "Removed X from Transmission after seeding, and left its files in Torrents/", "no copy of 2 files"),
        (dict(kind="to_files", name="notes.txt", dest="notes (2).txt", why="other"),
         "Moved notes.txt into Files/ as notes (2).txt", "not a movie or show"),
        (dict(kind="needs_look", need="unmatched", name="X", app="Radarr", detail="has a year but no movie matched"),
         "Could not sort X", "found no match for its name"),
        (dict(kind="need_cleared", name="X", source="torrent", where="Transmission"), "Took X off Needs you",
         "no longer in Transmission"),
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
        (dict(kind="cli", name="X", how="retry"), "Trying X again from the start", "keeper command"),
        (dict(kind="cli", name="X", how="dismiss"), "Took X off Needs you", "keeper command"),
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
        # Also verify the extra source="qbit" and qBittorrent category settings sentence variants
        self.assertEqual(web.sentence([1, "", dict(kind="imported", name="Qbit.2024", titles=["Qbit (2024)"],
                                                   source="qbit", app="Radarr", by="keeper", count=1)])[0],
                         "Imported Qbit (2024) from qBittorrent into Media/Movies through Radarr")
        self.assertEqual(web.sentence([1, "", dict(kind="settings", app="qBittorrent",
                                                   keys=["movie_category", "tv_category"])])[0],
                         "Put back qBittorrent's movie category and TV category")

    def test_an_event_from_before_or_from_another_version_reads_as_its_text(self):
        self.assertEqual(web.sentence([1, "sorted: X - imported by Radarr"]), ("Sorted: X - imported by Radarr", ""))
        self.assertEqual(web.sentence([1, "raw text", {"kind": "imported"}]), ("Raw text", ""))  # facts missing
        self.assertEqual(web.sentence([1, "raw text", {"kind": "a later kind"}]), ("Raw text", ""))

    def test_entries_in_a_shape_it_cannot_read_are_skipped(self):
        self.assertEqual(web.events({"events": [[2, "b", {}], "junk", [None, "x"], [1], [1, "a"]]}),
                         [[2, "b", {}], [1, "a"]])
        self.assertEqual(web.events({"events": None}), [])

    def test_the_words_use_the_keepers_own_limits(self):
        self.assertEqual((web.SEED_RATIO, web.SEED_MINUTES, web.RADARR_GRACE, web.IMPORT_NOTE, web.INTERVAL),
                         (keeper.RATIO, keeper.SEED_MINUTES, keeper.RADARR_GRACE, keeper.IMPORT_NOTE, keeper.INTERVAL))



class AppStates(unittest.TestCase):
    def status(self, app: str, rec: dict | None) -> tuple[str, str]:
        return web.app_status(app, {"apps": {app: rec}} if rec else {})[:2]

    def test_required_and_optional_apps(self):
        cases = [("radarr", {"state": "ok"}, ("Connected", "good")),
                 ("radarr", {"state": "no_key"}, ("Key missing", "bad")),
                 ("sonarr", {"state": "bad_key"}, ("Key refused", "bad")),
                 ("transmission", {"state": "down", "detail": "Connection refused"}, ("Unreachable", "bad")),
                 ("transmission", {"state": "absent"}, ("Not running", "bad")),
                 ("jellyfin", {"state": "no_key"}, ("No key (optional)", "off")),
                 ("jellyfin", {"state": "bad_key"}, ("Key refused", "warn")),
                 ("prowlarr", {"state": "down"}, ("Unreachable", "warn")),
                 ("qbittorrent", {"state": "absent"}, ("Not installed", "off")),
                 ("pyload", None, ("Not checked yet", "off")),
                 ("jellyseerr", {"state": "a later state"}, ("Not checked yet", "off"))]
        for app, rec, want in cases:
            with self.subTest(app=app, rec=rec):
                self.assertEqual(self.status(app, rec), want)
        self.assertEqual(web.app_status("radarr", {"apps": {"radarr": {"state": "down", "detail": "timed out"}}}).detail,
                         "timed out")

    def test_every_app_the_keeper_checks_is_drawn(self):
        with mock.patch.dict(keeper.KEYS, clear=True):
            self.assertEqual(set(keeper.app_checks()), set(web.FLOW_APPS))

    def test_recyclarr_and_the_phone_login(self):
        keys = web.api_keys({}, {"FOUND_RADARR_KEY": KEY})
        self.assertEqual(web.recyclarr_status(keys).tone, "warn")
        self.assertEqual(web.recyclarr_status(web.api_keys({"sonarr": KEY}, {"FOUND_RADARR_KEY": KEY})).tone, "good")
        self.assertEqual(web.phone_status("phone"), web.Status("Login set for phone", "good"))
        self.assertEqual(web.phone_status("").label, "No login yet")  # short enough for a tile
        self.assertIn("refuses everyone", web.phone_status("").detail)


class NeedsYou(unittest.TestCase):
    def needs(self, state: dict, exists=lambda path: True) -> list:
        return web.needs_you(state, 2000, exists)

    def test_nothing_to_do(self):
        self.assertEqual(self.needs({"apps": {app: {"state": "ok"} for app in web.FLOW_APPS}}), [])
        self.assertEqual(self.needs({}), [])

    def test_what_it_could_not_sort_says_why_and_where(self):
        state = {"needs_look": {
            "a": look("unmatched", name="Dune.2021", source="torrent", app="Radarr",
                      detail="has a year but no movie matched"),
            "b": look("import_failed", name="Show.S01", source="loose", app="Sonarr",
                      detail="Sonarr found no importable episodes"),
            "c": look("add_failed", name="Old.1999", source="torrent", app="Radarr", title="Old", code=400),
            "d": look("symlinks", name="Linked", source="loose"),
            "e": look("unmatched", name="Pack", source="torrent", app="Radarr",
                      detail="some files not recognised: x.mkv, y.mkv")}}
        needs = {n.title: n for n in self.needs(state)}
        self.assertEqual(set(needs), {"Dune.2021", "Show.S01", "Old.1999", "Linked", "Pack"})
        self.assertEqual(needs["Dune.2021"].why, "It looks like a movie, but Radarr found no match for its name.")
        self.assertEqual(needs["Dune.2021"].fix, "Pick the title in Radarr > Wanted > Manual Import.")
        self.assertEqual(needs["Dune.2021"].meta, "Torrent · 16 min ago")
        self.assertEqual(needs["Show.S01"].why, "Sonarr could not import it: Sonarr found no importable episodes.")
        self.assertEqual(needs["Show.S01"].fix, "It is in Files/ now. Import it in Sonarr > Wanted > Manual Import.")
        self.assertEqual(needs["Old.1999"].fix, "Add Old in Radarr yourself, then import it in Radarr > Wanted > Manual Import.")
        self.assertIn("symlinks", needs["Linked"].why)
        self.assertEqual(needs["Pack"].why, "Radarr recognised only some of its videos. Not recognised: x.mkv, y.mkv.")

    def test_an_entry_from_before_shows_its_text(self):
        need, = self.needs({"needs_look": {"h": 'torrent "X": has a year but no movie matched'}})
        self.assertEqual(need.title, 'torrent "X": has a year but no movie matched')
        self.assertIn("Manual Import", need.fix)

    def test_files_left_in_torrents_until_the_folder_is_gone(self):
        kept = {"kept": {"h": {"name": "Pack", "path": "/downloads/Torrents/Movies/Pack", "ts": 1000,
                               "files": [f"Pack/sub{i}.srt" for i in range(7)]}}}
        need, = self.needs(kept)
        self.assertEqual(need.title, "Pack")
        self.assertIn("no copy of 7 files", need.why)
        self.assertIn("sub4.srt and 2 more", need.why)
        self.assertIn("Downloads/Torrents/Movies/Pack", need.fix)
        self.assertEqual(self.needs(kept, exists=lambda path: False), [])

    def test_an_app_the_keeper_needs_comes_first(self):
        state = {"apps": {"sonarr": {"state": "down", "detail": "Connection refused"}, "jellyfin": {"state": "no_key"},
                          "prowlarr": {"state": "down"}, "qbittorrent": {"state": "absent"}},
                 "needs_look": {"a": look("symlinks", name="Linked", source="loose")}}
        needs = self.needs(state)
        self.assertEqual([n.title for n in needs], ["Sonarr is unreachable", "Linked"])
        self.assertEqual(needs[0].tone, "bad")
        self.assertIn("Connection refused", needs[0].why)

    def test_a_missing_radarr_key_is_one_thing_and_errors_are_another(self):
        state = {"apps": {"radarr": {"state": "no_key"}, "prowlarr": {"state": "bad_key"}},
                 "problems": {"Radarr API key": "not found", "Tidying Downloads": "OSError: nope",
                              "Seeding limits": "URLError: down"}}
        needs = self.needs(state)
        self.assertEqual([(n.title, n.tone, n.settings) for n in needs],
                         [("Radarr has no API key", "bad", True), ("Prowlarr refused its API key", "warn", True),
                          ("The last run did not finish everything", "warn", False)])
        self.assertEqual(needs[2].why, "Tidying Downloads: OSError: nope; Seeding limits: URLError: down")
        self.assertEqual(self.needs({"problems": {"Radarr API key": "not found"}})[0].title, "Radarr has no API key")

    def test_a_jellyfin_library_on_all_of_downloads(self):
        need, = self.needs({"jellyfin_all_downloads": True})
        self.assertIn("Jellyfin > Dashboard > Libraries", need.fix)


class Overall(unittest.TestCase):
    def test_states(self):
        need = web.Need("X", "why", "fix")
        bad = web.Need("Sonarr is unreachable", "It did not answer.", "fix", "bad")
        self.assertEqual(web.overall({}, [], 100).label, "Starting")
        self.assertEqual(web.overall({"last_run": 100}, [], 100 + 2 * 3600)[:2], ("Last run 2 h ago", "bad"))
        self.assertEqual(web.overall({"last_run": 100}, [], 160), web.Status("All good", "good", "Nothing needs you."))
        self.assertEqual(web.overall({"last_run": 100}, [need], 160)[:2], ("1 thing needs you", "warn"))
        self.assertEqual(web.overall({"last_run": 100}, [need, need], 160)[:2], ("2 things need you", "warn"))
        self.assertEqual(web.overall({"last_run": 100}, [bad], 160), web.Status(bad.title, "bad", bad.why))
        self.assertEqual(web.overall({"last_run": 100}, [bad, need], 160), web.Status(bad.title, "bad", "2 things need you"))


if __name__ == "__main__":
    unittest.main()
