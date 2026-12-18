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
    if source == "qbit":
        return bool(_dict(_dict(state.get("qbit")).get(subject)).get("import"))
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
    "movie_category": "movie category", "tv_category": "TV category",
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
                f"{MEDIA.get(app, 'Media')}.",
                f"To sort it, set its category in qBittorrent to radarr (movies) or tv-sonarr (shows) and the keeper "
                f"imports it, or import it by hand in {manual} (folder /downloads/Torrents).")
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
    if d.get("source") == "qbit":
        notes = "; ".join(d.get("notes") or [])
        return (f"Imported {what} from qBittorrent into {MEDIA[app]} through {app}",
                "As a hardlink, so qBittorrent keeps seeding its files." + (f" {app} noted: {notes}." if notes else ""))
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
    "qbit_mismatch": lambda d: (
        f"Sent qBittorrent download {d['name']} to {d['app']} despite its {d['category']} category",
        f"It looked like {'a TV show' if d['app'] == 'Sonarr' else 'a movie'}, so the keeper followed what the files are."),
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
    "qbittorrent": App("qBittorrent", "Other & categorized media",
                       "For everything else, plus movies (radarr) or shows (tv-sonarr) you add by hand: the keeper hardlinks those into Media/ while qBittorrent keeps seeding.", False),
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
    kind: str = ""  # internal kind for badges and flow tracing (unmatched, qbit_unsorted, kept, app, ...)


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
                            where, "bad" if info.required else "warn", settings=True, kind="app")
        elif not info.required:
            continue
        elif s == "no_key":
            stopped = "Nothing is" if app == "radarr" else f"{info.role} are"  # without Radarr's key nothing runs
            out[app] = Need(f"{name} has no API key", f"{stopped} sorted until the keeper has it.", where, "bad",
                            settings=True, kind="app")
        elif s == "down":
            out[app] = Need(f"{name} is unreachable", f"It did not answer ({rec.get('detail') or 'no reason given'}).",
                            f"Open {name} on your Umbrel and check that it runs. The keeper tries again every minute.",
                            "bad", kind="app")
        elif s == "absent":
            out[app] = Need(f"{name} is not running", f"Umbrel has no running {name} on its network.",
                            f"Install or start {name} from the Umbrel App Store.", "bad", kind="app")
    return out


def needs_you(state: dict, now: float, exists=os.path.lexists) -> list[Need]:
    """Everything the owner has to act on, what stops the keeper first. `exists` tells whether a folder left in
    Torrents is still there (the owner may have sorted it since the last report)."""
    needs = app_needs(state)
    problems = _dict(state.get("problems"))
    if "Radarr API key" in problems:
        needs.setdefault("radarr", Need("Radarr has no API key", "Nothing is sorted until the keeper has it.",
                                        "Paste it under Settings. Radarr shows it in Settings > General.", "bad",
                                        settings=True, kind="app"))
    errors = [f"{step}: {text}" for step, text in problems.items() if step != "Radarr API key"]
    if errors:
        needs["errors"] = Need("The last run did not finish everything", "; ".join(errors),
                               "The keeper tries again on the next run. Usually an app was restarting.", kind="errors")
    looks = _dict(state.get("needs_look"))
    for key, look in sorted(looks.items(), key=lambda kv: -_dict(kv[1]).get("ts", 0)):
        if isinstance(look, dict):
            kind = str(look.get("kind") or "")
            why, fix = look_reason(kind, look)
            src = look.get("source")
            source = "qBittorrent" if src == "qbit" else "pyLoad download" if src == "loose" else "Torrent"
            needs[f"look:{key}"] = Need(str(look.get("name") or look.get("text") or key), why, fix,
                                        meta=f"{source} · {ago(look.get('ts'), now)}", kind=kind)
        elif isinstance(look, str):  # written by 1.0.x: the text says what it is
            needs[f"look:{key}"] = Need(look, "", look_reason("", {})[1], kind="legacy")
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
            meta=f"Left in Torrents · {ago(kept.get('ts'), now)}", kind="kept")
    if state.get("jellyfin_all_downloads"):
        needs["jellyfin-library"] = Need(
            "A Jellyfin library points at all of Downloads",
            "Jellyfin then also lists torrents that still seed and everything in Files/.",
            "In Jellyfin > Dashboard > Libraries, point it at Media/Movies or Media/TV.", kind="jellyfin_library")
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
:root {
  color-scheme: light dark;
  --bg: #f6f7f6; --surface: #ffffff; --surface-2: #eff1ef; --surface-hover: #e7eae7;
  --border: rgba(18, 22, 20, .10); --border-strong: rgba(18, 22, 20, .20);
  --fg: #141715; --fg-muted: #4b524e; --fg-subtle: #6c7570;
  --accent: #246a58; --accent-soft: rgba(36, 106, 88, .10); --on-accent: #ffffff;
  --good: #1f8a5b; --good-soft: rgba(31, 138, 91, .11);
  --warn: #b06d11; --warn-soft: rgba(176, 109, 17, .12);
  --bad: #c92a2a; --bad-soft: rgba(201, 42, 42, .11);
  --off: #7c8580;
  --edge-movie: #246a58; --edge-tv: #2b6cb0; --edge-other: #7c8580;
  --edge-gap: #b06d11; --edge-hourly: #6c7570;
  --sans: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --r-sm: 6px; --r-md: 10px; --r-lg: 14px;
  --shadow: 0 1px 2px rgba(0,0,0,.04), 0 4px 12px rgba(0,0,0,.03);
}
@media (prefers-color-scheme: dark) { :root {
  --bg: #111312; --surface: #181b19; --surface-2: #222624; --surface-hover: #2a2f2c;
  --border: rgba(235, 240, 237, .09); --border-strong: rgba(235, 240, 237, .18);
  --fg: #eef1ef; --fg-muted: #a6afa9; --fg-subtle: #7f8882;
  --accent: #68c3a8; --accent-soft: rgba(104, 195, 168, .14); --on-accent: #0c1f1a;
  --good: #43c588; --good-soft: rgba(67, 197, 136, .14);
  --warn: #e5a542; --warn-soft: rgba(229, 165, 66, .14);
  --bad: #f05c5c; --bad-soft: rgba(240, 92, 92, .15);
  --off: #6f7772;
  --edge-movie: #68c3a8; --edge-tv: #63b3ed; --edge-other: #7f8882;
  --edge-gap: #e5a542; --edge-hourly: #7f8882;
  --shadow: none;
} }
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; scroll-behavior: smooth; }
@media (prefers-reduced-motion: reduce) { html { scroll-behavior: auto; } }
body { margin: 0; background: var(--bg); color: var(--fg); font: 14px/1.5 var(--sans); }
a { color: var(--accent); text-underline-offset: 2px; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: var(--r-sm); }
.wrap { max-width: 1248px; margin: 0 auto; padding: 0 16px; }
.top { background: var(--surface); padding: 16px 0 12px; border-bottom: 1px solid var(--border); }
.title { display: flex; align-items: center; gap: 10px; }
h1 { display: flex; align-items: center; gap: 10px; margin: 0; font-size: 20px; font-weight: 600; line-height: 1.25; }
h1 .ac { stroke: var(--accent); }
.version { margin-left: auto; padding: 2px 8px; font: 12px/16px var(--mono); color: var(--fg-muted);
  background: var(--surface-2); border: 1px solid var(--border); border-radius: 99px; }
.lede { margin: 4px 0 0; max-width: 48rem; font-size: 13px; color: var(--fg-muted); }
.state { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 16px; margin-top: 10px; }
.overall { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 8px; margin: 0; }
.overall .headline { font-size: 15px; font-weight: 600; overflow-wrap: anywhere; }
.overall .detail { font-size: 13px; color: var(--fg-muted); }
.overall a.detail { text-decoration-color: var(--border-strong); }
.run { margin: 0; font: 12px/1.4 var(--mono); color: var(--fg-subtle); font-variant-numeric: tabular-nums; }
.dot { display: inline-block; flex: none; width: 8px; height: 8px; border-radius: 50%; background: var(--off); }
.overall .dot { align-self: center; width: 10px; height: 10px; margin-right: 2px; }
.dot.good { background: var(--good); } .dot.warn { background: var(--warn); } .dot.bad { background: var(--bad); }
.dot.off { background: transparent; box-shadow: inset 0 0 0 1.5px var(--off); }
.tabs { position: sticky; top: 0; z-index: 20; background: var(--surface); border-bottom: 1px solid var(--border);
  box-shadow: var(--shadow); }
.tabs .wrap { display: flex; align-items: center; gap: 4px; overflow-x: auto; scrollbar-width: none; }
.tabs .wrap::-webkit-scrollbar { display: none; }
.tabs a { flex: none; display: inline-flex; align-items: center; gap: 6px; min-height: 44px; padding: 8px 10px;
  font-size: 13px; font-weight: 600; color: var(--fg-muted); text-decoration: none; border-bottom: 2px solid transparent; }
.tabs a:hover, .tabs a.is-active { color: var(--fg); }
.tabs a.is-active { border-bottom-color: var(--accent); }
.nav-count { padding: 1px 6px; font: 11px/16px var(--mono); font-weight: 600; border-radius: 99px;
  background: var(--surface-2); color: var(--fg-muted); font-variant-numeric: tabular-nums; }
.nav-count[data-tone="bad"] { background: var(--bad-soft); color: var(--bad); }
.nav-count[data-tone="warn"] { background: var(--warn-soft); color: var(--warn); }
.nav-count[data-tone="good"] { background: var(--good-soft); color: var(--good); }
.nav-count[hidden] { display: none; }
main { padding-top: 20px; padding-bottom: 24px; }
.panel { scroll-margin-top: 56px; }
.panel + .panel, .top-band + .panel { margin-top: 28px; }
.sec-h { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 6px 12px; margin-bottom: 12px; }
h2 { margin: 0; font-size: 16px; font-weight: 600; line-height: 1.35; }
.sub { margin: 2px 0 0; font-size: 13px; color: var(--fg-muted); }
.msg { margin: 0 0 16px; padding: 12px 16px; background: var(--surface); border: 1px solid var(--accent);
  border-radius: var(--r-md); }
.msg.error { border-color: var(--bad); background: var(--bad-soft); }
.top-band { display: grid; gap: 24px; grid-template-columns: minmax(0, 1fr); }
.top-band .panel + .panel { margin-top: 0; }
.empty { display: grid; grid-template-columns: 8px minmax(0, 1fr); column-gap: 10px; align-items: center;
  margin: 0; padding: 11px 14px; background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--r-md); color: var(--fg-muted); font-size: 13px; }
.empty.good { background: var(--good-soft); border-color: color-mix(in srgb, var(--good) 28%, transparent); color: var(--fg); }
.needs, .now-list, .events, .rules, .fnodes, .insp-list { list-style: none; margin: 0; padding: 0; }
.needs { display: grid; gap: 8px; }
.need { background: var(--surface); border: 1px solid var(--border); border-radius: var(--r-md); box-shadow: var(--shadow); }
.need.bad { border-color: color-mix(in srgb, var(--bad) 45%, transparent); }
.need.warn { border-color: color-mix(in srgb, var(--warn) 32%, transparent); }
.need summary { position: relative; display: grid; grid-template-columns: 8px minmax(0, 1fr) 16px; column-gap: 10px;
  align-items: start; min-height: 44px; padding: 11px 14px; cursor: pointer; list-style: none; }
.need summary::-webkit-details-marker { display: none; }
.need summary .dot { margin-top: 6px; }
.need summary::after { content: ""; align-self: center; justify-self: end; width: 7px; height: 7px;
  border-right: 1.5px solid var(--fg-subtle); border-bottom: 1.5px solid var(--fg-subtle);
  transform: rotate(-45deg); transition: transform .15s ease; }
.need details[open] summary::after { transform: rotate(45deg); }
.need-title-wrap { display: grid; gap: 3px; min-width: 0; }
.need-top { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
.need h3 { margin: 0; font-size: 14px; font-weight: 600; overflow-wrap: anywhere; }
.need .meta { font: 12px/1.35 var(--mono); color: var(--fg-subtle); }
.pill { display: inline-flex; align-items: center; gap: 4px; padding: 1px 7px; font-size: 11px; font-weight: 600;
  line-height: 16px; border-radius: 99px; background: var(--surface-2); color: var(--fg-muted); }
.pill.good { background: var(--good-soft); color: var(--good); }
.pill.warn { background: var(--warn-soft); color: var(--warn); }
.pill.bad { background: var(--bad-soft); color: var(--bad); }
.pill.accent { background: var(--accent-soft); color: var(--accent); }
.need-b { padding: 0 14px 12px 32px; display: grid; gap: 8px; }
.why { margin: 0; font-size: 13px; color: var(--fg-muted); overflow-wrap: anywhere; }
.fix { margin: 0; padding: 8px 10px; font-size: 13px; background: var(--surface-2); border-radius: var(--r-sm);
  overflow-wrap: anywhere; }
.fix b { font-weight: 600; margin-right: 4px; }
.need-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.cli-cmd { padding: 3px 8px; font: 12px/1.4 var(--mono); background: var(--surface-2); border: 1px solid var(--border);
  border-radius: var(--r-sm); color: var(--fg-muted); overflow-wrap: anywhere; }
.btn-ghost { display: inline-flex; align-items: center; justify-content: center; gap: 6px; min-height: 36px;
  padding: 0 12px; font: 13px/1 var(--sans); font-weight: 600; color: var(--accent); background: var(--accent-soft);
  border: 1px solid color-mix(in srgb, var(--accent) 25%, transparent); border-radius: var(--r-sm); cursor: pointer; }
.btn-ghost:hover { background: color-mix(in srgb, var(--accent) 18%, transparent); }
.btn-sm { min-height: 30px; padding: 0 10px; font-size: 12px; }
.now-grid { display: grid; gap: 16px; grid-template-columns: minmax(0, 1fr); }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--r-md); padding: 14px 16px;
  box-shadow: var(--shadow); }
