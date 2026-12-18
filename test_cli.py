"""Tests for the keeper command (cli.py) and the requests it leaves for the keeper loop: python3 -m unittest -v"""

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="keeper-test-")  # never the real data folder
import cli  # noqa: E402
import keeper  # noqa: E402
import web  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"
NOW = time.time()
STATE = {
    "last_run": NOW - 30,
    "apps": {"radarr": {"state": "ok"}, "sonarr": {"state": "no_key", "detail": "HTTP 401"},
             "transmission": {"state": "ok"}},
    "needs_look": {
        "4f1c": {"text": "", "kind": "unmatched", "ts": NOW - 60, "name": "Wild.2024", "source": "torrent",
                 "app": "Radarr", "detail": "has a year but no movie matched"},
        "Show.S01": {"text": "", "kind": "import_failed", "ts": NOW - 90, "name": "Show.S01", "source": "loose",
                     "app": "Sonarr", "detail": "no episodes", "path": "Files/Show.S01"},
        "Film.2020": {"text": "", "kind": "import_failed", "ts": NOW - 95, "name": "Film.2020", "source": "loose",
                      "app": "Radarr", "detail": "no movie", "left": "Downloads"},
    },
    "torrents": {"4f1c": {"name": "Wild.2024", "status": "look", "tries": 1}},
    "pyload": {"Film.2020": {"app": "Radarr", "failed": "no movie"}},
    "kept": {"9a2e": {"name": "Dune", "path": str(web.DATA / "Torrents" / "Movies" / "Dune"), "ts": NOW - 99,
                      "files": ["Dune/Sample.mkv"]}},
    "problems": {"Tidying Downloads": "OSError: busy"},
    "events": [[NOW - 10, "movie torrent: Wild.2024 -> X", {"kind": "movie_added", "name": "Wild.2024",
                                                            "titles": ["X (2024)"]}]],
}


