"""Downloads keeper's own page: what it does, how the apps connect and whether each answers, what needs the
owner, what it did and why, and settings. Standard library only; app.js (served here) refreshes the live parts.

On Umbrel the app proxy puts this page behind the Umbrel login. Files in DATA_DIR (the app's data folder):

  state.json                    written by the keeper loop; read here for the status
  report.md                     the Keeper report shown here (Downloads gets a copy, never read back)
  api-keys.json                 keys saved on this page (only what Umbrel could not find)
  transmission-remote/htpasswd  the login for Transmission on port 9092 (nginx reads it on every request)
  recyclarr/recyclarr.yml       Recyclarr's config: the default once, then yours to edit
  recyclarr/secrets.yml         the Radarr and Sonarr keys for that config, kept current by the keeper

  requests/                     what the `keeper` command (cli.py) asks the loop to do, and its answers
  cli/                          that command, copied here on every start so the host can run it (see cli.py)

The page writes only api-keys.json and the htpasswd file, the `keeper` command only requests/ (and api-keys.json
with `keeper set-key`); the keeper loop writes the rest.
"""

from __future__ import annotations

import datetime
import hashlib
import html
import itertools
import json
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

ENV = os.environ.get
DATA = Path(ENV("DATA_DIR", "/data"))
PORT = int(ENV("PORT", "9097"))
STATE_FILE = DATA / "state.json"
REPORT_FILE = DATA / "report.md"
KEYS_FILE = DATA / "api-keys.json"
HTPASSWD = DATA / "transmission-remote" / "htpasswd"
RECYCLARR = DATA / "recyclarr"
DEFAULT_RECYCLARR = Path(__file__).with_name("recyclarr.yml")
VERSION_FILE = Path(__file__).with_name("VERSION")
REQUESTS = DATA / "requests"  # <id>.json from cli.py, <id>.out back from the loop (keeper.apply_requests)
CLI_DIR = DATA / "cli"
CONTAINER_DOWNLOADS = "/downloads"  # where the app's compose file mounts Downloads, as recorded paths begin

APPS = {"radarr": "Radarr", "sonarr": "Sonarr", "prowlarr": "Prowlarr", "jellyfin": "Jellyfin"}
OPTIONAL = {"prowlarr", "jellyfin"}  # only for the hourly checks: an indexer proxy, a library on all of Downloads
KEY_RE = re.compile(r"^[A-Za-z0-9]{16,128}$")
USER_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
MIN_PASSWORD = 8  # bytes, like MAX_PASSWORD
MAX_PASSWORD = 256  # bytes: hashing costs the length squared, and nginx's musl crypt refuses longer keys


# ----------------------------------------------------------------------------- files

def atomic_write(path: Path, text: str, mode: int) -> None:
    """Replace `path` in one step, so readers (nginx, Recyclarr) never see half a file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def setup() -> None:
    """Folders and files the other containers mount. An empty htpasswd makes port 9092 refuse everyone
    until a login is set on this page."""
    for d in (DATA, HTPASSWD.parent, RECYCLARR):
        d.mkdir(parents=True, exist_ok=True)
    if not HTPASSWD.exists():
        atomic_write(HTPASSWD, "", 0o644)
    if not (RECYCLARR / "recyclarr.yml").exists():
        atomic_write(RECYCLARR / "recyclarr.yml", DEFAULT_RECYCLARR.read_text(), 0o644)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def saved_keys() -> dict[str, str]:
    return {app: key for app, key in read_json(KEYS_FILE).items() if app in APPS and isinstance(key, str) and key}


def api_keys(saved: dict[str, str] | None = None, env=os.environ) -> dict[str, tuple[str, str]]:
    """app -> (key, where it came from), or ("", "") when there is none. A key saved on this page wins over
    the RADARR_KEY-style environment variables, which win over the key Umbrel read from the app's own
    config.xml when this app started (FOUND_RADARR_KEY, set through exports.sh)."""
    saved = saved_keys() if saved is None else saved
    out = {}
    for app, name in APPS.items():
        up = app.upper()
        sources = [(saved.get(app, ""), "saved here"), (env.get(f"{up}_KEY", ""), "environment variable"),
                   (env.get(f"FOUND_{up}_KEY", ""), f"found in {name}'s settings")]
        out[app] = next(((key, source) for key, source in sources if key), ("", ""))
    return out


def write_recyclarr_secrets(keys: dict[str, str]) -> None:
    """secrets.yml for recyclarr.yml's `!secret radarr_api_key` and `!secret sonarr_api_key`."""
    text = "".join(f"{app}_api_key: {json.dumps(keys.get(app, ''))}\n" for app in ("radarr", "sonarr"))
    path = RECYCLARR / "secrets.yml"
    try:
        if path.read_text() == text:
            return
    except OSError:
        pass
    atomic_write(path, text, 0o600)


# ----------------------------------------------------------------------------- transmission-remote login

CRYPT64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
CRYPT_ORDER = [(0, 10, 20), (21, 1, 11), (12, 22, 2), (3, 13, 23), (24, 4, 14), (15, 25, 5), (6, 16, 26),
               (27, 7, 17), (18, 28, 8), (9, 19, 29)]  # byte order of the hash text, from the SHA-crypt spec