.card-h { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
.card-h h3 { margin: 0; font-size: 14px; font-weight: 600; }
.now-list { display: grid; gap: 8px; }
.now-item { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 10px;
  padding: 8px 10px; background: var(--surface-2); border-radius: var(--r-sm); }
.now-item-main { display: grid; gap: 2px; min-width: 0; flex: 1 1 180px; }
.now-item-name { font: 12px/1.35 var(--mono); color: var(--fg); overflow-wrap: anywhere; }
.now-item-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; color: var(--fg-muted); }
.idle-note { display: flex; align-items: center; gap: 8px; margin: 0; font-size: 13px; color: var(--fg-muted); }
.storage { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--border); display: grid; gap: 8px; }
.storage-bar { display: flex; height: 10px; border-radius: 99px; overflow: hidden; background: var(--surface-2); gap: 2px; }
.seg-media { background: var(--accent); } .seg-torrents { background: var(--warn); } .seg-files { background: var(--fg-subtle); }
.storage-legend { display: flex; flex-wrap: wrap; gap: 6px 14px; font: 12px/1.35 var(--mono); color: var(--fg-muted);
  font-variant-numeric: tabular-nums; }
.storage-legend span { display: inline-flex; align-items: center; gap: 6px; }
.swatch { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
.app-groups { display: grid; gap: 12px; }
.app-group-label { margin: 0 0 6px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em;
  color: var(--fg-subtle); }
.app-pills { display: flex; flex-wrap: wrap; gap: 6px; }
.app-pill { display: inline-flex; align-items: center; gap: 7px; min-height: 44px; padding: 6px 11px; font-size: 13px;
  color: var(--fg); text-decoration: none; background: var(--surface-2); border: 1px solid var(--border);
  border-radius: var(--r-sm); cursor: pointer; transition: background-color .15s ease, border-color .15s ease; }
.app-pill:hover { background: var(--surface-hover); border-color: var(--border-strong); }
.app-pill.bad { border-color: color-mix(in srgb, var(--bad) 50%, transparent); background: var(--bad-soft); }
.app-pill.warn { border-color: color-mix(in srgb, var(--warn) 45%, transparent); }
.app-pill .app-st { font-size: 12px; color: var(--fg-muted); }
.app-pill .muted { font-size: 12px; color: var(--fg-subtle); }
/* Flowchart */
.flow-toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px 16px;
  margin-bottom: 12px; }
.tracer-wrap { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; max-width: 100%; }
.tracer-wrap label { font-size: 13px; font-weight: 600; color: var(--fg-muted); }
.tracer-wrap select { min-height: 38px; flex: 1 1 220px; min-width: 0; width: 100%; max-width: 100%; padding: 0 10px; font: 13px/1.3 var(--sans); color: var(--fg);
  background: var(--surface); border: 1px solid var(--border-strong); border-radius: var(--r-sm); }
.flow-legend { display: flex; flex-wrap: wrap; gap: 6px 14px; margin: 0 0 14px; font-size: 12px; color: var(--fg-muted); }
.legend-item { display: inline-flex; align-items: center; gap: 6px; }
.legend-line { width: 20px; height: 0; border-top: 2px solid var(--edge-other); display: inline-block; }
.legend-line.movie { border-color: var(--edge-movie); }
.legend-line.tv { border-color: var(--edge-tv); }
.legend-line.other { border-color: var(--edge-other); border-top-style: dashed; }
.legend-line.gap { border-color: var(--edge-gap); border-top-style: dashed; }
.legend-line.hourly { border-color: var(--edge-hourly); border-top-style: dotted; }
.flow-shell { display: grid; gap: 16px; grid-template-columns: minmax(0, 1fr); align-items: start; }
.flow-canvas { position: relative; background: var(--surface); border: 1px solid var(--border); border-radius: var(--r-lg);
  padding: 16px; box-shadow: var(--shadow); }
.flow-edges { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 1; overflow: visible; }
.flow-edge { fill: none; stroke: var(--edge-other); stroke-width: 1.75; stroke-linecap: round; opacity: .72;
  transition: opacity .15s ease, stroke-width .15s ease; }
.flow-edge[data-kind="movie"] { stroke: var(--edge-movie); }
.flow-edge[data-kind="tv"] { stroke: var(--edge-tv); }
.flow-edge[data-kind="other"] { stroke: var(--edge-other); stroke-dasharray: 5 4; }
.flow-edge[data-kind="gap"] { stroke: var(--edge-gap); stroke-dasharray: 5 4; }
.flow-edge[data-kind="hourly"] { stroke: var(--edge-hourly); stroke-dasharray: 2 4; opacity: .35; }
.flow-edge.is-dim { opacity: .16; }
.flow-edge.is-active { opacity: 1; stroke-width: 2.75; }
.flow-grid { position: relative; z-index: 2; list-style: none; margin: 0; padding: 0; display: grid; gap: 18px;
  grid-template-columns: minmax(0, 1fr); }
.stage { min-width: 0; display: grid; gap: 8px; align-content: start; }
.stage-h { margin: 0; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em; color: var(--fg-subtle); }
.fnodes { display: grid; gap: 8px; }
.fnode { position: relative; width: 100%; min-height: 48px; padding: 10px 11px; text-align: left; font: inherit;
  color: var(--fg); background: var(--surface); border: 1px solid var(--border-strong); border-radius: var(--r-md);
  cursor: pointer; display: grid; gap: 4px; transition: border-color .15s ease, background-color .15s ease, box-shadow .15s ease; }
.fnode:hover { background: var(--surface-hover); }
.fnode.keeper { border-color: color-mix(in srgb, var(--accent) 45%, transparent); }
.fnode.is-warn { border-color: color-mix(in srgb, var(--warn) 55%, transparent); }
.fnode.is-bad { border-color: color-mix(in srgb, var(--bad) 55%, transparent); }
.fnode.is-neighbor { border-color: var(--accent); background: var(--surface-2); }
.fnode.is-selected, .fnode.is-traced { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft);
  background: var(--surface-2); }
.fnode.is-current { animation: pulse-node 1.8s ease-in-out infinite; }
@keyframes pulse-node {
  0%, 100% { box-shadow: 0 0 0 2px var(--accent-soft); }
  50% { box-shadow: 0 0 0 5px color-mix(in srgb, var(--accent) 28%, transparent); }
}
@media (prefers-reduced-motion: reduce) { .fnode.is-current { animation: none; } }
.fnode-h { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 2px 6px; }
.fnode-name { font-size: 13px; font-weight: 600; line-height: 1.3; }
.fnode-role { font-size: 11px; color: var(--fg-subtle); }
.fnode-st { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; font-size: 12px; color: var(--fg-muted); }
.fnode-st .muted { color: var(--fg-subtle); overflow-wrap: anywhere; }
.fnode-badges { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 2px; }
.fbadge { display: inline-flex; align-items: center; padding: 1px 6px; font: 11px/15px var(--mono); border-radius: 4px;
  background: var(--surface-2); color: var(--fg-muted); font-variant-numeric: tabular-nums; }
.fbadge.good { background: var(--good-soft); color: var(--good); }
.fbadge.warn { background: var(--warn-soft); color: var(--warn); }
.fbadge.bad { background: var(--bad-soft); color: var(--bad); }
.fbadge.accent { background: var(--accent-soft); color: var(--accent); }
.flow-hourly { position: relative; z-index: 2; margin-top: 16px; padding-top: 14px; border-top: 1px dashed var(--border-strong);
  display: grid; gap: 8px; }
.flow-hourly-grid { display: grid; gap: 8px; grid-template-columns: minmax(0, 1fr); }
.flow-inspector { background: var(--surface); border: 1px solid var(--border); border-radius: var(--r-lg);
  padding: 16px; box-shadow: var(--shadow); display: grid; gap: 12px; }
.insp-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }
.insp-head h3 { margin: 0; font-size: 15px; font-weight: 600; }
.insp-sub { margin: 2px 0 0; font-size: 12px; color: var(--fg-subtle); }
.insp-sec h4 { margin: 0 0 6px; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em;
  color: var(--fg-subtle); }
.insp-sec p { margin: 0; font-size: 13px; color: var(--fg-muted); }
.insp-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.insp-chip { display: inline-flex; align-items: center; min-height: 28px; padding: 2px 8px; font: 12px/1.3 var(--mono);
  background: var(--surface-2); border: 1px solid var(--border); border-radius: var(--r-sm); color: var(--fg); }
.insp-chip-btn { cursor: pointer; }
.insp-chip-btn:hover { background: var(--surface-hover); border-color: var(--border-strong); }
.insp-list { display: grid; gap: 6px; }
.insp-list li { padding: 7px 9px; background: var(--surface-2); border-radius: var(--r-sm); font-size: 12px;
  overflow-wrap: anywhere; }
.insp-trace-steps { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; }
.trace-step { padding: 3px 8px; border-radius: var(--r-sm); background: var(--surface-2); border: 1px solid var(--border); }
.trace-step.is-end { background: var(--accent-soft); border-color: var(--accent); font-weight: 600; color: var(--accent); }
.flow-docs { display: grid; gap: 12px; margin-top: 16px; grid-template-columns: minmax(0, 1fr); }
details.drawer, details.report { background: var(--surface); border: 1px solid var(--border); border-radius: var(--r-md);
  box-shadow: var(--shadow); }
details.drawer summary, details.report summary { position: relative; display: flex; align-items: center; justify-content: space-between;
  min-height: 44px; padding: 10px 16px; font-weight: 600; font-size: 14px; cursor: pointer; list-style: none; }
details.drawer summary::-webkit-details-marker, details.report summary::-webkit-details-marker { display: none; }
details.drawer summary::after, details.report summary::after { content: ""; width: 7px; height: 7px;
  border-right: 1.5px solid var(--fg-subtle); border-bottom: 1.5px solid var(--fg-subtle);
  transform: rotate(-45deg); transition: transform .15s ease; }
details.drawer[open] summary::after, details.report[open] summary::after { transform: rotate(45deg); }
.rules { padding: 0 16px 14px; display: grid; gap: 10px 24px; }
.rules li { display: grid; gap: 2px; font-size: 13px; }
.rules b { font-weight: 600; }
.rules span { color: var(--fg-muted); }
.md { padding: 0 16px 14px; font-size: 13px; overflow-x: auto; }
.md h3 { margin: 14px 0 4px; font-size: 14px; font-weight: 600; }
.md p, .md ul { margin: 4px 0; } .md ul { padding-left: 20px; } .md li { overflow-wrap: anywhere; }
.md table { border-collapse: collapse; width: 100%; }
.md th, .md td { padding: 5px 10px 5px 0; text-align: left; border-bottom: 1px solid var(--border); }
/* Activity */
.activity-controls { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 12px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; }
.chip { min-height: 36px; padding: 0 12px; font: 13px/1 var(--sans); font-weight: 600; color: var(--fg-muted);
  background: var(--surface); border: 1px solid var(--border); border-radius: 99px; cursor: pointer; }
.chip:hover { background: var(--surface-hover); color: var(--fg); }
.chip[aria-pressed="true"] { background: var(--accent); color: var(--on-accent); border-color: var(--accent); }
.day { margin: 16px 0 4px; padding-bottom: 4px; font-size: 12px; font-weight: 600; text-transform: uppercase;
  letter-spacing: .04em; color: var(--fg-subtle); border-bottom: 1px solid var(--border); }
.day:first-child { margin-top: 0; }
.events { background: var(--surface); border: 1px solid var(--border); border-radius: var(--r-md); padding: 0 14px; }
.events li { border-bottom: 1px solid var(--border); }
.events li:last-child { border-bottom: 0; }
.events li[hidden] { display: none; }
.events summary, .events .line { display: grid; grid-template-columns: 44px minmax(0, 1fr) 16px; gap: 10px; align-items: baseline;
  min-height: 44px; padding: 10px 0; }
.events summary { cursor: pointer; list-style: none; }
.events summary::-webkit-details-marker { display: none; }
.events summary::after { content: ""; align-self: center; justify-self: end; width: 6px; height: 6px;
  border-right: 1.5px solid var(--fg-subtle); border-bottom: 1.5px solid var(--fg-subtle);
  transform: rotate(-45deg); transition: transform .15s ease; }
.events details[open] summary::after { transform: rotate(45deg); }
.events time { font: 12px/1.35 var(--mono); color: var(--fg-subtle); font-variant-numeric: tabular-nums; }
.events .what { overflow-wrap: anywhere; font-size: 14px; }
.events details .why { margin: 0 0 10px 54px; font-size: 13px; color: var(--fg-muted); }
/* Settings */
.settings-grid { display: grid; gap: 16px; grid-template-columns: minmax(0, 1fr); }
.settings-card { min-width: 0; margin: 0; padding: 16px; background: var(--surface); border: 1px solid var(--border);
  border-radius: var(--r-md); box-shadow: var(--shadow); display: grid; gap: 12px; align-content: start; }
