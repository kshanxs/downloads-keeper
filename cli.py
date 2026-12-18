#!/usr/bin/env python3
"""keeper: Downloads Keeper from a shell or an agent. Standard library only.

  keeper status            the overall state, what needs you (with ids), and whether each app answers
  keeper needs             only what needs you, each with why, where to fix it and what this command can do
  keeper events [-n N]     what the keeper did and why, newest first
  keeper show ID           the keeper's raw record behind one entry under Needs you
  keeper report            the hourly Keeper report
  keeper run               run now instead of within the minute, and wait for it
  keeper retry ID          forget what the keeper decided about a torrent or download, so this run starts it over
  keeper dismiss ID        take an entry off Needs you (it comes back if the problem is still there)
  keeper set-key APP       save an API key read from stdin (radarr, sonarr, prowlarr, jellyfin), as Settings does
  keeper mcp               serve all of the above but set-key as MCP tools on stdin and stdout

Add --json to any command for a machine-readable answer. Exit status: 0 done, 1 refused or failed, 2 usage.

Where it runs: in the app's container (`keeper`), or on the host from the data folder, where the app copies this
command on every start, so it always matches the running version. On Umbrel:

  python3 ~/umbrel/app-data/kshan-downloads-keeper/data/cli/keeper status

On the host it reads the data folder it sits in. It reads state.json and never writes it: run, retry and dismiss
are requests the keeper loop carries out within a second (web.REQUESTS), so the loop stays the only writer.
An MCP client on another machine starts it over ssh, for example:

  {"command": "ssh", "args": ["umbrel@umbrel.local", "python3", "~/umbrel/app-data/kshan-downloads-keeper/data/cli/keeper", "mcp"]}
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True  # the data folder holds no __pycache__
HERE = Path(__file__).resolve().parent
ON_HOST = "DATA_DIR" not in os.environ and HERE.name == "cli" and \
    any((HERE.parent / f).exists() for f in ("state.json", "recyclarr", "transmission-remote"))
if ON_HOST:
    os.environ["DATA_DIR"] = str(HERE.parent)  # the copy in the data folder, run on the host
sys.path.insert(0, str(HERE))
import web  # noqa: E402

WAIT = 120  # seconds to wait for the keeper loop to answer a request and finish the run it woke
MCP_WAIT = 50  # under the 60 s an MCP client gives a tool call

# What an agent can do about each kind of entry under Needs you, beyond the fix the page shows the owner.
HINTS = {
    "app_key": "Read the app's API key (Radarr, Sonarr and Prowlarr keep it as <ApiKey> in config.xml in their app "
               "data; Jellyfin under Dashboard > API Keys), then `keeper set-key {app}` with the key on stdin.",
    "app_down": "Start or install {app} on the host. The keeper checks every minute; `keeper run` checks now.",
    "errors": "`keeper run` tries every step again now. If the same step fails, the error names the app to look at.",
    "torrent": "`keeper show {id}` gives the keeper's record. Fix the cause in Radarr or Sonarr (add or match the "
               "title), then `keeper retry {id}` to sort the torrent again, or `keeper dismiss {id}` once it is "
               "sorted by hand.",
    "loose": "`keeper show {id}` gives the keeper's record. Fix the cause in Radarr or Sonarr, then `keeper retry "
             "{id}`; a download already moved into Files/ must go back to the top of Downloads first. Or sort it by "
             "hand and `keeper dismiss {id}`.",
    "qbit": "`keeper show {id}` gives the keeper's record. Fix the cause in Radarr or Sonarr (add or match the "
            "title), then `keeper retry {id}` to import the torrent again, or `keeper dismiss {id}` once it is "
            "sorted by hand.",
    "qbit_unsorted": "Set the torrent's category in qBittorrent to radarr (movies) or tv-sonarr (shows) so the "
                     "keeper imports it, or import it by hand and `keeper dismiss {id}`.",
    "kept": "Its files are in Downloads/{path}. Delete what is not needed (Media has no copy), then "
            "`keeper dismiss {id}`.",
    "still": "Usually nothing: it clears when the import ends. `keeper show {id}` gives when it began.",
    "jellyfin-library": "Point the Jellyfin library at Media/Movies or Media/TV in Jellyfin; it clears on the next "
                        "hourly check.",
}


class Refused(Exception):
    """The keeper said no, or did not answer: exit status 1."""


# ----------------------------------------------------------------------------- reading

def state() -> dict:
    return web.read_json(web.STATE_FILE)


def exists(path: str) -> bool:
    """Whether a folder the keeper recorded (a path in its container, under /downloads) is still there. On the host
    it is looked for in the Downloads folder Umbrel mounts there; when that cannot be found it counts as there, so
    nothing is left out."""
    if not path or not ON_HOST or os.path.lexists(web.CONTAINER_DOWNLOADS):
        return os.path.lexists(path)
    host = web.DATA.parent.parent.parent / "home" / "Downloads"  # <umbrel>/app-data/<app>/data -> <umbrel>/home
    rel = web.short(path)
    if rel == path or not host.is_dir():
        return True
    return os.path.lexists(host / rel)


def needs(st: dict, now: float) -> list:
    return web.needs_you(st, now, exists)


def need_record(st: dict, nid: str) -> tuple[str, str, object]:
    """(kind, key, the keeper's record) for a need id; kind is look, kept or the id itself."""
    kind, _, key = nid.partition(":")
    if kind == "look":
        return kind, key, web._dict(st.get("needs_look")).get(key)
    if kind == "kept":
        return kind, key, web._dict(st.get("kept")).get(key)
    return nid, "", None


def actions(st: dict, n: web.Need) -> tuple[list[str], str]:
    """What this command can do about a need, and a hint for an agent."""
    kind, key, rec = need_record(st, n.key)
    rec = web._dict(rec)
    if kind == "look":
        source = rec.get("source")
        if rec.get("kind") == "still_importing":
            return ["dismiss"], HINTS["still"].format(id=n.key)
        if rec.get("kind") == "error":
            return ["run"], HINTS["errors"]
        if rec.get("kind") == "qbit_unsorted":
            return ["dismiss"], HINTS["qbit_unsorted"].format(id=n.key)
        subject = key.removeprefix("torrent error ").removeprefix("loose error ").removeprefix("qbit error ").removeprefix("qbit:")
        if web.importing(st, source, subject):
            return ["dismiss"], HINTS["still"].format(id=n.key)
        if source in ("torrent", "loose", "qbit"):
            return ["retry", "dismiss"], HINTS[source].format(id=n.key)
        return ["dismiss"], ""
    if kind == "kept":
        return ["dismiss"], HINTS["kept"].format(id=n.key, path=web.short(str(rec.get("path") or "")))
    if kind == "errors":
        return ["run"], HINTS["errors"]
    if kind in web.FLOW_APPS:
        state_ = web._dict(web._dict(st.get("apps")).get(kind)).get("state")
        hint = HINTS["app_key" if state_ in ("no_key", "bad_key") else "app_down"]
        return ["run"], hint.format(app=kind)
    return [], HINTS.get(kind, "")


def status_data(st: dict, now: float) -> dict:
    found = needs(st, now)
    s = web.overall(st, found, now)
    last = st.get("last_run") if isinstance(st.get("last_run"), (int, float)) else None
    apps = {}
    for app in web.FLOW_APPS:
        a = web.app_status(app, st)
        apps[app] = {"name": web.FLOW_APPS[app].name, "status": a.label, "tone": a.tone, "detail": a.detail}
    return {"version": web.version(), "status": s.label, "tone": s.tone, "detail": s.detail,
            "last_run": last, "last_run_ago": web.ago(last, now),
            "needs": [needs_data(st, n) for n in found], "apps": apps,
            "problems": web._dict(st.get("problems")), "data": str(web.DATA)}


def needs_data(st: dict, n: web.Need) -> dict:
    can, hint = actions(st, n)
    return {"id": n.key, "title": n.title, "why": n.why, "fix": n.fix, "tone": n.tone, "meta": n.meta,
            "actions": can, "agent_hint": hint}


def events_data(st: dict, limit: int) -> list[dict]:
    out = []
    for e in web.events(st)[:limit]:
        what, why = web.sentence(e)
        data = e[2] if len(e) > 2 and isinstance(e[2], dict) else {}
        out.append({"time": time.strftime("%Y-%m-%d %H:%M", time.localtime(e[0])), "ts": e[0], "what": what,
                    "why": why, "kind": data.get("kind", ""), "facts": data})
    return out


def show_data(st: dict, nid: str) -> dict:
    kind, key, rec = need_record(st, nid)
    if rec is None:
        raise Refused(f"no entry {nid!r} under Needs you (`keeper needs` lists them)")
    out = {"id": nid, "record": rec}
    if kind == "look":
        subject = key.removeprefix("torrent error ").removeprefix("loose error ").removeprefix("qbit error ").removeprefix("qbit:")
        if subject in web._dict(st.get("torrents")):
            out["torrent"] = st["torrents"][subject]
        if subject in web._dict(st.get("pyload")):
            out["import"] = st["pyload"][subject]
        if subject in web._dict(st.get("qbit")):
            out["qbit"] = st["qbit"][subject]
    return out


def report_text() -> str:
    try:
        return web.REPORT_FILE.read_text()
    except OSError:
        return "No report yet. The keeper writes it every hour.\n"


# ----------------------------------------------------------------------------- asking the keeper loop

def ask(action: str, nid: str = "", timeout: float = WAIT) -> str:
    """Leaves a request for the keeper loop and waits for its answer, then for the run that carried it out to end,
    so what the next command reads already shows it."""
    rid = web.ask(action, nid)
    out = web.REQUESTS / f"{rid}.out"
    end = time.time() + timeout
    while time.time() < end and not out.exists():
        time.sleep(0.25)
    if not out.exists():
        last = state().get("last_run")
        raise Refused(f"the keeper did not answer within {int(timeout)} s (last run {web.ago(last, time.time())}). "
                      "It does it once it is back; check that the app runs.")
    answer = {}
    while not answer:
        try:
            answer = json.loads(out.read_text())
        except ValueError:  # being written
            time.sleep(0.1)
    out.unlink(missing_ok=True)
    if not answer.get("ok"):
        raise Refused(str(answer.get("message")))
    while not answer.get("dry_run") and (state().get("last_run") or 0) <= (answer.get("after") or 0):  # dry: no save
        if time.time() >= end:
            raise Refused(f"{answer.get('message')}, but the run had not ended within {int(timeout)} s: "
                          "`keeper status` shows it once it has")
        time.sleep(0.25)
    return str(answer.get("message"))


def set_key(app: str, key: str) -> str:
    if app not in web.APPS:
        raise Refused(f"no such app {app!r}: one of {', '.join(web.APPS)}")
    if not key.strip():
        raise Refused("no key on stdin")
    keys, _, errors = web.apply_form({app: [key]}, web.saved_keys(), web.login_user())
    if errors:
        raise Refused(errors[0])
    web.atomic_write(web.KEYS_FILE, json.dumps(keys, indent=1) + "\n", 0o600)
    return f"saved the {web.APPS[app]} key; the keeper uses it from its next run (`keeper run` for now)"


# ----------------------------------------------------------------------------- text output

def text_status(d: dict) -> str:
    lines = [f"Downloads Keeper {d['version']}: {d['status']}" + (f" ({d['detail']})" if d["detail"] else ""),
             f"Last run {d['last_run_ago']}", ""]
    lines += text_needs(d["needs"]).splitlines()
    lines += ["", "Apps:"]
    lines += [f"  {a['name']:<14}{a['status']}" + (f" ({a['detail']})" if a["detail"] else "")
              for a in d["apps"].values()]
    return "\n".join(lines)


def text_needs(needs: list[dict]) -> str:
    if not needs:
        return "Nothing needs you."
    lines = []
    for n in needs:
        lines += [f"[{n['tone']}] {n['title']}" + (f"  ({n['meta']})" if n["meta"] else ""), f"  id:   {n['id']}"]
        lines += [f"  why:  {n['why']}"] if n["why"] else []
        lines += [f"  fix:  {n['fix']}"]
        can = [f"keeper {a}" if a == "run" else f"keeper {a} {shlex.quote(n['id'])}" for a in n["actions"]]
        lines += [f"  can:  {', '.join(can)}"] if can else []
        lines += [f"  hint: {n['agent_hint']}"] if n["agent_hint"] else []
    return "\n".join(lines)


def text_events(events: list[dict]) -> str:
    return "\n".join(f"{e['time']}  {e['what']}" + (f"\n                  {e['why']}" if e["why"] else "")
                     for e in events) or "Nothing yet."


# ----------------------------------------------------------------------------- commands

def run_command(cmd: str, args: dict) -> object:
    """One command as data. Shared by the shell and MCP."""
    now = time.time()
    if cmd == "status":
        return status_data(state(), now)
    if cmd == "needs":
        st = state()
        return [needs_data(st, n) for n in needs(st, now)]
    if cmd == "events":
        return events_data(state(), max(1, min(int(args.get("limit") or 20), 200)))
    if cmd == "show":
        return show_data(state(), str(args.get("id") or ""))
    if cmd == "report":
        return report_text()
    if cmd in ("run", "retry", "dismiss"):
        nid = str(args.get("id") or "")
        if cmd != "run" and not nid:
            raise Refused(f"{cmd} needs the id of an entry under Needs you (`keeper needs` lists them)")
        return {"ok": True, "message": ask(cmd, nid, float(args.get("timeout") or WAIT))}
    raise Refused(f"unknown command {cmd!r}")


def as_text(cmd: str, out) -> str:
    if cmd == "status":
        return text_status(out)
    if cmd == "needs":
        return text_needs(out)
    if cmd == "events":
        return text_events(out)
    if cmd == "report":
        return out.rstrip("\n")
    if isinstance(out, dict) and "message" in out:
        return out["message"]
    return json.dumps(out, indent=1)


# ----------------------------------------------------------------------------- MCP

ID = {"type": "object", "properties": {"id": {"type": "string", "description": "The entry's id from keeper_needs."}},
      "required": ["id"]}
NONE = {"type": "object", "properties": {}}
TOOLS = {  # MCP tool -> (command, description, input schema)
    "keeper_status": ("status", "Downloads Keeper's overall state, every entry under Needs you (with id, why, fix, "
                      "the actions allowed and a hint for an agent) and whether each app answers.", NONE),
    "keeper_needs": ("needs", "Only the entries under Needs you, as in keeper_status.", NONE),
    "keeper_events": ("events", "What the keeper did and why, newest first.",
                      {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200}}}),
    "keeper_show": ("show", "The keeper's raw record behind one entry under Needs you, with its torrent or import.",
                    ID),
    "keeper_report": ("report", "The hourly Keeper report as Markdown.", NONE),
    "keeper_run": ("run", "Run the keeper now and wait for the run to end.", NONE),
    "keeper_retry": ("retry", "Forget what the keeper decided about a torrent or pyLoad download under Needs you, so "
                     "this run sorts it again from the start. Use after fixing the cause in Radarr or Sonarr.", ID),
    "keeper_dismiss": ("dismiss", "Take an entry off Needs you once it is sorted by hand. It comes back if the problem "
                       "is still there. Files are never touched.", ID),
}