def sha256_crypt(password: str, salt: str | None = None) -> str:
    """'$5$salt$hash': SHA-256 crypt (5000 rounds), the format `openssl passwd -5` writes and nginx accepts."""
    salt = (salt if salt is not None else "".join(secrets.choice(CRYPT64) for _ in range(16)))[:16]
    p, s = password.encode(), salt.encode()
    if len(p) > MAX_PASSWORD:
        raise ValueError(f"password longer than {MAX_PASSWORD} bytes")
    b = hashlib.sha256(p + s + p).digest()
    a = hashlib.sha256(p + s)
    n = len(p)
    while n > 32:
        a.update(b)
        n -= 32
    a.update(b[:n])
    n = len(p)
    while n:
        a.update(b if n & 1 else p)
        n >>= 1
    c = a.digest()
    pb = (hashlib.sha256(p * len(p)).digest() * (len(p) // 32 + 1))[:len(p)]
    sb = (hashlib.sha256(s * (16 + c[0])).digest() * (len(s) // 32 + 1))[:len(s)]
    for r in range(5000):
        h = hashlib.sha256(pb if r & 1 else c)
        if r % 3:
            h.update(sb)
        if r % 7:
            h.update(pb)
        h.update(c if r & 1 else pb)
        c = h.digest()
    words = [(c[x] << 16 | c[y] << 8 | c[z], 4) for x, y, z in CRYPT_ORDER] + [(c[31] << 8 | c[30], 3)]
    out = "".join(CRYPT64[(w >> (6 * k)) & 63] for w, count in words for k in range(count))
    return f"$5${salt}${out}"


def login_user() -> str:
    try:
        first = HTPASSWD.read_text().split("\n", 1)[0]
    except OSError:
        return ""
    return first.split(":", 1)[0] if ":" in first else ""


def set_login(user: str, password: str) -> None:
    atomic_write(HTPASSWD, f"{user}:{sha256_crypt(password)}\n", 0o644)  # nginx's worker user reads it


def importing(state: dict, source: str, subject: str) -> bool:
    """Whether Radarr or Sonarr is importing this torrent (its record holds the import) or pyLoad download (its
    import is followed and has not failed) right now: retrying it then would ask for a second import."""
    if source == "torrent":
        return bool(_dict(_dict(state.get("torrents")).get(subject)).get("import"))
    job = _dict(state.get("pyload")).get(subject)
    return source == "loose" and isinstance(job, dict) and bool(job) and "failed" not in job


def ask(action: str, need: str = "") -> str:
    """Leaves a request for the keeper loop, the only writer of state.json, and returns its id. The loop does it
    within a second and writes REQUESTS/<id>.out (keeper.apply_requests)."""
    REQUESTS.mkdir(parents=True, exist_ok=True)
    rid = f"{time.time_ns()}-{secrets.token_hex(4)}"
    atomic_write(REQUESTS / f"{rid}.json", json.dumps({"action": action, "id": need}), 0o600)
    return rid


# ----------------------------------------------------------------------------- settings form

def apply_form(form: dict[str, list[str]], saved: dict[str, str], current_user: str
               ) -> tuple[dict[str, str], tuple[str, str] | None, list[str]]:
    """The keys to save, a new (user, password) login or None, and what was wrong with the form."""
    def field(name: str) -> str:
        return (form.get(name) or [""])[0].strip()

    keys, errors = dict(saved), []
    for app in form.get("forget", []):
        keys.pop(app, None)
    for app, name in APPS.items():
        value = field(app)
        if not value:
            continue
        if KEY_RE.match(value):
            keys[app] = value
        else:
            errors.append(f"The {name} API key should be 16 to 128 letters and digits.")
    user, password = field("remote_user"), (form.get("remote_password") or [""])[0]
    login = None
    if password:
        if not USER_RE.match(user):
            errors.append("The Transmission username can use letters, digits and . _ @ - (up to 64).")
        elif not MIN_PASSWORD <= len(password.encode()) <= MAX_PASSWORD or "\n" in password or "\0" in password:
            errors.append(f"The Transmission password needs {MIN_PASSWORD} to {MAX_PASSWORD} bytes "
                          "(a letter or digit is one byte, an accented letter or emoji 2 to 4).")
        else:
            login = (user, password)
    elif user and user != current_user:
        errors.append("Enter a password to change the Transmission login.")
    return keys, login, errors


def same_origin(headers) -> bool:
    """True for a form sent from this page. Browsers mark every request with Sec-Fetch-Site; another site,
    or another app on the same Umbrel (same site, other port), is refused."""
    fetch_site = headers.get("Sec-Fetch-Site")
    if fetch_site:
        return fetch_site in ("same-origin", "none")
    origin = headers.get("Origin")
    if not origin:
        return True  # not a browser
    host = headers.get("X-Forwarded-Host") or headers.get("Host") or ""
    return urllib.parse.urlsplit(origin).netloc == host


# ----------------------------------------------------------------------------- what the keeper did, in plain words

# The keeper's limits, for the page's words. keeper.py reads the same variables (a test keeps them equal).
SEED_RATIO = float(ENV("SEED_RATIO", "2"))
SEED_MINUTES = int(ENV("SEED_MINUTES", str(7 * 24 * 60)))
RADARR_GRACE = int(ENV("RADARR_GRACE", "180"))
IMPORT_NOTE = 600  # seconds before an import still running is listed
INTERVAL = int(ENV("INTERVAL", "60"))

MEDIA = {"Radarr": "Media/Movies", "Sonarr": "Media/TV"}
SETTING_NAMES = {  # Transmission's and qBittorrent's setting names, as the page says them
    "download-dir": "download folder", "save_path": "download folder",
    "incomplete-dir": "folder for unfinished downloads", "incomplete-dir-enabled": "folder for unfinished downloads",
    "temp_path": "folder for unfinished downloads", "temp_path_enabled": "folder for unfinished downloads",
    "seedRatioLimited": "seeding ratio", "seedRatioLimit": "seeding ratio",
    "port-forwarding-enabled": "port forwarding", "upnp": "UPnP", "rename-partial-files": "names for unfinished files",
    "auto_tmm_enabled": "automatic torrent management", "category_changed_tmm_enabled": "automatic torrent management",
    "torrent_changed_tmm_enabled": "automatic torrent management",
}
RESET_WHY = "Umbrel's media set-up can change these when an app is reinstalled. The keeper checks every hour."


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def and_list(items) -> str:
    items = [str(i) for i in items]
    return f"{', '.join(items[:-1])} and {items[-1]}" if len(items) > 1 else "".join(items)


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def num(x: float) -> str:
    return f"{x:g}"


def short(path: str) -> str:
    """A path in the keeper's container, as it is under Downloads."""
    return str(path).removeprefix("/downloads/")


def seeding() -> str:
    return f"ratio {num(SEED_RATIO)} or {num(SEED_MINUTES / 1440)} days"


def look_reason(kind: str, d: dict) -> tuple[str, str]:
    """Why the keeper could not sort something, and where the owner sorts it, from a State.flag record."""
    app = d.get("app") or "Radarr"
    manual = f"{app} > Wanted > Manual Import"
    detail = str(d.get("detail") or "").rstrip(".")
    if d.get("source") != "loose":
        there = ""
    elif d.get("left") == "Downloads":
        there = f"It is still in Downloads, since {app} may have moved part of it already. "
    else:
        there = f"It is in {d.get('path') or 'Files/'} now. "
    if kind == "unmatched":
        if detail.startswith("some files not recognised: "):
            why = f"{app} recognised only some of its videos. Not recognised: {detail.split(': ', 1)[1]}."
        elif detail == "has a year but no movie matched":
            why = f"It looks like a movie, but {app} found no match for its name."
        else:
            why = f"{app} did not recognise it" + (f" ({detail})." if detail else ".")
        return why, f"{there}Pick the title in {manual}."
    if kind == "add_failed":
        title = d.get("title") or d.get("name")
        return (f"{app} would not add {title} (HTTP {d.get('code')}).",
                f"Add {title} in {app} yourself, then import it in {manual}.")
    if kind == "import_failed":
        check = f"Check what reached {MEDIA.get(app, 'Media')}, then import the rest in {manual}." \
            if d.get("left") == "Downloads" else f"Import it in {manual}."
        return f"{app} could not import it: {detail or 'it gave no reason'}.", there + check
    if kind == "symlinks":
        return ("It holds symlinks, which Radarr and Sonarr would follow out of Downloads, so it was not imported.",
                f"{there}Sort it by hand.")
    if kind == "still_importing":
        stays = "It stays in Downloads" if d.get("source") == "loose" else "The torrent is not called sorted"
        return (f"{app} began importing it over {plural(round(IMPORT_NOTE / 60), 'minute')} ago and has not finished. "
                f"{stays} until it does.",
                f"Usually nothing: this clears when the import ends. If it stays, look in {app} > System > Tasks.")
    if kind == "qbit_unsorted":
        return (f"It was added in qBittorrent without the {app} category, so it saved loose in "
                f"{d.get('path') or 'Torrents/'} and {app} does not know about it. Jellyfin only shows "
                f"{MEDIA.get(app, 'Media')}, and the keeper never moves qBittorrent's torrents.",
                f"Import it in {manual} (folder /downloads/Torrents). Next time, add movies and shows in "
                f"Transmission or through {app}.")
    if kind == "error":
        return (f"The keeper hit an error with it ({detail or 'no reason given'}). Everything else was still sorted.",
                "It is tried again every minute. If this stays, check that Radarr and Sonarr answer, or sort it by "
                "hand in Radarr > Wanted > Manual Import.")
    return str(d.get("text") or ""), "Sort it in Radarr > Wanted > Manual Import, or in Sonarr for shows."


NEED_EVENTS = {  # a State.flag kind -> how the activity list says it appeared; any other kind "Could not sort"
    "still_importing": lambda d: f"Waiting for {d.get('app') or 'Radarr'} to finish importing {d['name']}",
    "error": lambda d: f"Could not handle {d['name']} this run",
    "qbit_unsorted": lambda d: f"Found {d['name']} in qBittorrent, not sorted into the library",
}


def _imported(d: dict) -> tuple[str, str]:
    app = d["app"]
    what = and_list(d.get("titles") or [d["name"]])
    if app == "Sonarr" and d.get("count"):
        what = f"{plural(d['count'], 'episode file')} of {what}"
    if d.get("source") == "loose":
        return f"Moved {what} from Downloads into {MEDIA[app]} through {app}", \
            "A finished pyLoad download, untouched for 30 minutes."
    if d.get("by") == "app":
        return f"{app} imported {what} into {MEDIA[app]}", \
            "As a hardlink, so the copy that keeps seeding takes no extra space."
    notes = "; ".join(d.get("notes") or [])
    return (f"Imported {what} into {MEDIA[app]} through {app}",
            f"{app} had not taken it {plural(round(RADARR_GRACE / 60), 'minute')} after it finished, so the keeper "
            f"asked it to." + (f" {app} noted: {notes}." if notes else ""))


def _seed_done(d: dict) -> tuple[str, str]:
    if d.get("kept"):
        return (f"Removed {d['name']} from Transmission after seeding, and left its files in Torrents/",
                f"Media has no copy of {plural(d['kept'], 'file')} in it, so nothing was deleted.")
    return (f"Removed {d['name']} from Transmission after seeding",
            "Media has every file, so the torrent's own copy was deleted. The library copy stays.")


def _to_files(d: dict) -> tuple[str, str]:
    why = {"leftover": "What the import left next to the video, such as notes or photos.",
           "look": "It could not be imported, so it waits there for you."}.get(
        d.get("why"), "It is not a movie or show, and nothing in it changed for 30 minutes.")
    dest = d.get("dest") or d["name"]
    return f"Moved {d['name']} into Files/" + (f" as {dest}" if dest != d["name"] else ""), why


def _client(d: dict) -> tuple[str, str]:
    if d.get("client") == "qBittorrent":
        return (f"Turned qBittorrent off in {d['app']} again",
                "Radarr and Sonarr download through Transmission. qBittorrent is for everything else.")
    return f"Put back {d['app']}'s Transmission download client, saving to {short(d['folder'])}", RESET_WHY


SENTENCES = {  # an event's kind (State.event) -> its data as (what happened, why)
    "unticked": lambda d: (
        f"Unticked {plural(d.get('count', len(d['files'])), 'file')} in {d['name']}: {', '.join(d['files'])}"
        + (f" and {d['count'] - len(d['files'])} more" if d.get("count", 0) > len(d["files"]) else ""),
        "Executables in movie torrents are a common way to spread malware, so they are never downloaded."),
    "movie_added": lambda d: (
        f"Recognised {d['name']} as {and_list(d['titles'])} and handed it to Radarr",
        f"It seeds from Torrents/Movies until {seeding()}. Radarr imports it when it finishes."),
    "show_added": lambda d: (
        f"Recognised {d['name']} as {d['title']} and handed it to Sonarr",
        f"It seeds from Torrents/TV until {seeding()}. Sonarr imports the episodes when it finishes."),
    "imported": _imported,
    "seed_stopped": lambda d: (f"Stopped seeding {d['name']}", f"It had seeded for {num(d['days'])} days, the limit."),
    "seed_done": _seed_done,
    "to_files": _to_files,
    "needs_look": lambda d: (NEED_EVENTS.get(d.get("need"), lambda d: f"Could not sort {d['name']}")(d),
                             look_reason(d.get("need", ""), d)[0]),
    "need_cleared": lambda d: (f"Took {d['name']} off Needs you", f"It is no longer in {d['where']}."),
    "settings": lambda d: (
        f"Put back {d['app']}'s {and_list(dict.fromkeys(SETTING_NAMES.get(k, k) for k in d['keys']))}", RESET_WHY),
    "client": _client,
    "root_added": lambda d: (f"Put back {d['folder']} as {d['app']}'s root folder", f"{d['app']} files the library there."),
    "root_removed": lambda d: (f"Removed {short(d['folder'])} from {d['app']}'s root folders",
                               "No movie was in it, and new movies belong in Media/Movies."),
    "indexer_proxy": lambda d: (
        "Prowlarr has an indexer proxy (FlareSolverr) again",
        "Umbrel's Prowlarr app ships one and its updates bring it back. Remove it in Prowlarr > Settings > Indexers "
        "if you do not use it."),
    "jellyfin_library": lambda d: (
        "A Jellyfin library points at all of Downloads",
        "Point it at Media/Movies or Media/TV in Jellyfin > Dashboard > Libraries."),
    "check_failed": lambda d: (f"Could not reach {d['app']} for the hourly check", str(d.get("error") or "")),
    "cli": lambda d: ({"dismiss": f"Took {d['name']} off Needs you", "retry": f"Trying {d['name']} again from the start"
                      }[d["how"]], "Asked from the keeper command, by you or an agent you let in."),
    "state_reset": lambda d: (f"Set an unreadable state.json aside as {d['bad']} and started fresh",
                              "Its record of what it already handled starts over. Your files are untouched."),
}


def ago(ts: float | None, now: float) -> str:
    if not ts:
        return "not yet"
    secs = max(0, int(now - ts))
    if secs < 90:
        return "just now"
    if secs < 5400:
        return f"{secs // 60} min ago"
    if secs < 172800:
        return f"{secs // 3600} h ago"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


# ----------------------------------------------------------------------------- the apps and what needs the owner

class App(NamedTuple):
    name: str
    role: str
    use: str  # what the keeper does with it, or why it is on the page
    required: bool  # the keeper cannot do its job without it


FLOW_APPS = {  # every app the keeper asks whether it answers (keeper.app_checks), in the order they are drawn
    "jellyseerr": App("Jellyseerr", "Requests",
                      "You ask for a movie or show here, and Radarr or Sonarr fetches it. The keeper leaves those alone.",
                      False),
    "transmission": App("Transmission", "Movie and TV torrents",
                        "The keeper unticks executables, hands each torrent to Radarr or Sonarr and sets seeding limits.",
                        True),
    "pyload": App("pyLoad", "Direct downloads",
                  "Saves to the top of Downloads. The keeper sorts each download after 30 quiet minutes.", False),
    "qbittorrent": App("qBittorrent", "Other torrents",
                       "For programs, games and music. The keeper never touches its torrents, only its folders.", False),
    "radarr": App("Radarr", "Movies", "Matches each movie and imports it into Media/Movies.", True),
    "sonarr": App("Sonarr", "Shows", "Matches each show and imports its episodes into Media/TV.", True),
    "prowlarr": App("Prowlarr", "Indexers",
                    "Finds releases for Radarr and Sonarr. The keeper checks it hourly for an indexer proxy.", False),
    "jellyfin": App("Jellyfin", "Plays the library",
                    "Radarr and Sonarr tell it about new files. With its key, the keeper checks its libraries hourly.",
                    False),
}

STATES = {  # an app's state (keeper.app_state) -> (label, tone)
    "ok": ("Connected", "good"),
    "no_key": ("Key missing", "bad"),
    "bad_key": ("Key refused", "bad"),
    "down": ("Unreachable", "bad"),
    "absent": ("Not running", "bad"),
    "unknown": ("Not checked yet", "off"),
}
OPTIONAL_STATES = STATES | {"no_key": ("No key (optional)", "off"), "bad_key": ("Key refused", "warn"),
                            "down": ("Unreachable", "warn"), "absent": ("Not installed", "off")}
STALE = 1800  # seconds without a run before the page says the keeper may have stopped


class Status(NamedTuple):
    label: str
    tone: str  # good | warn | bad | off
    detail: str = ""


class Need(NamedTuple):
    """Something the owner has to act on: what, why, and where to fix it."""
    title: str
    why: str
    fix: str
    tone: str = "warn"  # bad: the keeper cannot do its job until it is fixed
    meta: str = ""  # where it came from and since when
    settings: bool = False  # the fix is under Settings on this page
    key: str = ""  # its id for the `keeper` command: look:<entry>, kept:<hash>, an app, errors or jellyfin-library


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def app_status(app: str, state: dict) -> Status:
    """How an app did in the keeper's last check. An optional app that is not installed, or has no key, is fine."""
    rec = _dict(_dict(state.get("apps")).get(app))
    s = rec.get("state") if rec.get("state") in STATES else "unknown"
    label, tone = (STATES if FLOW_APPS[app].required else OPTIONAL_STATES)[s]
    return Status(label, tone, str(rec.get("detail") or "") if s == "down" else "")


def recyclarr_status(keys: dict[str, tuple[str, str]]) -> Status:
    if keys["radarr"][0] and keys["sonarr"][0]:
        return Status("Has its keys", "good", "The Radarr and Sonarr keys, kept current by the keeper.")
    return Status("Waiting for keys", "warn", "It needs the Radarr and Sonarr keys.")


def phone_status(user: str) -> Status:
    return Status(f"Login set for {user}", "good") if user else \
        Status("No login yet", "off", "Port 9092 refuses everyone until you set one under Settings.")


def app_needs(state: dict) -> dict[str, Need]:
    out = {}
    for app, info in FLOW_APPS.items():
        rec, name = _dict(_dict(state.get("apps")).get(app)), info.name
        where = f"Paste it under Settings. {name} shows it in Settings > General."
        s = rec.get("state")
        if s == "bad_key":
            out[app] = Need(f"{name} refused its API key", "The key saved here, or found in its settings, is wrong.",
                            where, "bad" if info.required else "warn", settings=True)
        elif not info.required:
            continue
        elif s == "no_key":
            stopped = "Nothing is" if app == "radarr" else f"{info.role} are"  # without Radarr's key nothing runs
            out[app] = Need(f"{name} has no API key", f"{stopped} sorted until the keeper has it.", where, "bad",
                            settings=True)
        elif s == "down":
            out[app] = Need(f"{name} is unreachable", f"It did not answer ({rec.get('detail') or 'no reason given'}).",
                            f"Open {name} on your Umbrel and check that it runs. The keeper tries again every minute.",
                            "bad")
        elif s == "absent":
            out[app] = Need(f"{name} is not running", f"Umbrel has no running {name} on its network.",
                            f"Install or start {name} from the Umbrel App Store.", "bad")
    return out


def needs_you(state: dict, now: float, exists=os.path.lexists) -> list[Need]:
    """Everything the owner has to act on, what stops the keeper first. `exists` tells whether a folder left in
    Torrents is still there (the owner may have sorted it since the last report)."""
    needs = app_needs(state)
    problems = _dict(state.get("problems"))
    if "Radarr API key" in problems:
        needs.setdefault("radarr", Need("Radarr has no API key", "Nothing is sorted until the keeper has it.",
                                        "Paste it under Settings. Radarr shows it in Settings > General.", "bad",
                                        settings=True))
    errors = [f"{step}: {text}" for step, text in problems.items() if step != "Radarr API key"]
    if errors:
        needs["errors"] = Need("The last run did not finish everything", "; ".join(errors),
                               "The keeper tries again on the next run. Usually an app was restarting.")
    looks = _dict(state.get("needs_look"))
    for key, look in sorted(looks.items(), key=lambda kv: -_dict(kv[1]).get("ts", 0)):
        if isinstance(look, dict):
            why, fix = look_reason(str(look.get("kind") or ""), look)
            source = "pyLoad download" if look.get("source") == "loose" else "Torrent"
            needs[f"look:{key}"] = Need(str(look.get("name") or look.get("text") or key), why, fix,
                                        meta=f"{source} · {ago(look.get('ts'), now)}")
        elif isinstance(look, str):  # written by 1.0.x: the text says what it is
            needs[f"look:{key}"] = Need(look, "", look_reason("", {})[1])
    for key, kept in _dict(state.get("kept")).items():
        if not isinstance(kept, dict) or not exists(str(kept.get("path") or "")):
            continue
        files = [os.path.basename(f) for f in kept.get("files") or []]
        more = f" and {len(files) - 5} more" if len(files) > 5 else ""
        needs[f"kept:{key}"] = Need(
            str(kept.get("name") or key),
            f"Media has no copy of {plural(len(files), 'file')} in it, so nothing was deleted after seeding: "
            f"{', '.join(files[:5])}{more}.",
            f"In Umbrel's Files app, open Downloads/{short(kept.get('path') or '')}, keep what you need and delete "
            "the rest.",
            meta=f"Left in Torrents · {ago(kept.get('ts'), now)}")
    if state.get("jellyfin_all_downloads"):
        needs["jellyfin-library"] = Need(
            "A Jellyfin library points at all of Downloads",
            "Jellyfin then also lists torrents that still seed and everything in Files/.",
            "In Jellyfin > Dashboard > Libraries, point it at Media/Movies or Media/TV.")
    return sorted((n._replace(key=k) for k, n in needs.items()), key=lambda n: n.tone != "bad")


def overall(state: dict, needs: list[Need], now: float) -> Status:
    last = state.get("last_run")
    if not isinstance(last, (int, float)) or not last:
        return Status("Starting", "off", "The first run begins within a minute.")
    if now - last > STALE:
        return Status(f"Last run {ago(last, now)}", "bad",
                      "The keeper may have stopped. Restart Downloads Keeper on your Umbrel.")
    count = f"{plural(len(needs), 'thing')} need{'s' if len(needs) == 1 else ''} you"
    bad = [n for n in needs if n.tone == "bad"]
    if bad:
        return Status(bad[0].title, "bad", count if len(needs) > 1 else bad[0].why)
    if needs:
        return Status(count, "warn", "Each one says where to fix it.")
    return Status("All good", "good", "Nothing needs you.")


def events(state: dict) -> list[list]:
    """The keeper's events, newest first, without entries another version wrote in a shape this one cannot read."""
    return [e for e in state.get("events") or []
            if isinstance(e, list) and len(e) >= 2 and isinstance(e[0], (int, float))]


def sentence(entry: list) -> tuple[str, str]:
    """An event as (what happened, why) in plain words. An event from before 1.0.4 has only its text, shown as it is."""
    data = entry[2] if len(entry) > 2 and isinstance(entry[2], dict) else {}
    say = SENTENCES.get(data.get("kind"))
    if say:
        try:
            return say(data)
        except (KeyError, TypeError, ValueError, AttributeError):
            pass  # written by another version: its text still says what happened
    text = str(entry[1])
    return text[:1].upper() + text[1:], ""


# ----------------------------------------------------------------------------- page

def esc(text) -> str:
    return html.escape(str(text), quote=True)


def markdown(text: str) -> str:
    """The Keeper report as HTML: headings, paragraphs, bullet lists and tables, everything escaped."""
    out, block, rows = [], None, []

    def close():
        nonlocal block, rows
        if block == "ul":
            out.append("</ul>")
        elif block == "table" and rows:  # a separator line alone has no header
            head, *body = rows
            out.append("<table><thead><tr>" + "".join(f"<th>{esc(c)}</th>" for c in head) + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in body)
                       + "</tbody></table>")
        block, rows = None, []

    for line in text.splitlines():
        kind = "table" if line.startswith("|") else "ul" if line.startswith("- ") else None
        if block and kind != block:
            close()
        if kind == "table":
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(set(c) <= set("-: ") for c in cells):
                rows.append(cells)
            block = "table"
        elif kind == "ul":
            if block != "ul":
                out.append("<ul>")
            out.append(f"<li>{esc(line[2:])}</li>")
            block = "ul"
        elif line.startswith("## "):
            out.append(f"<h3>{esc(line[3:])}</h3>")
        elif line.strip() and not line.startswith("# "):
            out.append(f"<p>{esc(line)}</p>")
    if block:
        close()
    return "\n".join(out)


CSS = """
:root { color-scheme: light dark;
  --bg: #fafafa; --card: #ffffff; --raised: #f4f4f5; --line: rgba(23,23,23,.09); --line-strong: rgba(23,23,23,.18);
  --fg: #171717; --fg2: #525252; --fg3: #6b6b6b; --accent: #2f6f5e; --on-accent: #ffffff;
  --accent-line: rgba(47,111,94,.5); --good: #2f9e6a; --warn: #b7791f; --bad: #d93636; --off: #9a9a9a;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; --lift: 0 1px 2px rgba(0,0,0,.05); }
@media (prefers-color-scheme: dark) { :root {
  --bg: #141415; --card: #19191b; --raised: #232325; --line: rgba(237,237,237,.08); --line-strong: rgba(237,237,237,.16);
  --fg: #ededed; --fg2: #a1a1a6; --fg3: #8b8b91; --accent: #7cc7b1; --on-accent: #10201b;
  --accent-line: rgba(124,199,177,.5); --good: #4cc38a; --warn: #e0a64a; --bad: #e5484d; --off: #6e6e75; --lift: none; } }
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; background: var(--bg); color: var(--fg); font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
a { color: var(--accent); text-underline-offset: 2px; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 4px; }
.wrap { max-width: 1120px; margin: 0 auto; padding: 0 16px; }
.top { background: var(--card); padding: 16px 0 12px; }
.title { display: flex; align-items: center; gap: 12px; }
h1 { display: flex; align-items: center; gap: 10px; margin: 0; font-size: 20px; font-weight: 500; line-height: 1.2; }
h1 .ac { stroke: var(--accent); }
.version { margin-left: auto; font: 12px/16px var(--mono); color: var(--fg3); }
.lede { margin: 4px 0 0; max-width: 44rem; font-size: 14px; color: var(--fg2); }
.state { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 16px; margin-top: 10px; }
.overall { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 8px; margin: 0; }
.overall .headline { font-size: 16px; font-weight: 500; overflow-wrap: anywhere; }
.overall .detail { color: var(--fg2); }
.overall a.detail { text-decoration-color: var(--line-strong); }
.run { margin: 0; font-size: 13px; color: var(--fg3); }
.dot { display: inline-block; flex: none; width: 8px; height: 8px; border-radius: 50%; background: var(--off); }
.overall .dot { align-self: center; width: 10px; height: 10px; margin-right: 2px; }
.st, .need-h, .empty { display: grid; grid-template-columns: 8px minmax(0, 1fr); column-gap: 8px; align-items: start; }
.st .dot, .need-h .dot, .empty .dot { margin-top: calc(.75em - 4px); }  /* centred on the first line (line-height 1.5) */
.dot.good { background: var(--good); } .dot.warn { background: var(--warn); } .dot.bad { background: var(--bad); }
.dot.off { background: transparent; box-shadow: inset 0 0 0 1.5px var(--off); }
/* Tabs without a script: the panel the address names (#activity, or anything inside one, such as #needs) shows,
   Overview when it names none. A browser without :has shows every panel, one under another. */
.tabs { position: sticky; top: 0; z-index: 1; background: var(--card); border-bottom: 1px solid var(--line); }
.tabs .wrap { display: flex; gap: 4px; overflow-x: auto; scrollbar-width: none; }
.tabs a { flex: none; padding: 10px 10px 8px; font-size: 14px; font-weight: 500; color: var(--fg2); text-decoration: none;
  border-bottom: 2px solid transparent; }
.tabs a:hover { color: var(--fg); }
body:not(:has(main :target)) .tabs a[href="#overview"], body:has(#overview:target, #overview :target) .tabs a[href="#overview"],
body:has(#activity:target, #activity :target) .tabs a[href="#activity"], body:has(#how:target, #how :target) .tabs a[href="#how"],
body:has(#settings:target, #settings :target) .tabs a[href="#settings"] { color: var(--fg); border-bottom-color: var(--accent); }
.panel { padding-top: 20px; scroll-margin-top: 48px; }
@supports selector(:has(*)) {
  .panel, #needs { scroll-margin-top: 100vh; }  /* a tab opens at the top of the page, under the header */
  .panel:not(:target):not(:has(:target)) { display: none; }
  main:not(:has(:target)) #overview { display: block; }
}
.cols { display: grid; gap: 24px; }
h2 { margin: 0; font-size: 16px; font-weight: 500; }
h2.next { margin-top: 24px; }
.sub { margin: 2px 0 12px; font-size: 14px; color: var(--fg2); }
.tiles, .latest { list-style: none; margin: 0; padding: 0; }
.tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(132px, 1fr)); gap: 6px; }
.tile { display: grid; gap: 2px; padding: 8px 10px; background: var(--card); border: 1px solid var(--line); border-radius: 10px; }
.tile.bad { border-color: color-mix(in srgb, var(--bad) 45%, transparent); }
.tile .name { font-size: 14px; }
.tile .st { margin: 0; font-size: 12px; color: var(--fg2); }
.latest span { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden;
  overflow-wrap: anywhere; }
.latest li { display: grid; grid-template-columns: 76px minmax(0, 1fr); gap: 8px; padding: 6px 0; font-size: 14px;
  border-bottom: 1px solid var(--line); }
.latest time { font-size: 12px; line-height: 21px; color: var(--fg3); }
.more-link { margin: 8px 0 0; font-size: 14px; }
.flow, .nodes, .folders, .needs, .events, .rules, .rows { list-style: none; margin: 0; padding: 0; }
.flow { display: none; }  /* the diagram, on a wide screen; a narrow one gets .flow-list */
.stage { position: relative; min-width: 0; }
.stage-h { margin: 0 0 8px; font-size: 13px; font-weight: 500; color: var(--fg2); }
.stage:not(:last-child)::after { content: "\\2192"; position: absolute; right: -16px; top: 50%; transform: translate(50%, -50%);
  font-size: 18px; line-height: 24px; color: var(--fg3); }
.nodes { display: grid; gap: 8px; }
.node { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 12px 16px; box-shadow: var(--lift); }
.node-h { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 8px; }
.name { font-weight: 500; }
.role { font-size: 13px; color: var(--fg3); }
.st { margin: 4px 0 0; font-size: 13px; }
.st .muted { grid-column: 2; color: var(--fg3); overflow-wrap: anywhere; }
.use { margin: 6px 0 0; font-size: 13px; line-height: 1.45; color: var(--fg2); }
.node.keeper { border-color: var(--accent-line); }
.node.keeper .role { color: var(--accent); }
.folders { display: grid; gap: 10px; margin-top: 10px; }
.folders li { display: grid; gap: 2px; font-size: 13px; color: var(--fg2); }
.folder { justify-self: start; position: relative; margin-top: 5px; padding: 1px 8px; font: 12px/18px var(--mono);
  color: var(--fg); background: var(--raised); border: 1px solid var(--line-strong); border-radius: 0 6px 6px 6px; }
.folder::before { content: ""; position: absolute; left: -1px; top: -6px; width: 18px; height: 6px; background: var(--raised);
  border: 1px solid var(--line-strong); border-bottom: 0; border-radius: 4px 4px 0 0; }
.sizes { margin: 10px 0 0; font: 12px/16px var(--mono); color: var(--fg3); font-variant-numeric: tabular-nums; }
.flow-list .stage-h { margin-top: 16px; }
.flow-list .stage-h:first-child { margin-top: 0; }
.rows { background: var(--card); border: 1px solid var(--line); border-radius: 12px; box-shadow: var(--lift); }
.rows > li + li { border-top: 1px solid var(--line); }
.rows summary { display: grid; grid-template-columns: 8px minmax(0, 1fr) auto; align-items: baseline; gap: 0 12px;
  min-height: 44px; padding: 11px 16px 11px 14px; cursor: pointer; list-style: none; }
.rows summary::-webkit-details-marker { display: none; }
.rows summary::before { content: ""; align-self: center; width: 6px; height: 6px; margin-left: -2px;
  border-right: 1.5px solid var(--fg3); border-bottom: 1.5px solid var(--fg3); transform: rotate(-45deg);
  transition: transform .15s cubic-bezier(.22,1,.36,1); }
.rows details[open] summary::before { transform: rotate(45deg); }
.who { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 8px; min-width: 0; }
.rows summary .st { margin: 0; max-width: 11rem; }
.more { padding: 0 16px 12px 34px; }
.more .use { margin: 0; }
.more .muted { margin: 0 0 4px; font-size: 13px; color: var(--fg3); overflow-wrap: anywhere; }
.needs { display: grid; gap: 8px; }
.need { background: var(--card); border: 1px solid var(--line); border-radius: 12px; }
.need summary { padding: 10px 14px; cursor: pointer; list-style: none; }
.need summary::-webkit-details-marker { display: none; }
.need details[open] summary { padding-bottom: 0; }
.need-b { padding: 0 14px 10px 30px; }
.need.bad { border-color: color-mix(in srgb, var(--bad) 45%, transparent); }
.need h3 { margin: 0; font-size: 15px; font-weight: 500; overflow-wrap: anywhere; }
.need .meta { grid-column: 2; font: 12px/16px var(--mono); color: var(--fg3); }
.why { margin: 2px 0 0; font-size: 14px; color: var(--fg2); overflow-wrap: anywhere; }
.fix { margin: 6px 0 0; padding: 6px 10px; font-size: 14px; background: var(--raised); border-radius: 8px; overflow-wrap: anywhere; }
.fix b { font-weight: 500; margin-right: 4px; }
.empty { margin: 0; padding: 12px 16px; background: var(--card);
  border: 1px solid var(--line); border-radius: 12px; color: var(--fg2); }
.day { margin: 16px 0 0; padding-bottom: 4px; font-size: 13px; font-weight: 500; color: var(--fg2); border-bottom: 1px solid var(--line); }
.day:first-child { margin-top: 0; }
.events li { border-bottom: 1px solid var(--line); }
.events summary, .events .line { display: grid; grid-template-columns: 44px minmax(0, 1fr); gap: 10px; padding: 6px 0;
  font-size: 14px; }
.events summary { cursor: pointer; list-style: none; }
.events summary::-webkit-details-marker { display: none; }
.events summary:hover .what { text-decoration: underline dotted var(--line-strong); text-underline-offset: 3px; }
.events time { font: 12px/21px var(--mono); color: var(--fg3); font-variant-numeric: tabular-nums; }
.what { margin: 0; overflow-wrap: anywhere; }
.events .why { margin: 0 0 8px 54px; font-size: 13px; }
.rules { display: grid; gap: 10px; }
.rules li { padding-left: 12px; border-left: 2px solid var(--line-strong); }
.rules b { display: block; font-weight: 500; }
.rules b { font-size: 14px; }
.rules span { color: var(--fg2); font-size: 13px; }
details.report { margin-top: 16px; background: var(--card); border: 1px solid var(--line); border-radius: 12px; }
details.report summary { cursor: pointer; padding: 12px 16px; font-weight: 500; }
.md { padding: 0 16px 12px; font-size: 14px; overflow-x: auto; }
.md h3 { margin: 16px 0 4px; font-size: 14px; font-weight: 500; }
.md p, .md ul { margin: 4px 0; } .md ul { padding-left: 20px; } .md li { overflow-wrap: anywhere; }
.md table { border-collapse: collapse; } .md th, .md td { padding: 4px 12px 4px 0; text-align: left; border-bottom: 1px solid var(--line); }
.msg { margin: 16px 0 0; padding: 12px 16px; background: var(--card); border: 1px solid var(--accent-line); border-radius: 12px; }
.msg.error { border-color: color-mix(in srgb, var(--bad) 50%, transparent); }
form.settings { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 16px; }
fieldset { min-width: 0; margin: 0 0 20px; padding: 0; border: 0; }
legend { padding: 0; font-weight: 500; }
.hint { margin: 4px 0 0; font-size: 13px; color: var(--fg2); }
.field { display: grid; gap: 4px; margin-top: 12px; }
.field-h { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 8px; }
label { font-weight: 500; }
.src { font-size: 13px; color: var(--fg2); }
.src.missing { color: var(--bad); }
.check { font-size: 13px; font-weight: 400; color: var(--fg2); }
input[type=text], input[type=password] { width: 100%; height: 40px; padding: 0 12px; font: inherit; font-size: 16px;
  color: inherit; background: var(--raised); border: 1px solid var(--line-strong); border-radius: 8px; }
button { height: 40px; padding: 0 20px; font: inherit; font-weight: 500; color: var(--on-accent); background: var(--accent);
  border: 0; border-radius: 8px; cursor: pointer; transition: background-color .15s cubic-bezier(.22,1,.36,1); }
button:hover { background: color-mix(in srgb, var(--accent) 86%, var(--fg)); }
footer { margin: 32px 0 24px; font-size: 13px; color: var(--fg3); }
@media (min-width: 720px) { .wrap { padding: 0 24px; } }
@media (min-width: 840px) {  /* Needs you beside the apps; the diagram; the rules in two columns */
  .cols { grid-template-columns: minmax(0, 7fr) minmax(0, 5fr); gap: 40px; }
  .flow { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 32px; }
  .flow-list { display: none; }
  .rules { grid-template-columns: 1fr 1fr; column-gap: 32px; }
  #settings form { max-width: 640px; }
}
"""

SCRIPT = """// Downloads Keeper: every 30 s while the page is visible, fetch the live parts and swap each one that changed.
(() => {
  const refresh = () => {
    if (document.hidden) return;
    fetch("live", { cache: "no-store", credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : null))
      .then((parts) => {
        for (const [id, part] of Object.entries(parts || {})) {
          const el = document.getElementById(id);
          if (!el || el.dataset.h === part.h || el.contains(document.activeElement)) continue;
          const seen = new Map([...el.querySelectorAll("details[data-k]")].map((d) => [d.dataset.k, d.open]));
          el.innerHTML = part.html;
          el.dataset.h = part.h;
          for (const d of el.querySelectorAll("details[data-k]")) if (seen.has(d.dataset.k)) d.open = seen.get(d.dataset.k);  // as the owner left them
        }
      })
      .catch(() => {});  // offline, signed out of Umbrel, or the app is restarting: the next refresh tries again
  };
  setInterval(refresh, 30000);
  document.addEventListener("visibilitychange", refresh);
})();
"""

ICON = ('<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 '
        '0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>'
        '<path class="ac" d="M12 10v6m3-3-3 3-3-3"/></svg>')  # the app's icon: Lucide folder-down
LIVE = ("live-status", "live-run", "live-flow", "live-needs", "live-apps", "live-latest", "live-activity")  # /live
ACTIVITY = 40  # events under Activity; `keeper events -n 200` has more
LATEST = 5  # events on the Overview


def dot(tone: str) -> str:
    return f'<span class="dot {tone}" aria-hidden="true"></span>'


def crumbs(text: str) -> str:
    """'Radarr > Wanted > Manual Import' with arrows, escaped."""
    return esc(text).replace(" &gt; ", " › ")


def status_line(s: Status | None) -> str:
    if s is None:
        return ""
    detail = f'<span class="muted">{esc(s.detail)}</span>' if s.detail else ""
    return f'<p class="st">{dot(s.tone)}<span>{esc(s.label)}</span>{detail}</p>'


class Node(NamedTuple):
    """One box of How it connects: an app, this keeper, or the library."""
    name: str
    role: str
    status: Status | None
    use: str  # what the keeper does with it
    extra: str = ""  # HTML under the use: folders and their sizes
    cls: str = ""


def app_node(app: str, state: dict) -> Node:
    info = FLOW_APPS[app]
    return Node(info.name, info.role, app_status(app, state), info.use)


def folders(rows: list[tuple[str, str]]) -> str:
    return '<ul class="folders">' + "".join(
        f'<li><span class="folder">{esc(path)}</span>{esc(what)}</li>' for path, what in rows) + "</ul>"


def flow_stages(state: dict, keys: dict[str, tuple[str, str]], user: str, now: float) -> list[tuple[str, list[Node]]]:
    """How it connects, as (stage, its boxes) from where downloads come in to where they are watched."""
    space = {k: v for k, v in _dict(state.get("space")).items() if isinstance(v, (int, float))}
    old = state.get("old_files") if isinstance(state.get("old_files"), int) else 0
    sizes = " · ".join(f"{name} {human(space[name])}" for name in ("Torrents", "Files") if name in space)
    last = state.get("last_run")
    ran = (Status(f"Ran {ago(last, now)}", "bad" if now - last > STALE else "good")
           if isinstance(last, (int, float)) and last else Status("Not run yet", "off"))
    keeper = Node("Downloads Keeper", "This app", ran, f"Every {every()} it sorts what arrived in Downloads:", folders([
        ("Torrents/Movies", "Movie torrents while they seed. Radarr imports from here."),
        ("Torrents/TV", "TV torrents while they seed. Sonarr imports from here."),
        ("Torrents/", "Every other Transmission torrent, left as it is."),
        ("Files/", "pyLoad downloads that are not movies or shows, and leftovers."
         + (f" {plural(old, 'item')} untouched for 90+ days." if old else "")),
    ]) + (f'<p class="sizes">{esc(sizes)}</p>' if sizes else ""), "keeper")
    media = Node("Media", "Your library", None,
                 "What Jellyfin plays. A movie that still seeds is a hardlink here, so it takes space once.", folders([
                     ("Media/Movies", "Movies, one folder each, named for Jellyfin."),
                     ("Media/TV", "Shows, with a folder for each season."),
                 ]) + (f'<p class="sizes">Media {esc(human(space["Media"]))}</p>' if "Media" in space else ""))
    return [
        ("Comes in", [app_node("jellyseerr", state), app_node("transmission", state),
                      Node("Phone login", "Port 9092", phone_status(user),
                           "Transmission for phone apps. Use it over Tailscale; set the login under Settings."),
                      app_node("pyload", state), app_node("qbittorrent", state)]),
        ("Sorted", [keeper]),
        ("Filed", [app_node("radarr", state), app_node("sonarr", state), app_node("prowlarr", state),
                   Node("Recyclarr", "Quality profiles", recyclarr_status(keys),
                        "Part of this app. Syncs TRaSH Guides profiles and naming into Radarr and Sonarr every "
                        "night at 04:30.")]),
        ("Watched", [media, app_node("jellyfin", state)]),
    ]


def render_flow(state: dict, keys: dict[str, tuple[str, str]], user: str, now: float) -> str:
    """The same boxes twice: a diagram on a wide screen, and on a narrow one a short list (one line each, what
    the keeper uses it for one tap away), so the phone gets to Recent activity without scrolling past it."""
    stages = flow_stages(state, keys, user, now)
    diagram = '<ol class="flow">' + "".join(
        f'<li class="stage"><h3 class="stage-h">{esc(title)}</h3><ul class="nodes">'
        + "".join(f'<li class="{" ".join(["node", n.cls]).strip()}"><div class="node-h"><span class="name">'
                  f'{esc(n.name)}</span><span class="role">{esc(n.role)}</span></div>{status_line(n.status)}'
                  f'<p class="use">{esc(n.use)}</p>{n.extra}</li>' for n in nodes)
        + "</ul></li>" for title, nodes in stages) + "</ol>"
    rows = "".join(
        f'<h3 class="stage-h">{esc(title)}</h3><ul class="rows">'
        + "".join(f'<li><details data-k="{esc(n.name)}"><summary><span class="who"><span class="name">{esc(n.name)}'
                  f'</span><span class="role">{esc(n.role)}</span></span>'
                  + (f'<span class="st">{dot(n.status.tone)}<span>{esc(n.status.label)}</span></span>' if n.status else "")
                  + '</summary><div class="more">'
                  + (f'<p class="muted">{esc(n.status.detail)}</p>' if n.status and n.status.detail else "")
                  + f'<p class="use">{esc(n.use)}</p>{n.extra}</div></details></li>' for n in nodes)
        + "</ul>" for title, nodes in stages)
    return diagram + f'<div class="flow-list">{rows}</div>'


def render_needs(needs: list[Need]) -> str:
    if not needs:
        return (f'<p class="empty">{dot("good")}<span>Nothing needs you. Anything the keeper cannot sort on its own '
                "shows up here, with where to fix it.</span></p>")
    items = []
    for n in needs:
        meta = f'<span class="meta">{esc(n.meta)}</span>' if n.meta else ""
        why = f'<p class="why">{esc(n.why)}</p>' if n.why else ""
        go = ' <a href="#settings">Go to Settings</a>' if n.settings else ""
        opened = " open" if n.tone == "bad" else ""  # what stops the keeper is read at once; the rest one tap away
        items.append(f'<li class="need {n.tone}"><details data-k="{esc(n.key)}"{opened}><summary class="need-h">'
                     f'{dot(n.tone)}<h3>{esc(n.title)}</h3>{meta}</summary>'
                     f'<div class="need-b">{why}<p class="fix"><b>Fix:</b>{crumbs(n.fix)}{go}</p></div></details></li>')
    return f'<ul class="needs">{"".join(items)}</ul>'


def render_apps(state: dict, keys: dict[str, tuple[str, str]], user: str, now: float) -> str:
    """Every box of How it connects that has a status, one small tile each: the Overview's answer to "does it all
    run". What each one is for is under How it works, and in each tile's tooltip."""
    nodes = [n for _, stage in flow_stages(state, keys, user, now) for n in stage if n.status]
    return '<ul class="tiles">' + "".join(
        f'<li class="tile {n.status.tone}" title="{esc(n.use)}"><span class="name">{esc(n.name)}</span>'
        f'<span class="st">{dot(n.status.tone)}<span>{esc(n.status.label)}</span></span></li>' for n in nodes) + "</ul>"


def render_latest(state: dict, now: float) -> str:
    entries = events(state)[:LATEST]
    if not entries:
        return f'<p class="empty">{dot("off")}<span>Nothing yet.</span></p>'
    return '<ol class="latest">' + "".join(
        f'<li><time>{esc(ago(e[0], now))}</time><span>{esc(sentence(e)[0])}</span></li>' for e in entries) + "</ol>"


def day(ts: float, now: float) -> str:
    d, today = datetime.date.fromtimestamp(ts), datetime.date.fromtimestamp(now)
    if d == today:
        return "Today"
    if d == today - datetime.timedelta(days=1):
        return "Yesterday"
    return f"{d:%a} {d.day} {d:%b}" + (f" {d.year}" if d.year != today.year else "")


def render_activity(state: dict, now: float) -> str:
    entries = events(state)[:ACTIVITY]
    if not entries:
        return f'<p class="empty">{dot("off")}<span>Nothing yet. Each torrent, download and repair shows up here.</span></p>'
    out = []
    for label, group in itertools.groupby(entries, key=lambda e: day(e[0], now)):
        rows = []
        for entry in group:
            what, why = sentence(entry)
            t = time.localtime(entry[0])
            stamp = f'<time datetime="{time.strftime("%Y-%m-%dT%H:%M", t)}">{time.strftime("%H:%M", t)}</time>'
            rows.append(f'<li><details data-k="{entry[0]}-{digest(str(entry[1]))[:8]}"><summary>{stamp}<span class="what">{esc(what)}</span>'
                        f'</summary><p class="why">{crumbs(why)}</p></details></li>' if why else
                        f'<li><div class="line">{stamp}<span class="what">{esc(what)}</span></div></li>')
        out.append(f'<h3 class="day">{esc(label)}</h3><ol class="events">{"".join(rows)}</ol>')
    return "".join(out)


def render_status(state: dict, needs: list[Need], now: float) -> str:
    s = overall(state, needs, now)
    detail = (f'<a class="detail" href="#needs">{esc(s.detail)}</a>' if needs and s.detail else
              f'<span class="detail">{esc(s.detail)}</span>' if s.detail else "")
    return f'<p class="overall">{dot(s.tone)}<span class="headline">{esc(s.label)}</span>{detail}</p>'


def render_run(state: dict, now: float) -> str:
    last = state.get("last_run")
    ran = f"Last run {ago(last, now)}" if isinstance(last, (int, float)) and last else "Not run yet"
    return f'<p class="run">{esc(ran)} · every {esc(every())}</p>'


def every() -> str:
    return "minute" if INTERVAL == 60 else f"{INTERVAL} seconds"


def live_parts(state: dict, keys: dict[str, tuple[str, str]], user: str, now: float) -> dict[str, str]:
    """The parts of the page that change while it is open, by element id: the page embeds them and /live sends
    them again for app.js to swap in."""
    needs = needs_you(state, now)
    return dict(zip(LIVE, (render_status(state, needs, now), render_run(state, now),
                           render_flow(state, keys, user, now), render_needs(needs),
                           render_apps(state, keys, user, now), render_latest(state, now),
                           render_activity(state, now))))


def live_json(parts: dict[str, str]) -> dict[str, dict[str, str]]:
    return {pid: {"h": digest(html_), "html": html_} for pid, html_ in parts.items()}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def render_rules() -> str:
    rules = [
        ("Unticks executables in new Transmission torrents",
         ".exe, .msi, .bat, .scr and similar files never download: fake movie torrents carry malware in them."),
        ("Files movies with Radarr and shows with Sonarr",
         "As hardlinks into Media, so a torrent that still seeds takes no extra space. When Radarr or Sonarr has "
         f"not taken a finished torrent within {plural(round(RADARR_GRACE / 60), 'minute')}, the keeper asks it to."),
        (f"Seeds to {seeding()}",
         "Then the torrent leaves Transmission. The library copy in Media stays."),
        ("Never deletes a file Media has no copy of",
         "A torrent's files go only when Media has a hardlink or an identical copy of each one. Otherwise they stay "
         "in Torrents/ and show up under Needs you. Only empty folders are removed."),
        ("Moves the rest into Files/",
         "Anything at the top of Downloads that is not a movie or show, once nothing in it changed for 30 minutes."),
        ("Leaves some things alone",
         "qBittorrent's torrents, and whatever Radarr or Sonarr fetched themselves, such as Jellyseerr requests."),
        ("Repairs settings every hour",
         "Download folders, Transmission's seeding ratio, Radarr's and Sonarr's root folders and download clients. "
         "Umbrel's media set-up can reset them when an app is reinstalled."),
        ("Writes Keeper report.md into Downloads every hour",
         "The same summary as this page, for when you browse Downloads in the Files app."),
    ]
    return '<ul class="rules">' + "".join(f"<li><b>{esc(rule)}</b><span>{esc(why)}</span></li>"
                                         for rule, why in rules) + "</ul>"


def render_settings(keys: dict[str, tuple[str, str]], saved: dict[str, str], user: str) -> str:
    fields = []
    for app, name in APPS.items():
        if keys[app][0]:
            source = f'<span class="src">{esc(keys[app][1])}</span>'
        elif app in OPTIONAL:
            source = '<span class="src">not set (optional)</span>'
        else:
            source = '<span class="src missing">missing</span>'
        hint = ("Leave empty to keep the saved key" if app in saved else
                "Leave empty to keep it" if keys[app][0] else "Paste the API key")
        forget = (f'<label class="check"><input type="checkbox" name="forget" value="{app}"> Forget the saved key'
                  "</label>" if app in saved else "")
        fields.append(f'<div class="field"><div class="field-h"><label for="{app}">{esc(name)}</label>{source}{forget}'
                      f'</div><input id="{app}" name="{app}" type="password" autocomplete="off" '
                      f'placeholder="{esc(hint)}"></div>')
    login = (f"Phone apps sign in to Transmission on port 9092 as <b>{esc(user)}</b>." if user else
             "No login yet: port 9092 refuses everyone until you set one.")
    return f"""<form class="settings" method="post" action="settings#settings">
<fieldset><legend>API keys</legend>
<p class="hint">Radarr, Sonarr and Prowlarr keys are read from those apps when this app starts. Fill in a key only if
it is missing or wrong: a key saved here wins over a found one and is used within a minute. Jellyfin's key is in
Jellyfin under Dashboard › API Keys. Keys are never shown.</p>
{"".join(fields)}
</fieldset>
<fieldset><legend>Transmission from your phone</legend>
<p class="hint">{login} Address: your Umbrel's Tailscale name, port 9092, RPC path /transmission/rpc. Port 9092 is
plain HTTP: the login and your downloads cross the network unencrypted. Use it over Tailscale, which encrypts it, and
never forward the port to the internet. Enter a new password to change the login.</p>
<div class="field"><label for="remote_user">Username</label>
<input id="remote_user" name="remote_user" type="text" autocomplete="username" value="{esc(user)}"></div>
<div class="field"><label for="remote_password">Password</label>
<input id="remote_password" name="remote_password" type="password" autocomplete="new-password"
aria-describedby="password-rule"><p class="hint" id="password-rule">{MIN_PASSWORD} to {MAX_PASSWORD} bytes: a letter
or digit is one byte, an accented letter or emoji 2 to 4.</p></div>
</fieldset>
<button type="submit">Save</button>
</form>"""


def page(state: dict, report: str, keys: dict[str, tuple[str, str]], saved: dict[str, str], user: str,
         now: float, version: str, notice: str = "", errors: list[str] | None = None) -> str:
    parts = live_parts(state, keys, user, now)

    def live(pid: str, attrs: str = "") -> str:
        return f'<div id="{pid}" data-h="{digest(parts[pid])}"{attrs}>{parts[pid]}</div>'

    message = "".join(f'<p class="msg error" role="alert">{esc(e)}</p>' for e in errors or [])
    if notice:
        message += f'<p class="msg" role="status">{esc(notice)}</p>'
    report_html = markdown(report) if report.strip() else "<p>No report yet. It is written every hour.</p>"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Downloads Keeper</title><style>{CSS}</style><script src="app.js" defer></script></head>
<body>
<header class="top"><div class="wrap">
<div class="title"><h1>{ICON}Downloads Keeper</h1><span class="version">{esc(version)}</span></div>
<p class="lede">Sorts what lands in Downloads: movies to Radarr, shows to Sonarr, so they play in Jellyfin. The rest
goes to Files/.</p>
<div class="state">{live("live-status", ' aria-live="polite"')}{live("live-run")}</div>
</div></header>
<nav class="tabs" aria-label="Sections"><div class="wrap"><a href="#overview">Overview</a><a href="#activity">Activity</a>
<a href="#how">How it works</a><a href="#settings">Settings</a></div></nav>
<main class="wrap">
{message}
<section id="overview" class="panel" aria-label="Overview"><div class="cols">
<div id="needs"><h2>Needs you</h2><p class="sub">What the keeper could not do on its own, and where to fix it.</p>
{live("live-needs")}</div>
<div><h2>Apps</h2><p class="sub">Checked every {esc(every())}. <a href="#how">What each one does</a></p>
{live("live-apps")}
<h2 class="next">Latest</h2>{live("live-latest")}<p class="more-link"><a href="#activity">All activity</a></p></div>
</div></section>
<section id="activity" class="panel" aria-labelledby="activity-h"><h2 id="activity-h">Activity</h2>
<p class="sub">What it did and why, newest first. Tap a line for the reason.</p>
{live("live-activity")}</section>
<section id="how" class="panel" aria-labelledby="how-h"><h2 id="how-h">How it works</h2>
<p class="sub" id="connects">Where downloads come from, where the keeper sends them, and whether each app answers.</p>
{live("live-flow")}
<h2 class="next" id="rules">The rules it follows</h2>
{render_rules()}
<details class="report"><summary>Keeper report, as written to Downloads</summary><div class="md">{report_html}</div>
</details></section>
<section id="settings" class="panel" aria-labelledby="settings-h"><h2 id="settings-h">Settings</h2>
<p class="sub">Saved here, in the app's own data folder.</p>
{render_settings(keys, saved, user)}</section>
<footer>Downloads Keeper {esc(version)} · <a href="https://github.com/kshanxs/downloads-keeper">Source and help</a></footer>
</main></body></html>
"""


# ----------------------------------------------------------------------------- server

def version() -> str:
    try:
        return VERSION_FILE.read_text().strip()
    except OSError:
        return "dev"


CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; connect-src 'self'; form-action 'self'; "
       "frame-ancestors 'self'; base-uri 'none'")


class Handler(BaseHTTPRequestHandler):
    def inputs(self) -> tuple[dict, dict[str, str], dict[str, tuple[str, str]], str, float]:
        saved = saved_keys()
        return read_json(STATE_FILE), saved, api_keys(saved), login_user(), time.time()

    def render(self, status: int = 200, notice: str = "", errors: list[str] | None = None) -> None:
        try:
            report = REPORT_FILE.read_text()
        except OSError:
            report = ""
        state, saved, keys, user, now = self.inputs()
        self.send(status, page(state, report, keys, saved, user, now, version(), notice, errors).encode())

    def send(self, status: int, body: bytes = b"", location: str = "",
             content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        if path == "/app.js":
            return self.send(200, SCRIPT.encode(), content_type="text/javascript; charset=utf-8")
        if path == "/live":
            state, _, keys, user, now = self.inputs()
            body = json.dumps(live_json(live_parts(state, keys, user, now))).encode()
            return self.send(200, body, content_type="application/json")
        if path != "/":
            return self.send(404, b"Not found")
        self.render(notice="Saved." if query == "saved=1" else "")

    def do_POST(self) -> None:
        if self.path.partition("?")[0] != "/settings":
            return self.send(404, b"Not found")
        if not same_origin(self.headers):
            return self.send(403, b"Forbidden")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            return self.send(400, b"Bad request")
        if length > 65536:
            return self.send(413, b"Too large")
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        keys, login, errors = apply_form(form, saved_keys(), login_user())
        if errors:
            return self.render(400, errors=errors)
        atomic_write(KEYS_FILE, json.dumps(keys, indent=1) + "\n", 0o600)
        if login:
            set_login(*login)
        self.send(303, location="./?saved=1#settings")

    def log_message(self, format, *args) -> None:  # noqa: A002 (the base class's name)
        pass


def serve(port: int = PORT) -> ThreadingHTTPServer:
    """Start the page in a background thread."""
    server = ThreadingHTTPServer(("", port), Handler)
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    return server