.settings-card legend { float: left; width: 100%; padding: 0; font-size: 15px; font-weight: 600; margin-bottom: 4px; }
.hint { margin: 0; font-size: 13px; color: var(--fg-muted); }
.field { display: grid; gap: 5px; }
.field-h { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
label { font-weight: 600; font-size: 13px; }
.src { font-size: 12px; color: var(--fg-muted); }
.src.missing { color: var(--bad); font-weight: 600; }
.check { margin-left: auto; font-size: 12px; font-weight: 400; color: var(--fg-muted); }
.input-row { display: flex; gap: 6px; align-items: center; }
input[type=text], input[type=password] { width: 100%; min-width: 0; height: 42px; padding: 0 12px; font: inherit; font-size: 16px;
  color: inherit; background: var(--surface-2); border: 1px solid var(--border-strong); border-radius: var(--r-sm); }
.toggle-pw { flex: none; min-height: 42px; padding: 0 12px; font: 12px/1 var(--sans); font-weight: 600; color: var(--fg-muted);
  background: var(--surface-2); border: 1px solid var(--border-strong); border-radius: var(--r-sm); cursor: pointer; }
.toggle-pw:hover { background: var(--surface-hover); color: var(--fg); }
.conn-table { width: 100%; border-collapse: collapse; font-size: 13px; background: var(--surface-2); border-radius: var(--r-sm);
  overflow: hidden; }
.conn-table th, .conn-table td { padding: 7px 10px; text-align: left; border-bottom: 1px solid var(--border); }
.conn-table tr:last-child th, .conn-table tr:last-child td { border-bottom: 0; }
.conn-table th { color: var(--fg-muted); font-weight: 500; width: 40%; }
.conn-table td { font-family: var(--mono); font-size: 12px; }
button.primary { height: 42px; padding: 0 20px; justify-self: start; font: inherit; font-weight: 600; color: var(--on-accent);
  background: var(--accent); border: 0; border-radius: var(--r-sm); cursor: pointer; }
button.primary:hover { background: color-mix(in srgb, var(--accent) 88%, var(--fg)); }
footer { margin: 32px 0 24px; font-size: 12px; color: var(--fg-subtle); }
@media (min-width: 720px) { .wrap { padding: 0 24px; } }
@media (min-width: 840px) {
  .flow-docs, .settings-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 20px; }
}
@media (min-width: 960px) {
  .top-band { grid-template-columns: minmax(0, 7fr) minmax(0, 5fr); gap: 24px; align-items: start; }
  .top-band.is-calm { grid-template-columns: minmax(0, 1fr); }
  .top-band.is-calm .now-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .flow-shell { grid-template-columns: minmax(0, 1fr) 320px; gap: 20px; }
  .flow-inspector { position: sticky; top: 60px; }
  .flow-grid { grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 20px; }
  .flow-hourly-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
}
"""

SCRIPT = """// Downloads Keeper: interactive live flowchart, inspector, activity filters, and 30s live updates.
(() => {
  const ui = { selectedNode: null, tracedItem: null, actFilter: "all", actAll: false };
  const NS = "http://www.w3.org/2000/svg";
  const mqDesktop = window.matchMedia("(min-width: 960px)");

  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };

  const getFlow = () => {
    const root = document.getElementById("flow-root");
    if (!root || !root.dataset.flow) return null;
    try { return JSON.parse(root.dataset.flow); } catch { return null; }
  };

  const placeInspector = (nodeBtn) => {
    const insp = document.getElementById("flow-inspector");
    const shell = document.getElementById("flow-shell");
    if (!insp || !shell) return;
    if (!mqDesktop.matches && nodeBtn && nodeBtn.parentNode) {
      if (nodeBtn.nextElementSibling !== insp) nodeBtn.after(insp);
    } else if (insp.parentNode !== shell) {
      shell.appendChild(insp);
    }
  };

  const drawEdges = () => {
    const data = getFlow();
    const canvas = document.getElementById("flow-canvas");
    const svg = document.getElementById("flow-edges");
    if (!data || !canvas || !svg) return;
    const box = canvas.getBoundingClientRect();
    if (!box.width || !box.height) return;
    svg.setAttribute("viewBox", `0 0 ${box.width} ${box.height}`);
    svg.textContent = "";
    const defs = document.createElementNS(NS, "defs");
    const colors = { movie: "var(--edge-movie)", tv: "var(--edge-tv)", other: "var(--edge-other)",
                     gap: "var(--edge-gap)", hourly: "var(--edge-hourly)" };
    for (const [k, color] of Object.entries(colors)) {
      const m = document.createElementNS(NS, "marker");
      m.setAttribute("id", `arr-${k}`);
      m.setAttribute("viewBox", "0 0 8 8");
      m.setAttribute("refX", "7");
      m.setAttribute("refY", "4");
      m.setAttribute("markerWidth", "6");
      m.setAttribute("markerHeight", "6");
      m.setAttribute("orient", "auto");
      const p = document.createElementNS(NS, "path");
      p.setAttribute("d", "M0,1 L7,4 L0,7 Z");
      p.setAttribute("fill", color);
      m.appendChild(p);
      defs.appendChild(m);
    }
    svg.appendChild(defs);

    const nodes = new Map();
    for (const btn of canvas.querySelectorAll(".fnode[data-node]")) {
      nodes.set(btn.dataset.node, btn.getBoundingClientRect());
    }
    const desktop = mqDesktop.matches;
    const activeNodes = new Set();
    const activeEdges = new Set();
    const trace = ui.tracedItem && data.traces ? data.traces[ui.tracedItem] : null;
    if (trace) {
      for (const nid of trace.nodes || []) activeNodes.add(nid);
      for (const eid of trace.edges || []) activeEdges.add(eid);
    } else if (ui.selectedNode) {
      activeNodes.add(ui.selectedNode);
      for (const e of data.edges || []) {
        if (e.from === ui.selectedNode || e.to === ui.selectedNode) {
          activeEdges.add(e.id);
          activeNodes.add(e.from);
          activeNodes.add(e.to);
        }
      }
    }
    const hasSelection = Boolean(trace || ui.selectedNode);

    for (const e of data.edges || []) {
      const r1 = nodes.get(e.from);
      const r2 = nodes.get(e.to);
      if (!r1 || !r2) continue;
      const isAct = activeEdges.has(e.id);
      if (e.kind === "hourly" && !desktop && !isAct) continue;
      let d = "";
      if (desktop) {
        if (e.kind === "hourly") {
          const x1 = r1.left + r1.width / 2 - box.left;
          const y1 = r1.top - box.top;
          const x2 = r2.left + r2.width / 2 - box.left;
          const y2 = r2.bottom - box.top;
          const cy = (y1 + y2) / 2;
          d = `M${x1},${y1} C${x1},${cy} ${x2},${cy} ${x2},${y2}`;
        } else if (r2.left > r1.right + 4) {
          const x1 = r1.right - box.left;
          const y1 = r1.top + r1.height / 2 - box.top;
          const x2 = r2.left - box.left;
          const y2 = r2.top + r2.height / 2 - box.top;
          const cx = (x1 + x2) / 2;
          d = `M${x1},${y1} C${cx},${y1} ${cx},${y2} ${x2},${y2}`;
        } else if (Math.abs(r1.left - r2.left) < 16) {
          const x1 = r1.right - box.left;
          const y1 = r1.top + r1.height * 0.65 - box.top;
          const x2 = r2.right - box.left;
          const y2 = r2.top + r2.height * 0.35 - box.top;
          const cx = Math.max(x1, x2) + 18;
          d = `M${x1},${y1} C${cx},${y1} ${cx},${y2} ${x2},${y2}`;
        } else {
          const x1 = r1.left + r1.width * 0.3 - box.left;
          const y1 = r1.bottom - box.top;
          const x2 = r2.right - box.left;
          const y2 = r2.top + r2.height * 0.7 - box.top;
          d = `M${x1},${y1} C${x1},${Math.max(y1, y2) + 22} ${x2 + 24},${y2} ${x2},${y2}`;
        }
      } else {
        const x1 = r1.left + r1.width / 2 - box.left;
        const y1 = r1.bottom - box.top;
        const x2 = r2.left + r2.width / 2 - box.left;
        const y2 = r2.top - box.top;
        if (y2 >= y1) {
          const cy = (y1 + y2) / 2;
          d = `M${x1},${y1} C${x1},${cy} ${x2},${cy} ${x2},${y2}`;
        } else {
          const rx = Math.max(r1.right, r2.right) - box.left + 12;
          d = `M${r1.right - box.left},${r1.top + r1.height / 2 - box.top} C${rx},${r1.top - box.top} ${rx},${r2.bottom - box.top} ${r2.right - box.left},${r2.top + r2.height / 2 - box.top}`;
        }
      }
      const path = document.createElementNS(NS, "path");
      path.setAttribute("d", d);
      path.setAttribute("data-kind", e.kind);
      path.setAttribute("marker-end", `url(#arr-${e.kind})`);
      path.classList.add("flow-edge");
      if (hasSelection) path.classList.add(isAct ? "is-active" : "is-dim");
      svg.appendChild(path);
    }
  };

  const renderInspector = () => {
    const data = getFlow();
    const insp = document.getElementById("flow-inspector");
    const clearBtn = document.getElementById("flow-clear");
    if (!data || !insp) return;
    const byId = Object.fromEntries((data.nodes || []).map((n) => [n.id, n]));
    const trace = ui.tracedItem && data.traces ? data.traces[ui.tracedItem] : null;
    if (clearBtn) clearBtn.hidden = !(ui.selectedNode || trace);

    for (const btn of document.querySelectorAll(".fnode[data-node]")) {
      const id = btn.dataset.node;
      const isSel = !trace && ui.selectedNode === id;
      const isTr = Boolean(trace && trace.nodes.includes(id));
      const isCur = Boolean(trace && trace.current === id);
      const isNbr = Boolean(!trace && ui.selectedNode && (data.edges || []).some(
        (e) => (e.from === ui.selectedNode && e.to === id) || (e.to === ui.selectedNode && e.from === id)));
      btn.classList.toggle("is-selected", isSel);
      btn.classList.toggle("is-traced", isTr);
      btn.classList.toggle("is-current", isCur);
      btn.classList.toggle("is-neighbor", isNbr && !isSel);
      btn.setAttribute("aria-pressed", isSel ? "true" : "false");
    }

    insp.textContent = "";
    if (trace) {
      placeInspector(document.querySelector(`.fnode[data-node="${CSS.escape(trace.current || trace.nodes[trace.nodes.length - 1])}"]`));
      const head = el("div", "insp-head");
      const titleWrap = el("div");
      titleWrap.append(el("h3", "", trace.name), el("p", "insp-sub", trace.summary || "Traced item"));
      const clear = el("button", "btn-ghost btn-sm", "Clear");
      clear.type = "button";
      clear.dataset.flowClear = "1";
      head.append(titleWrap, clear);
      insp.appendChild(head);

      const routeSec = el("div", "insp-sec");
      routeSec.appendChild(el("h4", "", "Route in the keeper"));
      const steps = el("div", "insp-trace-steps");
      (trace.nodes || []).forEach((nid, idx) => {
        if (idx > 0) steps.appendChild(el("span", "", "›"));
        const node = byId[nid];
        const b = el("button", "trace-step insp-chip-btn" + (nid === trace.current ? " is-end" : ""), node ? node.name : nid);
        b.type = "button";
        b.dataset.selectNode = nid;
        steps.appendChild(b);
      });
      routeSec.appendChild(steps);
      insp.appendChild(routeSec);

      if (trace.detail) {
        const det = el("div", "insp-sec");
        det.append(el("h4", "", "Current state"), el("p", "", trace.detail));
        insp.appendChild(det);
      }
      if (trace.fix) {
        const fix = el("div", "insp-sec");
        fix.append(el("h4", "", "What to do"), el("p", "", trace.fix));
        insp.appendChild(fix);
      }
      drawEdges();
      return;
    }

    const node = ui.selectedNode ? byId[ui.selectedNode] : null;
    if (!node) {
      placeInspector(null);
      const head = el("div", "insp-head");
      const tw = el("div");
      tw.append(el("h3", "", "Inspect a step"), el("p", "insp-sub", "Click, tap, or press Enter on any box."));
      head.appendChild(tw);
      insp.appendChild(head);
      const sec = el("div", "insp-sec");
      sec.append(el("h4", "", "Pipeline summary"),
                 el("p", "", "Movies and shows from Transmission, pyLoad, or qBittorrent (radarr/tv-sonarr categories) go through Radarr and Sonarr into Media/Movies and Media/TV. Other qBittorrent categories stay untouched; any uncategorized movie or show there is flagged under Needs you."));
      insp.appendChild(sec);
      if (data.alerts && data.alerts.length) {
        const al = el("div", "insp-sec");
        al.appendChild(el("h4", "", "Active flags"));
        const ul = el("ul", "insp-list");
        for (const a of data.alerts) ul.appendChild(el("li", "", a));
        al.appendChild(ul);
        insp.appendChild(al);
      }
      drawEdges();
      return;
    }

    const nodeBtn = document.querySelector(`.fnode[data-node="${CSS.escape(node.id)}"]`);
    placeInspector(nodeBtn);

    const head = el("div", "insp-head");
    const tw = el("div");
    tw.append(el("h3", "", node.name), el("p", "insp-sub", node.role));
    const close = el("button", "btn-ghost btn-sm", "Close");
    close.type = "button";
    close.dataset.flowClear = "1";
    head.append(tw, close);
    insp.appendChild(head);

    if (node.status) {
      const st = el("p", "fnode-st");
      const dotEl = el("span", `dot ${node.status.tone}`);
      dotEl.setAttribute("aria-hidden", "true");
      st.append(dotEl, el("span", "", node.status.label));
      if (node.status.detail) st.appendChild(el("span", "muted", node.status.detail));
      insp.appendChild(st);
    }

    const whatSec = el("div", "insp-sec");
    whatSec.append(el("h4", "", "What happens here"), el("p", "", node.summary));
    insp.appendChild(whatSec);

    if (node.thresholds && node.thresholds.length) {
      const th = el("div", "insp-sec");
      th.appendChild(el("h4", "", "Rules & thresholds"));
      const chips = el("div", "insp-chips");
      for (const t of node.thresholds) chips.appendChild(el("span", "insp-chip", t));
      th.appendChild(chips);
      insp.appendChild(th);
    }

    const itemsSec = el("div", "insp-sec");
    itemsSec.appendChild(el("h4", "", `Current items (${(node.items || []).length})`));
    if (node.items && node.items.length) {
      const ul = el("ul", "insp-list");
      for (const it of node.items) {
        const li = el("li");
        const row = el("div", "now-item-meta");
        row.appendChild(el("strong", "", it.name));
        if (it.meta) row.appendChild(el("span", "", it.meta));
        li.appendChild(row);
        if (it.trace) {
          const btn = el("button", "btn-ghost btn-sm", "Follow path");
          btn.type = "button";
          btn.dataset.trace = it.trace;
          li.appendChild(btn);
        }
        ul.appendChild(li);
      }
      itemsSec.appendChild(ul);
    } else {
      itemsSec.appendChild(el("p", "", "Nothing sitting at this step right now."));
    }
    insp.appendChild(itemsSec);

    if (node.events && node.events.length) {
      const evSec = el("div", "insp-sec");
      evSec.appendChild(el("h4", "", "Recent events"));
      const ul = el("ul", "insp-list");
      for (const ev of node.events) ul.appendChild(el("li", "", `${ev.time} · ${ev.what}`));
      evSec.appendChild(ul);
      insp.appendChild(evSec);
    }

    const connected = (data.edges || []).filter((e) => e.from === node.id || e.to === node.id);
    if (connected.length) {
      const connSec = el("div", "insp-sec");
      connSec.appendChild(el("h4", "", "Connected paths"));
      const chips = el("div", "insp-chips");
      for (const e of connected) {
        const otherId = e.from === node.id ? e.to : e.from;
        const other = byId[otherId];
        const dir = e.from === node.id ? "→" : "←";
        const b = el("button", "insp-chip insp-chip-btn", `${dir} ${other ? other.name : otherId} (${e.label})`);
        b.type = "button";
        b.dataset.selectNode = otherId;
        chips.appendChild(b);
      }
      connSec.appendChild(chips);
      insp.appendChild(connSec);
    }
    drawEdges();
  };

  const syncTracerSelect = () => {
    const sel = document.getElementById("flow-tracer");
    const data = getFlow();
    if (!sel || !data) return;
    const prev = ui.tracedItem || "";
    sel.textContent = "";
    sel.appendChild(el("option", "", "Choose an active item…"));
    sel.firstChild.value = "";
    const entries = Object.entries(data.traces || {});
    for (const [id, tr] of entries) {
      const opt = el("option", "", `${tr.name} (${tr.kind || "active"})`);
      opt.value = id;
      sel.appendChild(opt);
    }
    sel.value = prev && data.traces && data.traces[prev] ? prev : "";
    if (prev && !sel.value) ui.tracedItem = null;
  };

  const applyActivityFilter = () => {
    const wrap = document.getElementById("live-activity");
    const toggle = document.getElementById("activity-toggle");
    if (!wrap) return;
    let shown = 0;
    const limit = ui.actAll ? Infinity : 5;
    for (const ol of wrap.querySelectorAll("ol.events")) {
      let dayVisible = 0;
      for (const li of ol.children) {
        const target = li.firstElementChild;
        const cat = target ? target.dataset.cat || "other" : "other";
        const match = ui.actFilter === "all" || cat === ui.actFilter;
        const visible = match && shown < limit;
        li.hidden = !visible;
        if (visible) { shown++; dayVisible++; }
      }
      const dayH = ol.previousElementSibling;
      ol.hidden = dayVisible === 0;
      if (dayH && dayH.classList.contains("day")) dayH.hidden = dayVisible === 0;
    }
    if (toggle) {
      const total = wrap.querySelectorAll("ol.events > li").length;
      toggle.hidden = total <= 5;
      toggle.textContent = ui.actAll ? "Show 5" : `Show all ${total}`;
      toggle.setAttribute("aria-pressed", ui.actAll ? "true" : "false");
    }
  };

  const syncNavCounts = () => {
    const needsLive = document.getElementById("live-needs");
    const nowLive = document.getElementById("live-now");
    const band = document.querySelector(".top-band");
    const needsBadge = document.getElementById("nav-needs-count");
    const nowBadge = document.getElementById("nav-now-count");
    const needsMeta = needsLive ? needsLive.querySelector("[data-count]") : null;
    const nCount = needsMeta ? Number(needsMeta.dataset.count || 0) : 0;
    const nTone = needsMeta ? needsMeta.dataset.tone || "good" : "good";
    if (band) band.classList.toggle("is-calm", nCount === 0);
    if (needsBadge) {
      needsBadge.textContent = String(nCount);
      needsBadge.dataset.tone = nTone;
      needsBadge.hidden = nCount === 0;
    }
    const nowMeta = nowLive ? nowLive.querySelector("[data-count]") : null;
    const mCount = nowMeta ? Number(nowMeta.dataset.count || 0) : 0;
    if (nowBadge) {
      nowBadge.textContent = String(mCount);
      nowBadge.hidden = mCount === 0;
    }
  };

  const updateFlowInPlace = (htmlText) => {
    const curRoot = document.getElementById("flow-root");
    if (!curRoot) return false;
    const tpl = document.createElement("template");
    tpl.innerHTML = htmlText;
    const nextRoot = tpl.content.getElementById("flow-root");
    if (!nextRoot) return false;
    curRoot.dataset.flow = nextRoot.dataset.flow || "";
    for (const nextBtn of nextRoot.querySelectorAll(".fnode[data-node]")) {
      const curBtn = curRoot.querySelector(`.fnode[data-node="${CSS.escape(nextBtn.dataset.node)}"]`);
      if (!curBtn) return false;
      curBtn.className = nextBtn.className;
      curBtn.innerHTML = nextBtn.innerHTML;
    }
    syncTracerSelect();
    renderInspector();
    return true;
  };

  const refresh = () => {
    if (document.hidden) return;
    fetch("live", { cache: "no-store", credentials: "same-origin" })
      .then((r) => (r.ok ? r.json() : null))
      .then((parts) => {
        for (const [id, part] of Object.entries(parts || {})) {
          const box = document.getElementById(id);
          if (!box || box.dataset.h === part.h) continue;
          if (id === "live-flow" && updateFlowInPlace(part.html)) {
            box.dataset.h = part.h;
            continue;
          }
          if (box.contains(document.activeElement)) continue;
          const seen = new Map([...box.querySelectorAll("details[data-k]")].map((d) => [d.dataset.k, d.open]));
          box.innerHTML = part.html;
          box.dataset.h = part.h;
          for (const d of box.querySelectorAll("details[data-k]")) if (seen.has(d.dataset.k)) d.open = seen.get(d.dataset.k);
        }
        syncNavCounts();
        applyActivityFilter();
      })
      .catch(() => {});
  };

  document.addEventListener("click", (ev) => {
    const fnode = ev.target.closest(".fnode[data-node]");
    if (fnode) {
      const id = fnode.dataset.node;
      ui.tracedItem = null;
      ui.selectedNode = ui.selectedNode === id ? null : id;
      syncTracerSelect();
      renderInspector();
      return;
    }
    const selNode = ev.target.closest("[data-select-node]");
    if (selNode) {
      ui.tracedItem = null;
      ui.selectedNode = selNode.dataset.selectNode;
      syncTracerSelect();
      renderInspector();
      return;
    }
    const appLink = ev.target.closest(".app-pill[data-node]");
    if (appLink) {
      ev.preventDefault();
      ui.tracedItem = null;
      ui.selectedNode = appLink.dataset.node;
      syncTracerSelect();
      renderInspector();
      document.getElementById("flow")?.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    const traceBtn = ev.target.closest("[data-trace]");
    if (traceBtn) {
      ui.tracedItem = traceBtn.dataset.trace;
      ui.selectedNode = null;
      syncTracerSelect();
      renderInspector();
      document.getElementById("flow")?.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    if (ev.target.closest("[data-flow-clear]") || ev.target.id === "flow-clear") {
      ui.selectedNode = null;
      ui.tracedItem = null;
      syncTracerSelect();
      renderInspector();
      return;
    }
    const chip = ev.target.closest(".chip[data-filter]");
    if (chip) {
      ui.actFilter = chip.dataset.filter;
      for (const c of document.querySelectorAll(".chip[data-filter]")) {
        c.setAttribute("aria-pressed", c === chip ? "true" : "false");
      }
      applyActivityFilter();
      return;
    }
    if (ev.target.id === "activity-toggle") {
      ui.actAll = !ui.actAll;
      applyActivityFilter();
      return;
    }
    const pwBtn = ev.target.closest(".toggle-pw");
    if (pwBtn) {
      const inp = pwBtn.previousElementSibling;
      if (inp && inp.tagName === "INPUT") {
        const show = inp.type === "password";
        inp.type = show ? "text" : "password";
        pwBtn.textContent = show ? "Hide" : "Show";
      }
      return;
    }
    const copyBtn = ev.target.closest("[data-copy]");
    if (copyBtn && navigator.clipboard) {
      navigator.clipboard.writeText(copyBtn.dataset.copy).then(() => {
        const prev = copyBtn.textContent;
        copyBtn.textContent = "Copied";
        setTimeout(() => { copyBtn.textContent = prev; }, 1400);
      }).catch(() => {});
    }
  });

  document.addEventListener("change", (ev) => {
    if (ev.target.id === "flow-tracer") {
      ui.tracedItem = ev.target.value || null;
      if (ui.tracedItem) ui.selectedNode = null;
      renderInspector();
    }
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && (ui.selectedNode || ui.tracedItem)) {
      ui.selectedNode = null;
      ui.tracedItem = null;
      syncTracerSelect();
      renderInspector();
      return;
    }
    const fnode = ev.target.closest(".fnode[data-node]");
    if (fnode && ["ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp"].includes(ev.key)) {
      const all = [...document.querySelectorAll(".fnode[data-node]")];
      const idx = all.indexOf(fnode);
      if (idx < 0) return;
      ev.preventDefault();
      const next = (ev.key === "ArrowRight" || ev.key === "ArrowDown") ? (idx + 1) % all.length : (idx - 1 + all.length) % all.length;
      all[next].focus();
    }
  });

  if ("IntersectionObserver" in window) {
    const links = new Map([...document.querySelectorAll('.tabs a[href^="#"]')].map((a) => [a.getAttribute("href").slice(1), a]));
    const obs = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          for (const [id, link] of links) link.classList.toggle("is-active", id === entry.target.id);
        }
      }
    }, { rootMargin: "-20% 0px -65% 0px" });
    for (const id of links.keys()) {
      const sec = document.getElementById(id);
      if (sec) obs.observe(sec);
    }
  }

  const canvas = document.getElementById("flow-canvas");
  if (canvas && "ResizeObserver" in window) new ResizeObserver(drawEdges).observe(canvas);
  window.addEventListener("resize", drawEdges);
  mqDesktop.addEventListener?.("change", () => renderInspector());

  syncNavCounts();
  syncTracerSelect();
  renderInspector();
  applyActivityFilter();
  setInterval(refresh, 30000);
  document.addEventListener("visibilitychange", refresh);
})();
"""

ICON = ('<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 '
        '0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/>'
        '<path class="ac" d="M12 10v6m3-3-3 3-3-3"/></svg>')  # the app's icon: Lucide folder-down
LIVE = ("live-status", "live-run", "live-needs", "live-now", "live-apps", "live-flow", "live-activity")  # /live
ACTIVITY = 40  # events under Activity; `keeper events -n 200` has more
LATEST = 5  # initial compact Activity view count


def dot(tone: str) -> str:
    return f'<span class="dot {tone}" aria-hidden="true"></span>'


def crumbs(text: str) -> str:
    """'Radarr > Wanted > Manual Import' with arrows, escaped."""
    return esc(text).replace(" &gt; ", " › ")


def status_line(s: Status | None) -> str:
    if s is None:
        return ""
    detail = f'<span class="muted">{esc(s.detail)}</span>' if s.detail else ""
    return f'<p class="fnode-st">{dot(s.tone)}<span>{esc(s.label)}</span>{detail}</p>'


def event_category(entry: list) -> str:
    """Classify an event for Activity filter chips."""
    data = entry[2] if len(entry) > 2 and isinstance(entry[2], dict) else {}
    kind = str(data.get("kind") or "")
    if kind in ("imported", "movie_added", "show_added", "qbit_mismatch"):
        return "import"
    if kind in ("needs_look", "need_cleared", "check_failed", "unticked", "cli"):
        return "need"
    if kind in ("seed_stopped", "seed_done"):
        return "seed"
    if kind in ("settings", "client", "root_added", "root_removed", "indexer_proxy", "jellyfin_library", "state_reset"):
        return "settings"
    text = str(entry[1]).lower() if len(entry) > 1 else ""
    if "imported" in text or "sorted:" in text:
        return "import"
    if "seed" in text:
        return "seed"
    if "needs" in text or "failed" in text:
        return "need"
    return "other"


FLOW_STAGES = (
    ("sources", "1. Sources"),
    ("intake", "2. Intake & checks"),
    ("decisions", "3. Keeper & arrs"),
    ("folders", "4. Staging folders"),
    ("library", "5. Library & watch"),
)

FLOW_EDGES = (
    {"id": "e-req-bypass", "from": "jellyseerr", "to": "arr_bypass", "kind": "movie", "label": "Requested grab"},
    {"id": "e-tr-untick", "from": "transmission", "to": "untick_classify", "kind": "movie", "label": "Added by hand"},
    {"id": "e-tr-bypass", "from": "transmission", "to": "arr_bypass", "kind": "other", "label": "Tracked by arr"},
    {"id": "e-py-top", "from": "pyload", "to": "top_downloads", "kind": "other", "label": "Saves to Downloads/"},
    {"id": "e-qb-chk", "from": "qbittorrent", "to": "qbit_check", "kind": "other", "label": "Category or loose"},
    {"id": "e-byp-rad", "from": "arr_bypass", "to": "radarr", "kind": "movie", "label": "Seed limits only"},
    {"id": "e-byp-son", "from": "arr_bypass", "to": "sonarr", "kind": "tv", "label": "Seed limits only"},
    {"id": "e-uc-rad", "from": "untick_classify", "to": "radarr", "kind": "movie", "label": "Movie match"},
    {"id": "e-uc-son", "from": "untick_classify", "to": "sonarr", "kind": "tv", "label": "TV match"},
    {"id": "e-uc-other", "from": "untick_classify", "to": "torrents_other", "kind": "other", "label": "Other torrent"},
    {"id": "e-uc-needs", "from": "untick_classify", "to": "needs_node", "kind": "gap", "label": "Unmatched / error"},
    {"id": "e-top-rad", "from": "top_downloads", "to": "radarr", "kind": "movie", "label": "Movie after 30m"},
    {"id": "e-top-son", "from": "top_downloads", "to": "sonarr", "kind": "tv", "label": "TV after 30m"},
    {"id": "e-top-files", "from": "top_downloads", "to": "files_dir", "kind": "other", "label": "Other / leftovers"},
    {"id": "e-top-needs", "from": "top_downloads", "to": "needs_node", "kind": "gap", "label": "Symlinks / failed"},
    {"id": "e-qb-rad", "from": "qbit_check", "to": "radarr", "kind": "movie", "label": "radarr category (copy)"},
    {"id": "e-qb-son", "from": "qbit_check", "to": "sonarr", "kind": "tv", "label": "tv-sonarr category (copy)"},
    {"id": "e-qb-tor", "from": "qbit_check", "to": "torrents_other", "kind": "other", "label": "Other category: untouched"},
    {"id": "e-qb-needs", "from": "qbit_check", "to": "needs_node", "kind": "gap", "label": "No category movie/TV (unsorted)"},
    {"id": "e-rad-tor", "from": "radarr", "to": "torrents_movies", "kind": "movie", "label": "Torrents/Movies"},
    {"id": "e-rad-med", "from": "radarr", "to": "media_movies", "kind": "movie", "label": "ManualImport / hardlink"},
    {"id": "e-rad-needs", "from": "radarr", "to": "needs_node", "kind": "gap", "label": "Import failed / stalled"},
    {"id": "e-son-tor", "from": "sonarr", "to": "torrents_tv", "kind": "tv", "label": "Torrents/TV"},
    {"id": "e-son-med", "from": "sonarr", "to": "media_tv", "kind": "tv", "label": "sonarr_import / hardlink"},
    {"id": "e-son-needs", "from": "sonarr", "to": "needs_node", "kind": "gap", "label": "Import failed / stalled"},
    {"id": "e-tm-med", "from": "torrents_movies", "to": "media_movies", "kind": "movie", "label": "Hardlink / <=64 MB"},
    {"id": "e-tm-needs", "from": "torrents_movies", "to": "needs_node", "kind": "gap", "label": "Kept after seed"},
    {"id": "e-tt-med", "from": "torrents_tv", "to": "media_tv", "kind": "tv", "label": "Hardlink / <=64 MB"},
    {"id": "e-tt-needs", "from": "torrents_tv", "to": "needs_node", "kind": "gap", "label": "Kept after seed"},
    {"id": "e-mm-jf", "from": "media_movies", "to": "jellyfin", "kind": "movie", "label": "Plays movies"},
    {"id": "e-mt-jf", "from": "media_tv", "to": "jellyfin", "kind": "tv", "label": "Plays shows"},
    {"id": "e-hr-tr", "from": "hourly_repair", "to": "transmission", "kind": "hourly", "label": "Paths & ratio (1h)"},
    {"id": "e-hr-qb", "from": "hourly_repair", "to": "qbittorrent", "kind": "hourly", "label": "Paths, categories & TMM (1h)"},
    {"id": "e-hr-rad", "from": "hourly_repair", "to": "radarr", "kind": "hourly", "label": "Client & root (1h)"},
    {"id": "e-hr-son", "from": "hourly_repair", "to": "sonarr", "kind": "hourly", "label": "Client & root (1h)"},
    {"id": "e-hr-jf", "from": "hourly_repair", "to": "jellyfin", "kind": "hourly", "label": "Libraries check (1h)"},
    {"id": "e-rec-rad", "from": "recyclarr", "to": "radarr", "kind": "hourly", "label": "TRaSH profiles (04:30)"},
    {"id": "e-rec-son", "from": "recyclarr", "to": "sonarr", "kind": "hourly", "label": "TRaSH profiles (04:30)"},
    {"id": "e-rep-files", "from": "hourly_report", "to": "files_dir", "kind": "hourly", "label": "Space & 90d+ count (1h)"},
)


def _node_status_dict(s: Status | None) -> dict | None:
    return {"label": s.label, "tone": s.tone, "detail": s.detail} if s else None


def _edge_ids_for(path_nodes: list[str]) -> list[str]:
    pairs = set(zip(path_nodes, path_nodes[1:]))
    return [e["id"] for e in FLOW_EDGES if (e["from"], e["to"]) in pairs]


def flow_data(state: dict, keys: dict[str, tuple[str, str]], user: str, now: float) -> dict:
    """Single source of truth for the interactive flowchart, inspector, and item tracer. Never includes keys."""
    needs = needs_you(state, now)
    torrents = _dict(state.get("torrents"))
    pyload = _dict(state.get("pyload"))
    qbit_state = _dict(state.get("qbit"))
    looks = _dict(state.get("needs_look"))
    kept = _dict(state.get("kept"))
    space = {k: v for k, v in _dict(state.get("space")).items() if isinstance(v, (int, float))}
    old_files = state.get("old_files") if isinstance(state.get("old_files"), int) else 0
    fixes = state.get("fixes") if isinstance(state.get("fixes"), list) else []
    last = state.get("last_run")

    ev_rows = []
    for e in events(state)[:ACTIVITY]:
        what, why = sentence(e)
        d = e[2] if len(e) > 2 and isinstance(e[2], dict) else {}
        t = time.localtime(e[0])
        ev_rows.append({"time": time.strftime("%H:%M", t), "what": what, "why": why, "kind": str(d.get("kind") or ""),
                        "app": str(d.get("app") or "")})

    def recent(*kinds: str, app: str = "") -> list[dict]:
        out = []
        for ev in ev_rows:
            if ev["kind"] in kinds and (not app or ev["app"].lower() == app.lower()):
                out.append({"time": ev["time"], "what": ev["what"]})
                if len(out) >= 3:
                    break
        return out

    # Categorize live records once
    active_torrents = {h: r for h, r in torrents.items() if isinstance(r, dict)}
    radarr_grabs = [(h, r) for h, r in active_torrents.items() if r.get("status") == "radarr"]
    movie_torrents = [(h, r) for h, r in active_torrents.items() if r.get("status") in ("movie", "look")]
    tv_torrents = [(h, r) for h, r in active_torrents.items() if r.get("status") == "tv"]
    other_torrents = [(h, r) for h, r in active_torrents.items() if r.get("status") == "other"]
    importing_torrents = [(h, r) for h, r in active_torrents.items() if isinstance(r.get("import"), dict)]
    active_qbit = {h: r for h, r in qbit_state.items() if isinstance(r, dict)}
    qbit_importing = [(h, r) for h, r in active_qbit.items() if isinstance(r.get("import"), dict)]
    active_pyload = [(name, j) for name, j in pyload.items() if isinstance(j, dict) and "failed" not in j]
    qbit_looks = [(k, d) for k, d in looks.items() if isinstance(d, dict) and d.get("kind") == "qbit_unsorted"]
    radarr_needs = [n for n in needs if "Radarr" in n.title or "Radarr" in n.fix]
    sonarr_needs = [n for n in needs if "Sonarr" in n.title or "Sonarr" in n.fix]
    unticked_recent = sum(1 for ev in ev_rows if ev["kind"] == "unticked")
    radarr_importing = [r for _, r in importing_torrents + qbit_importing if _dict(r.get("import")).get("app", "Radarr") == "Radarr"]
    sonarr_importing = [r for _, r in importing_torrents + qbit_importing if _dict(r.get("import")).get("app") == "Sonarr"]
    radarr_pyload = [(n, j) for n, j in active_pyload if j.get("app", "Radarr") == "Radarr"]
    sonarr_pyload = [(n, j) for n, j in active_pyload if j.get("app") == "Sonarr"]

    traces = {}
    for h, r in active_torrents.items():
        st_kind = str(r.get("status") or "")
        name = str(r.get("name") or h)
        if st_kind == "radarr":
            p = ["jellyseerr", "arr_bypass", "transmission", "torrents_movies"]
            cur, kind = "arr_bypass", "Requested grab"
        elif st_kind == "other":
            p = ["transmission", "untick_classify", "torrents_other"]
            cur, kind = "torrents_other", "Other torrent"
        elif st_kind == "look" or h in looks:
            p = ["transmission", "untick_classify", "radarr", "needs_node"]
            cur, kind = "needs_node", "Needs look"
        elif st_kind == "tv":
            p = ["transmission", "untick_classify", "sonarr", "torrents_tv"] + (["media_tv", "jellyfin"] if r.get("import") else [])
            cur, kind = ("sonarr" if r.get("import") else "torrents_tv"), "TV torrent"
        elif st_kind == "done":
            is_tv_item = bool(r.get("series"))
            p = ["transmission", "untick_classify", "sonarr" if is_tv_item else "radarr",
                 "media_tv" if is_tv_item else "media_movies", "jellyfin"]
            cur, kind = "jellyfin", "Imported"
        else:
            p = ["transmission", "untick_classify", "radarr", "torrents_movies"] + (["media_movies", "jellyfin"] if r.get("import") else [])
            cur, kind = ("radarr" if r.get("import") else "torrents_movies"), "Movie torrent"
        traces[f"torrent:{h}"] = {
            "id": f"torrent:{h}", "name": name, "kind": kind,
            "nodes": p, "edges": _edge_ids_for(p), "current": cur,
            "summary": f"{kind} in Transmission",
            "detail": f"Status: {st_kind}" + (f" · importing via {_dict(r.get('import')).get('app')}" if r.get("import") else ""),
            "fix": "",
        }

    for name, j in pyload.items():
        if not isinstance(j, dict):
            continue
        app = str(j.get("app") or "Radarr")
        app_id = "sonarr" if app == "Sonarr" else "radarr"
        med_id = "media_tv" if app == "Sonarr" else "media_movies"
        if "failed" in j or name in looks:
            p = ["pyload", "top_downloads", app_id, "needs_node"]
            cur, kind = "needs_node", "pyLoad failed"
            det = f"Import failed: {j.get('failed') or 'see Needs you'}"
        else:
            p = ["pyload", "top_downloads", app_id, med_id]
            cur, kind = app_id, "pyLoad importing"
            det = f"{app} is importing ({ago(j.get('posted'), now)})"
        traces[f"pyload:{name}"] = {
            "id": f"pyload:{name}", "name": name, "kind": kind,
            "nodes": p, "edges": _edge_ids_for(p), "current": cur,
            "summary": f"{kind} ({app})", "detail": det, "fix": "",
        }

    for h, r in active_qbit.items():
        st_kind = str(r.get("status") or "")
        name = str(r.get("name") or h)
        if st_kind == "other":
            p = ["qbittorrent", "qbit_check", "torrents_other"]
            cur, kind = "torrents_other", "qBittorrent other"
        elif st_kind == "look" or f"qbit:{h}" in looks:
            app_id = "sonarr" if _dict(looks.get(f"qbit:{h}")).get("app") == "Sonarr" else "radarr"
            p = ["qbittorrent", "qbit_check", app_id, "needs_node"]
            cur, kind = "needs_node", "Needs look"
        elif st_kind == "tv":
            p = ["qbittorrent", "qbit_check", "sonarr"] + (["media_tv", "jellyfin"] if r.get("import") else [])
            cur, kind = "sonarr", "qBittorrent TV"
        elif st_kind == "done":
            is_tv_item = bool(r.get("series"))
            p = ["qbittorrent", "qbit_check", "sonarr" if is_tv_item else "radarr",
                 "media_tv" if is_tv_item else "media_movies", "jellyfin"]
            cur, kind = "jellyfin", "Imported"
        else:
            p = ["qbittorrent", "qbit_check", "radarr"] + (["media_movies", "jellyfin"] if r.get("import") else [])
            cur, kind = "radarr", "qBittorrent movie"
        traces[f"qbit:{h}"] = {
            "id": f"qbit:{h}", "name": name, "kind": kind,
            "nodes": p, "edges": _edge_ids_for(p), "current": cur,
            "summary": f"{kind} in qBittorrent",
            "detail": f"Status: {st_kind}" + (f" · importing via {_dict(r.get('import')).get('app')}" if r.get("import") else ""),
            "fix": "",
        }

    for key, d in looks.items():
        if not isinstance(d, dict):
            continue
        lkind = str(d.get("kind") or "")
        why, fix = look_reason(lkind, d)
        name = str(d.get("name") or key)
        src = d.get("source")
        app = str(d.get("app") or "Radarr")
        app_id = "sonarr" if app == "Sonarr" else "radarr"
        if lkind == "qbit_unsorted":
            p = ["qbittorrent", "qbit_check", "needs_node"]
            kind_lbl = "qBittorrent unsorted"
        elif src == "loose":
            mid = "files_dir" if str(d.get("path") or "").startswith("Files/") else app_id
            p = ["pyload", "top_downloads", mid, "needs_node"]
            kind_lbl = f"pyLoad · {lkind}"
        elif src == "qbit":
            mid = [app_id] if lkind in ("import_failed", "add_failed", "still_importing") else []
            p = ["qbittorrent", "qbit_check"] + mid + ["needs_node"]
            kind_lbl = f"qBittorrent · {lkind}"
        else:
            mid = [app_id] if lkind in ("import_failed", "add_failed", "still_importing") else []
            p = ["transmission", "untick_classify"] + mid + ["needs_node"]
            kind_lbl = f"Torrent · {lkind}"
        traces[f"look:{key}"] = {
            "id": f"look:{key}", "name": name, "kind": kind_lbl,
            "nodes": p, "edges": _edge_ids_for(p), "current": "needs_node",
            "summary": f"Stopped at Needs you ({kind_lbl})", "detail": why, "fix": fix,
        }

    for key, krec in kept.items():
        if not isinstance(krec, dict):
            continue
        folder = "torrents_tv" if "/TV" in str(krec.get("path") or "") else "torrents_movies"
        p = ["transmission", folder, "needs_node"]
        traces[f"kept:{key}"] = {
            "id": f"kept:{key}", "name": str(krec.get("name") or key), "kind": "Kept after seed",
            "nodes": p, "edges": _edge_ids_for(p), "current": "needs_node",
            "summary": "Kept in Torrents/ after seeding",
            "detail": f"{plural(len(krec.get('files') or []), 'file')} lacked a copy in Media/.",
            "fix": f"Open Downloads/{short(str(krec.get('path') or ''))}, keep what you need and delete the rest.",
        }

    def tr_items(pairs, prefix="torrent"):
        return [{"name": str(r.get("name") or h), "meta": ago(r.get("ts"), now), "trace": f"{prefix}:{h}"}
                for h, r in pairs[:8]]

    phone = phone_status(user)
    recyc = recyclarr_status(keys)
    needs_tone = "bad" if any(n.tone == "bad" for n in needs) else "warn" if needs else "good"
    prowlarr_st = app_status("prowlarr", state)

    nodes = [
        # Column 1: Sources
        {
            "id": "jellyseerr", "stage": "sources", "name": "Requests", "role": "Radarr · Sonarr · Jellyseerr",
            "status": _node_status_dict(app_status("jellyseerr", state)),
            "badges": ([{"text": f"{len(radarr_grabs)} grabbed", "tone": "accent"}] if radarr_grabs else []),
            "summary": FLOW_APPS["jellyseerr"].use,
            "thresholds": ["Searches & grabs bypass sorting", "Seed limits still applied"],
            "items": tr_items(radarr_grabs), "events": [],
        },
        {
            "id": "transmission", "stage": "sources", "name": "Transmission", "role": "Movie & TV torrents",
            "status": _node_status_dict(app_status("transmission", state)),
            "badges": [{"text": f"Phone :9092 ({'on' if user else 'off'})", "tone": phone.tone}]
            + ([{"text": f"{len(active_torrents)} tracked", "tone": "accent"}] if active_torrents else []),
            "summary": FLOW_APPS["transmission"].use,
            "thresholds": [f"Seed limit {seeding()}", "Phone RPC :9092 /transmission/rpc"],
            "items": tr_items(list(active_torrents.items())), "events": recent("movie_added", "show_added", "seed_done"),
        },
        {
            "id": "pyload", "stage": "sources", "name": "pyLoad", "role": "Direct downloads",
            "status": _node_status_dict(app_status("pyload", state)),
            "badges": ([{"text": f"{len(active_pyload)} active", "tone": "accent"}] if active_pyload else []),
            "summary": FLOW_APPS["pyload"].use,
            "thresholds": ["Saves to top of Downloads/", "30 min quiet timer"],
            "items": [{"name": n, "meta": str(j.get("app") or ""), "trace": f"pyload:{n}"} for n, j in active_pyload[:8]],
            "events": recent("imported", "to_files"),
        },
        {
            "id": "qbittorrent", "stage": "sources", "name": "qBittorrent", "role": "Other & categorized media",
            "status": _node_status_dict(app_status("qbittorrent", state)),
            "badges": ([{"text": f"{len(active_qbit)} tracked", "tone": "accent"}] if active_qbit else [])
            + ([{"text": f"{len(qbit_looks)} unsorted", "tone": "warn"}] if qbit_looks else []),
            "summary": FLOW_APPS["qbittorrent"].use,
            "thresholds": ["radarr/tv-sonarr imported by copy", "Other categories stay untouched"],
            "items": tr_items(list(active_qbit.items()), "qbit")
            + [{"name": str(d.get("name") or k), "meta": "No category", "trace": f"look:{k}"}
               for k, d in qbit_looks[:8]],
            "events": recent("imported", "qbit_mismatch"),
        },
        # Column 2: Intake & checks
        {
            "id": "arr_bypass", "stage": "intake", "name": "Grabbed bypass", "role": "radarr_grabbed",
            "status": None,
            "badges": [{"text": f"{len(radarr_grabs)} bypassed", "tone": "accent" if radarr_grabs else "off"}],
            "summary": "Torrents grabbed by Radarr, Sonarr, or Jellyseerr are already tracked by the arr app. The keeper only applies seeding limits.",
            "thresholds": [f"Seed limit {seeding()}"],
            "items": tr_items(radarr_grabs), "events": [],
        },
        {
            "id": "untick_classify", "stage": "intake", "name": "Untick & Classify", "role": "Malware guard + TMDB",
            "status": None,
            "badges": [{"text": f"{len(active_torrents)} tracked", "tone": "accent" if active_torrents else "off"}]
            + ([{"text": f"{unticked_recent} unticked", "tone": "warn"}] if unticked_recent else []),
            "summary": "Unticks executables (.exe, .msi, .bat, .scr) in new Transmission torrents, then classifies video files via Sonarr parser or Radarr TMDB lookup.",
            "thresholds": ["Executables unticked on metadata", "1080p vs 2160p/4K profile"],
            "items": tr_items(movie_torrents + tv_torrents), "events": recent("unticked", "movie_added", "show_added"),
        },
        {
            "id": "top_downloads", "stage": "intake", "name": "Top of Downloads/", "role": "30m quiet check",
            "status": None,
            "badges": ([{"text": f"{len(active_pyload)} importing", "tone": "accent"}] if active_pyload else []),
            "summary": "Scans loose items at the top of Downloads/ once untouched for 30 minutes. Skips anything held by a torrent or containing symlinks.",
            "thresholds": ["30 min quiet window", "No symlinks imported"],
            "items": [{"name": n, "meta": "pyLoad", "trace": f"pyload:{n}"} for n, _ in active_pyload[:8]],
            "events": recent("to_files", "imported"),
        },
        {
            "id": "qbit_check", "stage": "intake", "name": "qBittorrent check", "role": "Category vs loose",
            "status": _node_status_dict(Status(f"{plural(len(qbit_looks), 'unsorted item')}", "warn")
                                        if qbit_looks else Status("No unsorted media", "good")),
            "badges": [{"text": f"{len(qbit_looks)} no-category", "tone": "warn" if qbit_looks else "good"}],
            "summary": "Finished torrents in radarr or tv-sonarr are hardlinked into Media/ through Radarr or Sonarr while qBittorrent keeps seeding. Other categories stay untouched. Finished movies or shows with no category sit loose in Torrents/ and are flagged under Needs you.",
            "thresholds": ["Imports radarr/tv-sonarr by copy", "Never pauses, moves or removes qBit torrents", "Flags kind: qbit_unsorted"],
            "items": tr_items(list(active_qbit.items()), "qbit")
            + [{"name": str(d.get("name") or k), "meta": str(d.get("app") or ""), "trace": f"look:{k}"}
               for k, d in qbit_looks[:8]],
            "events": recent("needs_look", "qbit_mismatch"),
        },
        # Column 3: Keeper & arrs
        {
            "id": "radarr", "stage": "decisions", "name": "Radarr", "role": "Movies",
            "status": _node_status_dict(app_status("radarr", state)),
            "badges": [{"text": f"{len(radarr_importing) + len(radarr_pyload)} importing",
                        "tone": "accent" if (radarr_importing or radarr_pyload) else "off"}]
            + ([{"text": f"{len(radarr_needs)} waiting", "tone": "warn"}] if radarr_needs else []),
            "summary": FLOW_APPS["radarr"].use + f" Waits {plural(round(RADARR_GRACE / 60), 'minute')} after finish, then triggers ManualImport.",
            "thresholds": [f"{plural(round(RADARR_GRACE / 60), 'minute')} grace", f"Stall warning > {round(IMPORT_NOTE / 60)}m"],
            "items": [{"name": str(r.get("name") or h), "meta": "Importing", "trace": f"torrent:{h}"}
                      for h, r in importing_torrents if _dict(r.get("import")).get("app", "Radarr") == "Radarr"]
            + [{"name": str(r.get("name") or h), "meta": "qBittorrent", "trace": f"qbit:{h}"}
               for h, r in qbit_importing if _dict(r.get("import")).get("app", "Radarr") == "Radarr"]
            + [{"name": n, "meta": "pyLoad", "trace": f"pyload:{n}"} for n, _ in radarr_pyload],
            "events": recent("imported", "movie_added", app="Radarr"),
        },
        {
            "id": "sonarr", "stage": "decisions", "name": "Sonarr", "role": "Shows",
            "status": _node_status_dict(app_status("sonarr", state)),
            "badges": [{"text": f"{len(sonarr_importing) + len(sonarr_pyload)} importing",
                        "tone": "accent" if (sonarr_importing or sonarr_pyload) else "off"}]
            + ([{"text": f"{len(sonarr_needs)} waiting", "tone": "warn"}] if sonarr_needs else []),
            "summary": FLOW_APPS["sonarr"].use + f" Waits {plural(round(RADARR_GRACE / 60), 'minute')} after finish, then triggers sonarr_import.",
            "thresholds": [f"{plural(round(RADARR_GRACE / 60), 'minute')} grace", f"Stall warning > {round(IMPORT_NOTE / 60)}m"],
            "items": [{"name": str(r.get("name") or h), "meta": "Importing", "trace": f"torrent:{h}"}
                      for h, r in importing_torrents if _dict(r.get("import")).get("app") == "Sonarr"]
            + [{"name": str(r.get("name") or h), "meta": "qBittorrent", "trace": f"qbit:{h}"}
               for h, r in qbit_importing if _dict(r.get("import")).get("app") == "Sonarr"]
            + [{"name": n, "meta": "pyLoad", "trace": f"pyload:{n}"} for n, _ in sonarr_pyload],
            "events": recent("imported", "show_added", app="Sonarr"),
        },
        {
            "id": "needs_node", "stage": "decisions", "name": "Needs you", "role": "Manual review",
            "status": _node_status_dict(Status(f"{plural(len(needs), 'item')}", needs_tone)
                                        if needs else Status("All clear", "good")),
            "badges": [{"text": f"{len(needs)} open", "tone": needs_tone}]
            + ([{"text": f"{len(qbit_looks)} qBit", "tone": "warn"}] if qbit_looks else []),
            "summary": "Collects stoppers (unreachable apps, missing keys), unmatched/failed imports, symlinks, kept files after seeding, and unsorted qBittorrent movies or shows.",
            "thresholds": ["Clears automatically when sorted or gone", "Manage via keeper CLI or Manual Import"],
            "items": [{"name": n.title, "meta": n.meta or n.tone,
                       "trace": n.key if n.key.startswith(("look:", "kept:")) else ""} for n in needs[:8]],
            "events": recent("needs_look", "need_cleared"),
        },
        # Column 4: Staging folders
        {
            "id": "torrents_movies", "stage": "folders", "name": "Torrents/Movies", "role": "Seeding movies",
            "status": None,
            "badges": [{"text": f"{len(movie_torrents)} seeding", "tone": "accent" if movie_torrents else "off"}]
            + ([{"text": f"{len(kept)} kept", "tone": "warn"}] if kept else []),
            "summary": "Movie torrents from Transmission (after Torrents/_incomplete/). Radarr hardlinks from here; files without a library copy stay after seeding.",
            "thresholds": [f"Seeds until {seeding()}", "<=64 MB byte check before delete"],
            "items": tr_items(movie_torrents) + [
                {"name": str(krec.get("name") or k), "meta": "Kept after seed", "trace": f"kept:{k}"}
                for k, krec in kept.items() if "/TV" not in str(_dict(krec).get("path") or "")],
            "events": recent("seed_stopped", "seed_done"),
        },
        {
            "id": "torrents_tv", "stage": "folders", "name": "Torrents/TV", "role": "Seeding shows",
            "status": None,
            "badges": [{"text": f"{len(tv_torrents)} seeding", "tone": "accent" if tv_torrents else "off"}],
            "summary": "TV torrents from Transmission. Sonarr hardlinks episodes from here; unimported files stay after seeding.",
            "thresholds": [f"Seeds until {seeding()}", "<=64 MB byte check before delete"],
            "items": tr_items(tv_torrents),
            "events": recent("seed_stopped", "seed_done"),
        },
        {
            "id": "torrents_other", "stage": "folders", "name": "Torrents/", "role": "Untouched & loose",
            "status": None,
            "badges": ([{"text": human(space["Torrents"]), "tone": "off"}] if "Torrents" in space else [])
            + ([{"text": f"{len(other_torrents)} other", "tone": "off"}] if other_torrents else [])
            + ([{"text": f"{len(qbit_looks)} loose qBit", "tone": "warn"}] if qbit_looks else []),
            "summary": "Holds non-media Transmission torrents, other-category qBittorrent torrents (untouched), and any uncategorized qBittorrent downloads.",
            "thresholds": ["Skipped by tidy()", "Never moved by keeper"],
            "items": tr_items(other_torrents) + [
                {"name": str(d.get("name") or k), "meta": "qBit no category", "trace": f"look:{k}"}
                for k, d in qbit_looks[:6]],
            "events": [],
        },
        {
            "id": "files_dir", "stage": "folders", "name": "Files/", "role": "Everything else",
            "status": None,
            "badges": ([{"text": human(space["Files"]), "tone": "off"}] if "Files" in space else [])
            + ([{"text": f"{old_files} aged 90d+", "tone": "warn" if old_files else "off"}] if old_files else []),
            "summary": "Non-media pyLoad downloads and leftovers after an import (.nfo, notes, photos). Report lists items untouched for 90+ days.",
            "thresholds": ["Moved after 30m quiet", "90+ days flagged in report"],
            "items": [], "events": recent("to_files"),
        },
        # Column 5: Library & watch
        {
            "id": "media_movies", "stage": "library", "name": "Media/Movies", "role": "Radarr library",
            "status": None,
            "badges": ([{"text": f"Media {human(space['Media'])}", "tone": "good"}] if "Media" in space else []),
            "summary": "Movies organized as Title (Year) [tmdbid-N]/. Hardlinked with Torrents/Movies so seeding takes space once.",
            "thresholds": ["Created automatically if missing", "Symlinks never count as copies"],
            "items": [], "events": recent("imported", app="Radarr"),
        },
        {
            "id": "media_tv", "stage": "library", "name": "Media/TV", "role": "Sonarr library",
            "status": None,
            "badges": [],
            "summary": "Shows organized by season folders. Hardlinked with Torrents/TV so seeding episodes take space once.",
            "thresholds": ["Created automatically if missing", "Symlinks never count as copies"],
            "items": [], "events": recent("imported", app="Sonarr"),
        },
        {
            "id": "jellyfin", "stage": "library", "name": "Jellyfin", "role": "Playback",
            "status": _node_status_dict(app_status("jellyfin", state)),
            "badges": ([{"text": "Whole Downloads lib!", "tone": "bad"}] if state.get("jellyfin_all_downloads") else []),
            "summary": FLOW_APPS["jellyfin"].use,
            "thresholds": ["Library must point at Media/Movies & Media/TV", "Never point at all of Downloads/"],
            "items": [], "events": recent("jellyfin_library"),
        },
        # Hourly loop rail
        {
            "id": "hourly_repair", "stage": "hourly", "name": "Settings Repair (1h)", "role": "Hourly + Prowlarr",
            "status": _node_status_dict(prowlarr_st),
            "badges": ([{"text": f"Last fix {ago(fixes[-1][0], now)}", "tone": "good"}] if fixes else [])
            + ([{"text": "FlareSolverr proxy", "tone": "warn"}] if state.get("indexer_proxy") else [])
            + ([{"text": "Jellyfin lib warning", "tone": "bad"}] if state.get("jellyfin_all_downloads") else []),
            "summary": "Restores drifted Transmission/qBittorrent paths, categories & ratios, Radarr/Sonarr download clients & root folders, checks Prowlarr for FlareSolverr, and checks Jellyfin libraries.",
            "thresholds": ["Runs every hour (1m retry if app down)", "Enables Transmission, disables qBit in arrs"],
            "items": [{"name": str(t), "meta": ago(ts, now), "trace": ""} for ts, t in fixes[-3:] if isinstance(ts, (int, float))],
            "events": recent("settings", "client", "root_added", "root_removed", "indexer_proxy", "jellyfin_library"),
        },
        {
            "id": "recyclarr", "stage": "hourly", "name": "Recyclarr (04:30)", "role": "TRaSH quality profiles",
            "status": _node_status_dict(recyc),
            "badges": [{"text": "04:30 daily", "tone": recyc.tone}],
            "summary": "Part of Downloads Keeper. Syncs TRaSH Guides profiles (HD/UHD Bluray + WEB, WEB-1080p/2160p) and Jellyfin naming into Radarr and Sonarr.",
            "thresholds": ["Config: recyclarr/recyclarr.yml", "Secrets synced automatically"],
            "items": [], "events": [],
        },
        {
            "id": "hourly_report", "stage": "hourly", "name": "Report & Space (1h)", "role": "Keeper report.md",
            "status": _node_status_dict(Status(f"Ran {ago(last, now)}", "bad" if isinstance(last, (int, float)) and last and now - last > STALE else "good")
                                        if isinstance(last, (int, float)) and last else Status("Not run yet", "off")),
            "badges": ([{"text": f"{len(space)} folders measured", "tone": "off"}] if space else [])
            + ([{"text": f"{old_files} aged 90d+", "tone": "warn"}] if old_files else []),
            "summary": "Writes Keeper report.md into Downloads/ and the app's own data folder, measures Media/Torrents/Files sizes, and counts items in Files/ untouched 90+ days.",
            "thresholds": ["Hourly clock", "90-day age threshold for Files/"],
            "items": [{"name": f"{k}: {human(v)}", "meta": "Disk usage", "trace": ""} for k, v in space.items()],
            "events": [],
        },
    ]

    alerts = []
    if qbit_looks:
        alerts.append(f"{plural(len(qbit_looks), 'qBittorrent movie or show')} sitting unsorted in Torrents/.")
    if state.get("indexer_proxy"):
        alerts.append("Prowlarr has an indexer proxy (FlareSolverr) enabled.")
    if state.get("jellyfin_all_downloads"):
        alerts.append("A Jellyfin library points at all of Downloads.")
    for step, err in _dict(state.get("problems")).items():
        alerts.append(f"{step}: {err}")

    return {"nodes": nodes, "edges": list(FLOW_EDGES), "traces": traces, "alerts": alerts}


def render_flow(state: dict, keys: dict[str, tuple[str, str]], user: str, now: float) -> str:
    """Unified responsive flowchart (5 columns on desktop, vertical lanes on phones) with embedded JSON state."""
    data = flow_data(state, keys, user, now)
    by_stage = {sid: [] for sid, _ in FLOW_STAGES}
    hourly_nodes = []
    for node in data["nodes"]:
        if node["stage"] == "hourly":
            hourly_nodes.append(node)
        else:
            by_stage[node["stage"]].append(node)

    def render_node(n: dict) -> str:
        st = n["status"]
        st_html = ""
        if st:
            det = f'<span class="muted">{esc(st["detail"])}</span>' if st.get("detail") else ""
            st_html = f'<span class="fnode-st">{dot(st["tone"])}<span>{esc(st["label"])}</span>{det}</span>'
        badges_html = "".join(f'<span class="fbadge {esc(b["tone"])}">{esc(b["text"])}</span>' for b in n["badges"])
        badges_wrap = f'<span class="fnode-badges">{badges_html}</span>' if badges_html else ""
        cls = "fnode"
        if n["id"] in ("untick_classify", "hourly_repair", "hourly_report"):
            cls += " keeper"
        if st and st["tone"] in ("warn", "bad"):
            cls += f' is-{st["tone"]}'
        elif any(b["tone"] == "warn" for b in n["badges"]):
            cls += " is-warn"
        return (f'<button type="button" class="{cls}" data-node="{esc(n["id"])}" aria-pressed="false" '
                f'aria-controls="flow-inspector"><span class="fnode-h"><span class="fnode-name">{esc(n["name"])}'
                f'</span><span class="fnode-role">{esc(n["role"])}</span></span>{st_html}{badges_wrap}</button>')

    cols = "".join(
        f'<li class="stage" data-stage="{esc(sid)}"><h3 class="stage-h">{esc(title)}</h3><ul class="fnodes">'
        + "".join(f"<li>{render_node(n)}</li>" for n in by_stage[sid])
        + "</ul></li>" for sid, title in FLOW_STAGES)
    hourly_html = (
        '<div class="flow-hourly"><h3 class="stage-h">Hourly loop &amp; profiles</h3><div class="flow-hourly-grid">'
        + "".join(render_node(n) for n in hourly_nodes) + "</div></div>"
    )
    opts = "".join(f'<option value="{esc(tid)}">{esc(tr["name"])} ({esc(tr["kind"])})</option>'
                   for tid, tr in data["traces"].items())
    payload = esc(json.dumps(data, separators=(",", ":")))
    return (
        f'<div id="flow-root" data-flow="{payload}">'
        '<div class="flow-toolbar">'
        '<div class="tracer-wrap"><label for="flow-tracer">Follow an item</label>'
        f'<select id="flow-tracer"><option value="">Choose an active item…</option>{opts}</select>'
        '<button type="button" class="btn-ghost btn-sm" id="flow-clear" hidden>Clear selection</button></div>'
        '</div>'
        '<div class="flow-legend" aria-label="Flow edge legend">'
        '<span class="legend-item"><span class="legend-line movie"></span>Movies (Radarr)</span>'
        '<span class="legend-item"><span class="legend-line tv"></span>TV (Sonarr)</span>'
        '<span class="legend-item"><span class="legend-line other"></span>Other / untouched category</span>'
        '<span class="legend-item"><span class="legend-line gap"></span>Unsorted / Needs you</span>'
        '<span class="legend-item"><span class="legend-line hourly"></span>Hourly loop</span>'
        '</div>'
        '<div id="flow-shell" class="flow-shell">'
        '<div id="flow-canvas" class="flow-canvas">'
        '<svg id="flow-edges" class="flow-edges" aria-hidden="true"></svg>'
        f'<ol class="flow-grid">{cols}</ol>{hourly_html}'
        '</div>'
        '<aside id="flow-inspector" class="flow-inspector" aria-live="polite">'
        '<div class="insp-head"><div><h3>Inspect a step</h3>'
        '<p class="insp-sub">Click, tap, or press Enter on any box in the flowchart.</p></div></div>'
        '<div class="insp-sec"><h4>How it works</h4>'
        '<p>Movies and shows from Transmission, pyLoad, or qBittorrent (radarr/tv-sonarr) go through Radarr and Sonarr into Media/. '
        'Other qBittorrent categories stay untouched; uncategorized movies or shows there are flagged under Needs you.</p></div>'
        '</aside>'
        '</div></div>'
    )


NEED_BADGES = {
    "unmatched": "Unmatched",
    "add_failed": "Add failed",
    "import_failed": "Import failed",
    "symlinks": "Symlinks",
    "still_importing": "Still importing",
    "qbit_unsorted": "Unsorted in Torrents/",
    "kept": "Kept in Torrents/",
    "error": "Error",
    "errors": "Run error",
    "jellyfin_library": "Jellyfin library",
}


def render_needs(needs: list[Need]) -> str:
    if not needs:
        return (f'<p class="empty good" data-count="0" data-tone="good">{dot("good")}'
                '<span>All good · nothing needs you. Anything the keeper cannot sort on its own appears here.</span></p>')
    items = []
    for n in needs:
        badge_text = "Stopper" if n.tone == "bad" else NEED_BADGES.get(n.kind, "")
        badge = f'<span class="pill {n.tone}">{esc(badge_text)}</span>' if badge_text else ""
        meta = f'<span class="meta">{esc(n.meta)}</span>' if n.meta else ""
        why = f'<p class="why">{esc(n.why)}</p>' if n.why else ""
        go = ' <a href="#settings">Go to Settings</a>' if n.settings else ""
        opened = " open" if n.tone == "bad" else ""
        actions = []
        if n.key.startswith(("look:", "kept:")):
            actions.append(f'<button type="button" class="btn-ghost btn-sm" data-trace="{esc(n.key)}">Trace in flow</button>')
            cmd = f"keeper show {n.key}"
            actions.append(f'<code class="cli-cmd">{esc(cmd)}</code>')
        elif n.key == "errors" or n.key in FLOW_APPS:
            actions.append('<code class="cli-cmd">keeper run</code>')
        act_html = f'<div class="need-actions">{"".join(actions)}</div>' if actions else ""
        items.append(
            f'<li class="need {n.tone}"><details data-k="{esc(n.key)}"{opened}><summary class="need-h">'
            f'{dot(n.tone)}<div class="need-title-wrap"><div class="need-top"><h3>{esc(n.title)}</h3>{badge}</div>'
            f'{meta}</div></summary><div class="need-b">{why}<p class="fix"><b>Fix:</b>{crumbs(n.fix)}{go}</p>'
            f'{act_html}</div></details></li>'
        )
    worst = "bad" if any(n.tone == "bad" for n in needs) else "warn"
    return f'<ul class="needs" data-count="{len(needs)}" data-tone="{worst}">{"".join(items)}</ul>'


def render_now(state: dict, now: float) -> str:
    """In-flight pipeline items (Transmission, pyLoad, qBittorrent loose) plus segmented storage usage."""
    items = []
    for h, r in _dict(state.get("torrents")).items():
        if not isinstance(r, dict):
            continue
        st = str(r.get("status") or "")
        if st in ("done", "other"):
            continue
        imp = r.get("import") if isinstance(r.get("import"), dict) else None
        if imp:
            label, tone = f"{imp.get('app') or 'Radarr'} importing", "accent"
        elif st == "radarr":
            label, tone = "Requested grab (seed only)", "off"
        elif st == "look":
            label, tone = "Needs look", "warn"
        else:
            label, tone = f"Seeding ({'TV' if st == 'tv' else 'Movie'})", "good"
        items.append({"name": str(r.get("name") or h), "label": label, "tone": tone,
                      "meta": ago(r.get("ts"), now), "trace": f"torrent:{h}"})

    for h, r in _dict(state.get("qbit")).items():
        if not isinstance(r, dict):
            continue
        st = str(r.get("status") or "")
        if st in ("done", "other"):
            continue
        imp = r.get("import") if isinstance(r.get("import"), dict) else None
        if imp:
            label, tone = f"{imp.get('app') or 'Radarr'} importing (qBittorrent)", "accent"
        elif st == "look":
            label, tone = "Needs look (qBittorrent)", "warn"
        else:
            label, tone = f"Pending ({'TV' if st == 'tv' else 'Movie'}, qBittorrent)", "good"
        items.append({"name": str(r.get("name") or h), "label": label, "tone": tone,
                      "meta": ago(r.get("ts"), now), "trace": f"qbit:{h}"})

    for name, j in _dict(state.get("pyload")).items():
        if not isinstance(j, dict) or "failed" in j:
            continue
        app = str(j.get("app") or "Radarr")
        items.append({"name": name, "label": f"{app} importing (pyLoad)", "tone": "accent",
                      "meta": ago(j.get("posted"), now), "trace": f"pyload:{name}"})

    for k, d in _dict(state.get("needs_look")).items():
        if isinstance(d, dict) and d.get("kind") == "qbit_unsorted":
            items.append({"name": str(d.get("name") or k), "label": "Loose in Torrents/ (qBittorrent)",
                          "tone": "warn", "meta": ago(d.get("ts"), now), "trace": f"look:{k}"})

    if items:
        rows = "".join(
            f'<li class="now-item"><div class="now-item-main"><span class="now-item-name">{esc(it["name"])}</span>'
            f'<div class="now-item-meta"><span class="pill {esc(it["tone"])}">{esc(it["label"])}</span>'
            f'<span>{esc(it["meta"])}</span></div></div>'
            f'<button type="button" class="btn-ghost btn-sm" data-trace="{esc(it["trace"])}">Trace</button></li>'
            for it in items
        )
        list_html = f'<ul class="now-list">{rows}</ul>'
    else:
        list_html = f'<p class="idle-note">{dot("good")}<span>Pipeline idle · no torrents or pyLoad imports in flight.</span></p>'

    space = {k: v for k, v in _dict(state.get("space")).items() if isinstance(v, (int, float)) and v > 0}
    total = sum(space.get(k, 0) for k in ("Media", "Torrents", "Files"))
    old_files = state.get("old_files") if isinstance(state.get("old_files"), int) else 0
    storage_html = ""
    if total > 0 or old_files:
        segs = "".join(
            f'<div class="seg-{k.lower()}" style="width:{space[k] / total * 100:.2f}%"></div>'
            for k in ("Media", "Torrents", "Files") if k in space and total > 0
        )
        legend = "".join(
            f'<span><i class="swatch seg-{k.lower()}" aria-hidden="true"></i>{k} {esc(human(space[k]))}</span>'
            for k in ("Media", "Torrents", "Files") if k in space
        )
        old_pill = (f'<span class="pill warn">{esc(plural(old_files, "item"))} in Files/ untouched 90+ days</span>'
                    if old_files else "")
        storage_html = (
            '<div class="storage">'
            + (f'<div class="storage-bar" aria-hidden="true">{segs}</div>' if segs else "")
            + f'<div class="storage-legend">{legend}{old_pill}</div></div>'
        )
    return (f'<div class="card" data-count="{len(items)}"><div class="card-h"><h3>In flight &amp; storage</h3>'
            f'<span class="pill">{esc(plural(len(items), "item"))}</span></div>{list_html}{storage_html}</div>')


def render_apps(state: dict, keys: dict[str, tuple[str, str]], user: str, now: float) -> str:
    """Connected apps grouped by role. Each pill focuses that node in the flowchart."""
    groups = [
        ("Core", [("transmission", FLOW_APPS["transmission"].name, app_status("transmission", state)),
                  ("radarr", FLOW_APPS["radarr"].name, app_status("radarr", state)),
                  ("sonarr", FLOW_APPS["sonarr"].name, app_status("sonarr", state))]),
        ("Sources & outputs", [("jellyseerr", FLOW_APPS["jellyseerr"].name, app_status("jellyseerr", state)),
                               ("pyload", FLOW_APPS["pyload"].name, app_status("pyload", state)),
                               ("qbittorrent", FLOW_APPS["qbittorrent"].name, app_status("qbittorrent", state)),
                               ("hourly_repair", FLOW_APPS["prowlarr"].name, app_status("prowlarr", state)),
                               ("jellyfin", FLOW_APPS["jellyfin"].name, app_status("jellyfin", state))]),
        ("Built-in", [("recyclarr", "Recyclarr", recyclarr_status(keys)),
                      ("transmission", "Phone :9092", phone_status(user))]),
    ]
    out = []
    for label, entries in groups:
        pills = []
        for node_id, name, st in entries:
            det = f'<span class="muted">{esc(st.detail)}</span>' if st.detail and st.tone in ("bad", "warn") else ""
            pills.append(
                f'<a href="#flow" class="app-pill {st.tone}" data-node="{esc(node_id)}">{dot(st.tone)}'
                f'<span class="name">{esc(name)}</span><span class="app-st">{esc(st.label)}</span>{det}</a>'
            )
        out.append(f'<div><p class="app-group-label">{esc(label)}</p><div class="app-pills">{"".join(pills)}</div></div>')
    return f'<div class="card"><div class="card-h"><h3>Apps &amp; services</h3><span class="sub">Tap to inspect in flow</span></div><div class="app-groups">{"".join(out)}</div></div>'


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
            cat = event_category(entry)
            t = time.localtime(entry[0])
            stamp = f'<time datetime="{time.strftime("%Y-%m-%dT%H:%M", t)}">{time.strftime("%H:%M", t)}</time>'
            rows.append(
                f'<li><details data-k="{entry[0]}-{digest(str(entry[1]))[:8]}" data-cat="{cat}"><summary>{stamp}'
                f'<span class="what">{esc(what)}</span></summary><p class="why">{crumbs(why)}</p></details></li>'
                if why else
                f'<li><div class="line" data-cat="{cat}">{stamp}<span class="what">{esc(what)}</span></div></li>'
            )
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
                           render_needs(needs), render_now(state, now),
                           render_apps(state, keys, user, now), render_flow(state, keys, user, now),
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
         "qBittorrent torrents outside the radarr and tv-sonarr categories, and whatever Radarr or Sonarr fetched themselves, such as Jellyseerr requests."),
        ("Flags unsorted qBittorrent movies and shows",
         "Finished qBittorrent downloads with no category that hold movies or episodes sit loose in Torrents/ and show under Needs you until you set their category or sort them."),
        ("Repairs settings every hour",
         "Download folders, qBittorrent's radarr and tv-sonarr categories, Transmission's seeding ratio, Radarr's and Sonarr's root folders and download clients. "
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
        req_pill = '<span class="pill">Optional</span>' if app in OPTIONAL else '<span class="pill accent">Required</span>'
        hint = ("Leave empty to keep the saved key" if app in saved else
                "Leave empty to keep it" if keys[app][0] else "Paste the API key")
        forget = (f'<label class="check"><input type="checkbox" name="forget" value="{app}"> Forget the saved key'
                  "</label>" if app in saved else "")
        fields.append(
            f'<div class="field"><div class="field-h"><label for="{app}">{esc(name)}</label>{source}'
            f'{req_pill}{forget}</div><div class="input-row"><input id="{app}" name="{app}" type="password" '
            f'autocomplete="off" placeholder="{esc(hint)}"><button type="button" class="toggle-pw">Show</button>'
            '</div></div>'
        )
    login = (f"Phone apps sign in to Transmission on port 9092 as <b>{esc(user)}</b>." if user else
             "No login yet: port 9092 refuses everyone until you set one.")
    return f"""<form class="settings" method="post" action="settings#settings"><div class="settings-grid">
