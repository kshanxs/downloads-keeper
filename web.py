"""Downloads keeper's own page: status, the latest Keeper report, and settings. Standard library only.

On Umbrel the app proxy puts this page behind the Umbrel login. Files in DATA_DIR (the app's data folder):

  state.json                    written by the keeper loop; read here for the status
  report.md                     the Keeper report shown here (Downloads gets a copy, never read back)
  api-keys.json                 keys saved on this page (only what Umbrel could not find)
  transmission-remote/htpasswd  the login for Transmission on port 9092 (nginx reads it on every request)
  recyclarr/recyclarr.yml       Recyclarr's config: the default once, then yours to edit
  recyclarr/secrets.yml         the Radarr and Sonarr keys for that config, kept current by the keeper

The page writes only api-keys.json and the htpasswd file; the keeper loop writes the rest.
"""

from __future__ import annotations

import hashlib
import html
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
    if kind == "error":
        return (f"The keeper hit an error with it ({detail or 'no reason given'}). Everything else was still sorted.",
                "It is tried again every minute. If this stays, check that Radarr and Sonarr answer, or sort it by "
                "hand in Radarr > Wanted > Manual Import.")
    return str(d.get("text") or ""), "Sort it in Radarr > Wanted > Manual Import, or in Sonarr for shows."