def mcp(stdin=sys.stdin, stdout=sys.stdout) -> None:
    """A minimal MCP server over stdio: one JSON-RPC message per line."""
    def send(msg: dict) -> None:
        stdout.write(json.dumps(msg) + "\n")
        stdout.flush()

    for line in stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue  # a notification, such as notifications/initialized
        method, mid = msg.get("method"), msg["id"]
        params = {} if msg.get("params") is None else msg["params"]
        if not isinstance(params, dict):
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}})
            continue
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "downloads-keeper", "version": web.version()},
                      "instructions": "Downloads Keeper sorts an Umbrel Downloads folder for Radarr, Sonarr and "
                                      "Jellyfin. Start with keeper_status; each entry under Needs you lists the "
                                      "actions allowed and an agent_hint."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": desc, "inputSchema": schema}
                                for name, (_, desc, schema) in TOOLS.items()]}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOLS:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name!r}"}})
                continue
            args = {} if params.get("arguments") is None else params["arguments"]
            if not isinstance(args, dict):
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "arguments must be an object"}})
                continue
            try:
                out, error = run_command(TOOLS[name][0], {"timeout": MCP_WAIT, **args}), False
            except Refused as e:
                out, error = str(e), True
            except (OSError, ValueError, TypeError) as e:
                out, error = f"{type(e).__name__}: {e}", True
            text = out if isinstance(out, str) else json.dumps(out, indent=1)
            result = {"content": [{"type": "text", "text": text}], "isError": error}
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method!r}"}})
            continue
        send({"jsonrpc": "2.0", "id": mid, "result": result})