<fieldset class="settings-card"><legend>API keys</legend>
<p class="hint">Radarr, Sonarr and Prowlarr keys are read from those apps when this app starts. Fill in a key only if
it is missing or wrong: a key saved here wins over a found one and is used within a minute. Jellyfin's key is in
Jellyfin under Dashboard › API Keys. Keys are never shown.</p>
{"".join(fields)}
<button class="primary" type="submit">Save</button>
</fieldset>
<fieldset class="settings-card"><legend>Transmission from your phone</legend>
<p class="hint">{login} Use it over Tailscale (port 9092 is plain HTTP; never forward it to the internet). Enter a new password to change the login.</p>
<table class="conn-table">
<tr><th>Port</th><td>9092</td></tr>
<tr><th>RPC path</th><td>/transmission/rpc</td></tr>
<tr><th>HTTPS</th><td>Off (encrypted by Tailscale)</td></tr>
</table>
<div class="field"><label for="remote_user">Username</label>
<input id="remote_user" name="remote_user" type="text" autocomplete="username" value="{esc(user)}"></div>
<div class="field"><label for="remote_password">Password</label>
<div class="input-row"><input id="remote_password" name="remote_password" type="password" autocomplete="new-password"
aria-describedby="password-rule"><button type="button" class="toggle-pw">Show</button></div>
<p class="hint" id="password-rule">{MIN_PASSWORD} to {MAX_PASSWORD} bytes: a letter
or digit is one byte, an accented letter or emoji 2 to 4.</p></div>
<button class="primary" type="submit">Save</button>
</fieldset>
</div></form>"""


def page(state: dict, report: str, keys: dict[str, tuple[str, str]], saved: dict[str, str], user: str,
         now: float, version: str, notice: str = "", errors: list[str] | None = None) -> str:
    needs = needs_you(state, now)
    parts = live_parts(state, keys, user, now)

    def live(pid: str, attrs: str = "") -> str:
        return f'<div id="{pid}" data-h="{digest(parts[pid])}"{attrs}>{parts[pid]}</div>'

    message = "".join(f'<p class="msg error" role="alert">{esc(e)}</p>' for e in errors or [])
    if notice:
        message += f'<p class="msg" role="status">{esc(notice)}</p>'
    report_html = markdown(report) if report.strip() else "<p>No report yet. It is written every hour.</p>"
    n_needs = len(needs)
    needs_tone = "bad" if any(n.tone == "bad" for n in needs) else "warn" if needs else "good"
    needs_badge = f'<span class="nav-count" id="nav-needs-count" data-tone="{needs_tone}"{"" if n_needs else " hidden"}>{n_needs}</span>'
    now_badge = '<span class="nav-count" id="nav-now-count" hidden>0</span>'
    calm_cls = " is-calm" if n_needs == 0 else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Downloads Keeper</title><style>{CSS}</style><script src="app.js" defer></script></head>
<body>
<header class="top"><div class="wrap">
<div class="title"><h1>{ICON}Downloads Keeper</h1><span class="version">{esc(version)}</span></div>
<p class="lede">Sorts what lands in Downloads: movies to Radarr, shows to Sonarr, so they play in Jellyfin. The rest goes to Files/.</p>
<div class="state">{live("live-status", ' aria-live="polite"')}{live("live-run")}</div>
</div></header>
<nav class="tabs" aria-label="Sections"><div class="wrap">
<a href="#needs">Needs{needs_badge}</a>
<a href="#now">Now{now_badge}</a>
<a href="#flow">Flow</a>
<a href="#activity">Activity</a>
<a href="#settings">Settings</a>
</div></nav>
<main class="wrap">
{message}
<div class="top-band{calm_cls}">
<section id="needs" class="panel" aria-labelledby="needs-h"><div class="sec-h"><div><h2 id="needs-h">Needs you</h2>
<p class="sub">What the keeper could not do on its own, and where to fix it.</p></div></div>
{live("live-needs")}</section>
<section id="now" class="panel" aria-labelledby="now-h"><div class="sec-h"><div><h2 id="now-h">Happening now</h2>
<p class="sub">Active torrents, imports, storage, and connected apps.</p></div></div>
<div class="now-grid">{live("live-now")}{live("live-apps")}</div></section>
</div>
<section id="flow" class="panel" aria-labelledby="flow-h"><div class="sec-h"><div><h2 id="flow-h">How it works</h2>
<p class="sub">Live paths from sources through the keeper to Jellyfin. Select any box or follow an item.</p></div></div>
{live("live-flow")}
<div class="flow-docs">
<details class="drawer"><summary>The rules it follows</summary>{render_rules()}</details>
<details class="report"><summary>Keeper report, as written to Downloads</summary><div class="md">{report_html}</div></details>
</div></section>
<section id="activity" class="panel" aria-labelledby="activity-h"><div class="sec-h"><div><h2 id="activity-h">Activity</h2>
<p class="sub">What it did and why, newest first. Tap a row for the reason.</p></div></div>
<div class="activity-controls">
<div class="chips" role="group" aria-label="Filter activity">
<button type="button" class="chip" data-filter="all" aria-pressed="true">All</button>
<button type="button" class="chip" data-filter="import" aria-pressed="false">Imports</button>
<button type="button" class="chip" data-filter="need" aria-pressed="false">Needs &amp; errors</button>
<button type="button" class="chip" data-filter="seed" aria-pressed="false">Seeding</button>
<button type="button" class="chip" data-filter="settings" aria-pressed="false">Settings</button>
</div>
<button type="button" class="btn-ghost btn-sm" id="activity-toggle" aria-pressed="false" hidden>Show all</button>
</div>
{live("live-activity")}</section>
<section id="settings" class="panel" aria-labelledby="settings-h"><div class="sec-h"><div><h2 id="settings-h">Settings</h2>
<p class="sub">Saved here, in the app's own data folder.</p></div></div>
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