NEED_EVENTS = {  # a State.flag kind -> how the activity list says it appeared; any other kind "Could not sort"
    "still_importing": lambda d: f"Waiting for {d.get('app') or 'Radarr'} to finish importing {d['name']}",
    "error": lambda d: f"Could not handle {d['name']} this run",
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
        return Status("Has the Radarr and Sonarr keys", "good")
    return Status("Waiting for the Radarr and Sonarr keys", "warn")


def phone_status(user: str) -> Status:
    return Status(f"Login set for {user}", "good") if user else Status("No login yet: port 9092 refuses everyone", "off")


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
            f"In Umbrel's Files app, open Downloads/{short(kept['path'])}, keep what you need and delete the rest.",
            meta=f"Left in Torrents · {ago(kept.get('ts'), now)}")
    if state.get("jellyfin_all_downloads"):
        needs["jellyfin library"] = Need(
            "A Jellyfin library points at all of Downloads",
            "Jellyfin then also lists torrents that still seed and everything in Files/.",
            "In Jellyfin > Dashboard > Libraries, point it at Media/Movies or Media/TV.")
    return sorted(needs.values(), key=lambda n: n.tone != "bad")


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
:root { color-scheme: light dark; --bg: #f7f7f5; --fg: #1c1c1e; --muted: #6b6b70; --line: #dcdcd8;
  --card: #ffffff; --accent: #2f6f5e; --warn: #9a4d00; }
@media (prefers-color-scheme: dark) { :root { --bg: #19191b; --fg: #ededed; --muted: #a0a0a6; --line: #333336;
  --card: #222225; --accent: #7cc7b1; --warn: #f0a35e; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg); font: 15px/1.5 system-ui, sans-serif; }
main { max-width: 860px; margin: 0 auto; padding: 24px 16px 48px; }
h1 { font-size: 22px; margin: 0 0 4px; }
h2 { font-size: 17px; margin: 32px 0 8px; }
h3 { font-size: 15px; margin: 20px 0 6px; }
.muted { color: var(--muted); }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 12px 16px; }
.notice { border-color: var(--accent); }
.problem { color: var(--warn); }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
ul { padding-left: 20px; margin: 6px 0; }
li { overflow-wrap: anywhere; }
label { display: block; margin: 10px 0 4px; font-weight: 600; }
input[type=text], input[type=password] { width: 100%; max-width: 420px; padding: 7px 9px; font: inherit;
  color: inherit; background: var(--bg); border: 1px solid var(--line); border-radius: 6px; }
.check { font-weight: 400; display: inline; margin-left: 8px; }
button { margin-top: 16px; padding: 8px 18px; font: inherit; font-weight: 600; color: var(--card);
  background: var(--accent); border: 0; border-radius: 6px; cursor: pointer; }
"""


def page(state: dict, report: str, keys: dict[str, tuple[str, str]], saved: dict[str, str], user: str,
         now: float, version: str, notice: str = "", errors: list[str] | None = None) -> str:
    problems = [f"{step}: {text}" for step, text in (state.get("problems") or {}).items()]
    def source(app: str) -> str:
        if keys[app][0]:
            return esc(keys[app][1])
        return '<span class="muted">not set (optional)</span>' if app in OPTIONAL else "<span class=problem>missing</span>"

    rows = "".join(f"<tr><td>{esc(name)}</td><td>{source(app)}</td></tr>" for app, name in APPS.items())
    fields = []
    for app, name in APPS.items():
        hint = f"Leave empty to use the key {keys[app][1]}" if keys[app][0] and app not in saved else "API key"
        forget = (f'<label class="check"><input type="checkbox" name="forget" value="{app}"> forget the saved key'
                  f"</label>" if app in saved else "")
        fields.append(f'<label for="{app}">{esc(name)}</label>{forget}'
                      f'<input id="{app}" name="{app}" type="password" autocomplete="off" placeholder="{esc(hint)}">')
    login = (f"Phone apps sign in to Transmission on port 9092 as <b>{esc(user)}</b>." if user else
             "<span class=problem>No login yet: port 9092 refuses everyone until you set one.</span>")
    message = "".join(f'<div class="card notice"><p class=problem>{esc(e)}</p></div>' for e in errors or [])
    if notice:
        message += f'<div class="card notice"><p>{esc(notice)}</p></div>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Downloads Keeper</title><style>{CSS}</style></head>
<body><main>
<h1>Downloads Keeper</h1>
<p class="muted">Version {esc(version)}. Last run {esc(ago(state.get("last_run"), now))}.</p>
{message}
<h2>Status</h2>
<div class="card">{"".join(f"<p class=problem>{esc(p)}</p>" for p in problems) or "<p>No problems.</p>"}
<table><thead><tr><th>App</th><th>API key</th></tr></thead><tbody>{rows}</tbody></table>
<p>{login}</p></div>
<h2>Keeper report</h2>
<div class="card">{markdown(report) if report.strip() else "<p>No report yet. It is written every hour.</p>"}</div>
<h2>Settings</h2>
<form class="card" method="post" action="settings">
<p class="muted">Radarr, Sonarr and Prowlarr keys are read from those apps when this app starts.
Fill in a key only if it is missing or wrong. Saved keys are used from the next run, within a minute.</p>
{"".join(fields)}
<h3>Transmission from your phone</h3>
<p class="muted">Port 9092, RPC path /transmission/rpc. Enter a new password to change the login.
Port 9092 is plain HTTP: the login and your downloads cross the network unencrypted. Use it over Tailscale,
which encrypts it, and never forward the port to the internet.</p>
<label for="remote_user">Username</label>
<input id="remote_user" name="remote_user" type="text" autocomplete="username" value="{esc(user)}">
<label for="remote_password">Password</label>
<input id="remote_password" name="remote_password" type="password" autocomplete="new-password">
<div><button type="submit">Save</button></div>
</form>
</main></body></html>
"""


# ----------------------------------------------------------------------------- server

def version() -> str:
    try:
        return VERSION_FILE.read_text().strip()
    except OSError:
        return "dev"


class Handler(BaseHTTPRequestHandler):
    def render(self, status: int = 200, notice: str = "", errors: list[str] | None = None) -> None:
        try:
            report = REPORT_FILE.read_text()
        except OSError:
            report = ""
        saved = saved_keys()
        body = page(read_json(STATE_FILE), report, api_keys(saved), saved, login_user(), time.time(), version(),
                    notice, errors).encode()
        self.send(status, body)

    def send(self, status: int, body: bytes = b"", location: str = "") -> None:
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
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
        self.send(303, location="./?saved=1")

    def log_message(self, format, *args) -> None:  # noqa: A002 (the base class's name)
        pass


def serve(port: int = PORT) -> ThreadingHTTPServer:
    """Start the page in a background thread."""
    server = ThreadingHTTPServer(("", port), Handler)
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    return server