# ----------------------------------------------------------------------------- shell

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="keeper", description="Downloads Keeper from a shell or an agent.",
                                epilog="Ids come from `keeper needs`. See the top of cli.py for where it runs.")
    common = argparse.ArgumentParser(add_help=False)  # --json before or after the command
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="a machine-readable answer")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="a machine-readable answer")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def cmd(name: str, help_: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=help_, parents=[common])

    for name, help_ in (("status", "overall state, what needs you, the apps"), ("needs", "what needs you"),
                        ("report", "the hourly report"), ("mcp", "serve the commands as MCP tools on stdio")):
        cmd(name, help_)
    cmd("events", "what it did and why").add_argument("-n", "--limit", type=int, default=20)
    cmd("show", "the raw record behind an entry").add_argument("id")
    cmd("run", "run now and wait").add_argument("--timeout", type=float, default=WAIT)
    for name, help_ in (("retry", "sort a torrent or download again from the start"),
                        ("dismiss", "take an entry off Needs you")):
        sp = cmd(name, help_)
        sp.add_argument("id")
        sp.add_argument("--timeout", type=float, default=WAIT)
    cmd("set-key", "save an API key read from stdin").add_argument("app", choices=list(web.APPS))
    a = p.parse_args(argv)
    as_json = getattr(a, "json", False)
    if a.cmd == "mcp":
        mcp()
        return 0
    try:
        if a.cmd == "set-key":
            out = {"ok": True, "message": set_key(a.app, sys.stdin.readline().strip())}
        else:
            out = run_command(a.cmd, vars(a))
    except Refused as e:
        print(json.dumps({"ok": False, "message": str(e)}) if as_json else f"keeper: {e}",
              file=sys.stdout if as_json else sys.stderr)
        return 1
    print(json.dumps(out, indent=1) if as_json else as_text(a.cmd, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