class DataDir(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(web.DATA, ignore_errors=True)
        web.setup()
        web.STATE_FILE.write_text(json.dumps(STATE))
        Path(STATE["kept"]["9a2e"]["path"]).mkdir(parents=True)  # left in Torrents after seeding

    def loop_once(self) -> dict:
        """What the keeper loop does with the waiting requests, and the state it saves."""
        st = keeper.State(web.STATE_FILE)
        keeper.apply_requests(st)
        st.data["last_run"] = time.time()
        st.save()
        return st.data


class Requests(DataDir):
    def answer(self, rid: str) -> dict:
        return json.loads((web.REQUESTS / f"{rid}.out").read_text())

    def test_dismiss_takes_an_entry_off_and_says_so(self):
        rid = web.ask("dismiss", "look:4f1c")
        data = self.loop_once()
        self.assertNotIn("4f1c", data["needs_look"])
        self.assertIn("4f1c", data["torrents"])  # what the keeper decided stays: it is sorted by hand
        self.assertTrue(self.answer(rid)["ok"])
        self.assertEqual(web.sentence(data["events"][0])[0], "Took Wild.2024 off Needs you")
        self.assertEqual(list(web.REQUESTS.glob("*.json")), [])

    def test_retry_forgets_the_torrent_so_this_run_sorts_it_again(self):
        rid = web.ask("retry", "look:4f1c")
        data = self.loop_once()
        self.assertNotIn("4f1c", data["torrents"])
        self.assertNotIn("4f1c", data["needs_look"])
        self.assertIn("sorts the torrent again", self.answer(rid)["message"])

    def test_a_download_is_retried_only_from_the_top_of_downloads(self):
        downloads = Path(tempfile.mkdtemp(prefix="keeper-downloads-"))
        self.addCleanup(shutil.rmtree, downloads, True)
        (downloads / "Film.2020").mkdir()  # its import failed, so it stayed in Downloads
        with mock.patch.object(keeper, "DOWNLOADS", downloads):
            moved, stayed = web.ask("retry", "look:Show.S01"), web.ask("retry", "look:Film.2020")
            data = self.loop_once()
        self.assertFalse(self.answer(moved)["ok"])
        self.assertIn("left in Files/Show.S01): move it back there first", self.answer(moved)["message"])
        self.assertIn("Show.S01", data["needs_look"])  # still listed until it is back
        self.assertIn("imports it again", self.answer(stayed)["message"])
        self.assertNotIn("Film.2020", data["pyload"])  # its failed import is forgotten, so tidy starts a new one

    def test_what_the_keeper_already_tries_every_run_is_not_retried(self):
        st = json.loads(web.STATE_FILE.read_text())
        st["needs_look"]["torrent error 4f1c"] = {"kind": "error", "name": "Wild.2024", "source": "torrent"}
        st["torrents"]["4f1c"]["import"] = {"command": 7}  # an import still followed
        web.STATE_FILE.write_text(json.dumps(st))
        rid = web.ask("retry", "look:torrent error 4f1c")
        data = self.loop_once()
        self.assertIn("keeper run", self.answer(rid)["message"])
        self.assertEqual(data["torrents"]["4f1c"]["import"], {"command": 7})
        self.assertEqual(cli.actions(data, next(n for n in web.needs_you(data, NOW) if n.key == "look:torrent error 4f1c"))[0],
                         ["run"])

    def test_files_left_after_seeding_can_be_dismissed_but_not_retried(self):
        retry, dismiss = web.ask("retry", "kept:9a2e"), web.ask("dismiss", "kept:9a2e")
        data = self.loop_once()
        self.assertFalse(self.answer(retry)["ok"])
        self.assertTrue(self.answer(dismiss)["ok"])
        self.assertNotIn("9a2e", data["kept"])

    def test_what_it_cannot_do_is_refused_with_why(self):
        unknown, app, bad = web.ask("dismiss", "look:nope"), web.ask("retry", "sonarr"), web.ask("explode", "")
        jellyfin = web.ask("dismiss", "jellyfin-library")
        (web.REQUESTS / "garbled.json").write_text("{")
        (web.REQUESTS / "a folder.json").mkdir()  # skipped, never stops the others
        data = self.loop_once()
        self.assertIn("keeper needs", self.answer(unknown)["message"])
        self.assertIn("keeper run", self.answer(app)["message"])
        self.assertIn("keeper run", self.answer(jellyfin)["message"])
        self.assertFalse(self.answer(bad)["ok"])
        self.assertIn("unreadable", self.answer("garbled")["message"])
        self.assertEqual(len(data["needs_look"]), 3)
        self.assertFalse(keeper.request_waiting())  # the folder left behind does not keep waking the loop

    def test_a_dry_run_changes_nothing_and_answers_at_once(self):
        with mock.patch.object(keeper, "DRY_RUN", True):
            dismiss, run = web.ask("dismiss", "look:4f1c"), web.ask("run")
            self.loop_once()
        self.assertIn("dry run", self.answer(dismiss)["message"])
        self.assertTrue(self.answer(run)["dry_run"])  # the command does not wait for a save that never comes

    def test_a_torrent_being_imported_is_not_retried(self):
        st = json.loads(web.STATE_FILE.read_text())
        st["torrents"]["4f1c"]["import"] = {"command": 7}
        web.STATE_FILE.write_text(json.dumps(st))
        rid = web.ask("retry", "look:4f1c")
        data = self.loop_once()
        self.assertIn("importing it right now", self.answer(rid)["message"])
        self.assertEqual(data["torrents"]["4f1c"]["import"], {"command": 7})
        self.assertEqual(cli.actions(data, next(n for n in web.needs_you(data, NOW) if n.key == "look:4f1c"))[0],
                         ["dismiss"])

    def test_a_download_being_imported_is_not_retried(self):
        downloads = Path(tempfile.mkdtemp(prefix="keeper-downloads-"))
        self.addCleanup(shutil.rmtree, downloads, True)
        (downloads / "Film.2020").mkdir()  # moved back, and the keeper started a new import before the retry
        st = json.loads(web.STATE_FILE.read_text())
        st["pyload"]["Film.2020"] = {"app": "Radarr", "command": 9, "posted": NOW}
        web.STATE_FILE.write_text(json.dumps(st))
        with mock.patch.object(keeper, "DOWNLOADS", downloads):
            rid = web.ask("retry", "look:Film.2020")
            data = self.loop_once()
        self.assertIn("importing it right now", self.answer(rid)["message"])
        self.assertEqual(data["pyload"]["Film.2020"]["command"], 9)
        self.assertEqual(cli.actions(data, next(n for n in web.needs_you(data, NOW) if n.key == "look:Film.2020"))[0],
                         ["dismiss"])

    def test_answers_nobody_read_go_after_a_day(self):
        old = web.REQUESTS / "old.out"
        web.REQUESTS.mkdir(exist_ok=True)
        old.write_text("{}")
        os.utime(old, (NOW - 2 * 86400, NOW - 2 * 86400))
        self.loop_once()
        self.assertFalse(old.exists())

    def test_the_loop_wakes_for_a_request(self):
        slept = []
        with mock.patch.object(keeper.time, "sleep", side_effect=lambda s: slept.append(s) or web.ask("run")):
            keeper.wait(60)
        self.assertEqual(len(slept), 1)

    def test_a_request_runs_first_in_a_tick(self):
        with mock.patch.dict(keeper.KEYS, clear=True), mock.patch.object(web, "api_keys", return_value={
                app: ("", "") for app in web.APPS}), mock.patch.object(keeper, "check_apps"), \
                mock.patch.object(keeper, "prune_needs"):
            web.ask("dismiss", "look:4f1c")
            st = keeper.State(web.STATE_FILE)
            keeper.tick(st)
        self.assertNotIn("4f1c", st.data["needs_look"])


class Command(DataDir):
    def run_loop(self):
        """A keeper loop in a thread, answering requests as the real one does."""
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                if keeper.request_waiting():
                    self.loop_once()
                time.sleep(0.05)
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        self.addCleanup(lambda: (stop.set(), t.join()))

    def test_needs_carry_ids_actions_and_hints(self):
        needs = {n["id"]: n for n in cli.run_command("needs", {})}
        self.assertEqual(set(needs), {"sonarr", "errors", "look:4f1c", "look:Show.S01", "look:Film.2020", "kept:9a2e"})
        self.assertEqual(needs["look:4f1c"]["actions"], ["retry", "dismiss"])
        self.assertIn("keeper retry look:4f1c", needs["look:4f1c"]["agent_hint"])
        self.assertIn("keeper set-key sonarr", needs["sonarr"]["agent_hint"])
        self.assertEqual(needs["errors"]["actions"], ["run"])
        self.assertIn("Movies/Dune. Delete what is not needed", needs["kept:9a2e"]["agent_hint"])
        self.assertEqual(needs["sonarr"]["fix"], "Paste it under Settings. Sonarr shows it in Settings > General.")

    def test_status_text_lists_ids_a_shell_can_paste(self):
        out = cli.as_text("status", cli.run_command("status", {}))
        self.assertIn("id:   look:Show.S01", out)
        self.assertIn("can:  keeper retry look:Show.S01, keeper dismiss look:Show.S01", out)
        self.assertIn("Sonarr        Key missing", out)

    def test_dismiss_waits_for_the_loop_and_reports_its_answer(self):
        self.run_loop()
        out = cli.run_command("dismiss", {"id": "look:4f1c", "timeout": 10})
        self.assertIn("dismissed Wild.2024", out["message"])
        self.assertNotIn("4f1c", web.read_json(web.STATE_FILE)["needs_look"])
        with self.assertRaises(cli.Refused):
            cli.run_command("dismiss", {"id": "look:4f1c", "timeout": 10})  # it is gone now

    def test_it_waits_for_the_run_that_carried_out_the_request(self):
        def answer_but_never_finish():  # the run is still going: last_run is not newer than "after"
            while not list(web.REQUESTS.glob("*.json")):
                time.sleep(0.02)
            req = next(web.REQUESTS.glob("*.json"))
            (web.REQUESTS / f"{req.stem}.out").write_text(json.dumps({"ok": True, "message": "ran", "after": NOW}))
        threading.Thread(target=answer_but_never_finish, daemon=True).start()
        with self.assertRaises(cli.Refused) as e:
            cli.run_command("run", {"timeout": 1})
        self.assertIn("the run had not ended", str(e.exception))

    def test_a_keeper_that_does_not_answer_is_reported(self):
        with self.assertRaises(cli.Refused) as e:
            cli.run_command("run", {"timeout": 0.3})
        self.assertIn("did not answer", str(e.exception))

    def test_show_gives_the_record_and_its_torrent(self):
        out = cli.run_command("show", {"id": "look:4f1c"})
        self.assertEqual(out["torrent"]["status"], "look")
        self.assertEqual(cli.run_command("show", {"id": "look:Film.2020"})["import"]["failed"], "no movie")

    def test_qbit_categorized_need_can_be_retried_and_shown(self):
        st = json.loads(web.STATE_FILE.read_text())
        st["needs_look"]["qbit:qh1"] = {"text": "", "kind": "import_failed", "ts": NOW - 30, "name": "Qbit.2024",
                                       "source": "qbit", "app": "Radarr", "detail": "Radarr said no"}
        st["qbit"] = {"qh1": {"name": "Qbit.2024", "status": "look", "tries": 1}}
        web.STATE_FILE.write_text(json.dumps(st))
        needs = {n["id"]: n for n in cli.run_command("needs", {})}
        self.assertEqual(needs["look:qbit:qh1"]["actions"], ["retry", "dismiss"])
        self.assertEqual(cli.run_command("show", {"id": "look:qbit:qh1"})["qbit"]["status"], "look")
        self.run_loop()
        out = cli.run_command("retry", {"id": "look:qbit:qh1", "timeout": 10})
        self.assertTrue(out["ok"])
        after = web.read_json(web.STATE_FILE)
        self.assertNotIn("qh1", after["qbit"])
        self.assertNotIn("qbit:qh1", after["needs_look"])

    def test_set_key_saves_like_settings_and_refuses_a_bad_key(self):
        self.assertIn("saved the Sonarr key", cli.set_key("sonarr", KEY))
        self.assertEqual(json.loads(web.KEYS_FILE.read_text())["sonarr"], KEY)
        self.assertEqual(stat.S_IMODE(web.KEYS_FILE.stat().st_mode), 0o600)
        with self.assertRaises(cli.Refused):
            cli.set_key("sonarr", "short")
        with mock.patch.object(sys, "stdin", io.StringIO("")), mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(cli.main(["set-key", "radarr"]), 1)  # nothing on stdin is not "saved"

    def test_exit_status_and_json_after_the_command(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            self.assertEqual(cli.main(["show", "look:nope", "--json"]), 1)
            self.assertEqual(cli.main(["events", "--json", "-n", "1"]), 0)
        first, second = out.getvalue().split("\n", 1)
        self.assertFalse(json.loads(first)["ok"])
        self.assertEqual(json.loads(second)[0]["what"], "Recognised Wild.2024 as X (2024) and handed it to Radarr")

    def test_the_copy_in_the_data_folder_runs_on_the_host(self):
        keeper.install_cli()
        self.assertEqual(stat.S_IMODE((web.CLI_DIR / "keeper").stat().st_mode), 0o755)
        env = {k: v for k, v in os.environ.items() if k != "DATA_DIR"}  # the host knows no DATA_DIR
        out = subprocess.run([sys.executable, str(web.CLI_DIR / "keeper"), "status", "--json"], env=env,
                             capture_output=True, text=True, check=True, cwd=tempfile.gettempdir())
        data = json.loads(out.stdout)
        self.assertEqual(data["data"], str(web.DATA))
        self.assertEqual(data["version"], web.version())
        self.assertFalse((web.CLI_DIR / "__pycache__").exists())

    def test_on_the_host_it_finds_its_data_and_the_downloads_umbrel_mounts(self):
        umbrel = Path(tempfile.mkdtemp(prefix="keeper-umbrel-"))
        self.addCleanup(shutil.rmtree, umbrel, True)
        data, dune = umbrel / "app-data" / "kshan-downloads-keeper" / "data", umbrel / "home" / "Downloads" / "Dune"
        shutil.copytree(web.DATA, data, ignore=shutil.ignore_patterns("state.json"))  # not run yet
        keeper.install_cli()
        shutil.copytree(web.CLI_DIR, data / "cli", dirs_exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k != "DATA_DIR"}

        def status():
            return json.loads(subprocess.run([sys.executable, str(data / "cli" / "keeper"), "--json", "status"],
                                             env=env, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(status()["data"], str(data))  # found without a state.json yet
        st = dict(STATE, kept={"9a2e": {"name": "Dune", "path": "/downloads/Dune", "ts": NOW, "files": ["x"]}})
        (data / "state.json").write_text(json.dumps(st))
        if os.path.lexists("/downloads"):
            self.skipTest("this machine has a /downloads")
        dune.mkdir(parents=True)
        self.assertIn("kept:9a2e", [n["id"] for n in status()["needs"]])  # the container's path, on the host
        dune.rmdir()
        self.assertNotIn("kept:9a2e", [n["id"] for n in status()["needs"]])


class MCP(DataDir):
    def talk(self, *messages) -> list[dict]:
        out = io.StringIO()
        cli.mcp(io.StringIO("".join(json.dumps(m) + "\n" for m in messages) + "\n\nnot json\n"), out)  # blank: none
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_tools_over_stdio(self):
        init, tools, status, refused, unknown, bad, unhashable, parse = self.talk(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "keeper_status"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "keeper_show", "arguments": {"id": "look:nope"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "keeper_set_key"}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": []},  # falsy, still not an object
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": []}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertEqual(names, set(cli.TOOLS))
        self.assertNotIn("keeper_set_key", names)  # a key never travels as a tool argument
        body = json.loads(status["result"]["content"][0]["text"])
        self.assertEqual(body["status"], "Sonarr has no API key")
        self.assertTrue(refused["result"]["isError"])
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertEqual(bad["error"]["code"], -32602)
        self.assertEqual(unhashable["error"]["code"], -32602)
        self.assertEqual(parse["error"]["code"], -32700)


if __name__ == "__main__":
    unittest.main()
