"""Downloads keeper: sorts movies (Radarr) and TV (Sonarr) out of Transmission, qBittorrent and pyLoad, keeps Downloads tidy.

Runs as an Umbrel app on umbrel_main_network, next to its status and settings page (web.py). Standard
library only.

Transmission is the main movie and TV client (Radarr and Sonarr use it too); qBittorrent is for everything
else, plus movies (CATEGORY) or shows (TV_CATEGORY) added there by hand.

Every tick (default 60 s), after making Media/Movies and Media/TV if they are missing:
  1. Transmission: once a torrent's file list is known, unwanted executables (BLOCKED_FILES) are
     unticked and the keeper decides whether it is a movie (or a pack of movies) or a show. Movies
     move to Torrents/Movies (Radarr's Transmission folder), get seeding limits, and are added to
     Radarr (no search). When the torrent finishes, Radarr imports it by hardlink; if Radarr did not
     do it on its own within a few minutes (packs, odd names), the keeper asks Radarr to import each
     file explicitly, once, and looks at how that import is doing on later ticks without waiting for
     it. Radarr then tells Jellyfin. TV works the same way with Sonarr and Torrents/TV.
     Seeding stops at ratio SEED_RATIO (Transmission) or after SEED_MINUTES (keeper); a torrent
     whose videos are already in the library is then removed from Transmission. Its data is deleted
     only when every file has a copy in Media (a hardlink, or a regular file with the same name, size and
     bytes up to COMPARE_MAX); otherwise it stays in Torrents/ and the report lists it.
  2. qBittorrent: finished torrents in CATEGORY or TV_CATEGORY whose main videos are not yet hardlinked
     into Media/ are imported once through Radarr or Sonarr as a hardlink/copy (never "move"), so
     qBittorrent keeps seeding its files. The keeper never pauses, removes, re-categorises or deletes
     qBittorrent torrents or their files. Finished uncategorised movies or shows loose in Torrents/
     are flagged under Needs a look until categorised or in the library.
  3. Loose items at the top of Downloads (pyLoad always saves there: its image forces
     --storagedir /downloads): once quiet for 30 min, movies and shows are imported (moved) into
     Radarr or Sonarr the same way (state.data["pyload"] keeps each import until it ends), everything
     else (and whatever an import leaves) moves into Files/. Empty folders are removed. An item holding
     symlinks is never imported, one being imported stays put, and one whose import failed stays too
     (part of it may have moved). An item holding a torrent's data or save folder is never touched.
  4. Hourly: puts drifted app settings back, each app on its own (qBittorrent paths and categories,
     Radarr root and clients; a check that failed runs again next tick), and, on its own clock, writes
     the report (the app's own copy, and "Keeper report.md" in Downloads). Only empty folders are deleted.

A torrent or loose item that fails (an app refusing it, a folder that cannot be read) is listed under
Needs a look and tried again next tick; the others are still handled.

Each tick also asks every app the page shows whether it answers (check_apps), and every step records what it
did as an event with a kind and its facts, which the page turns into plain sentences (web.sentence). An entry
under Needs a look is dropped once what it is about is gone: its torrent left Transmission or qBittorrent,
or its download left the place it was left in (prune_needs).

API keys are looked up again on every tick (web.api_keys), so a key saved on the page works at once.

The `keeper` command (cli.py) reads state.json and asks this loop for the rest (run now, dismiss or retry an entry
under Needs a look) through web.REQUESTS, so the loop stays the only writer of state.json. It wakes the loop at
once. On every start the loop copies that command into the data folder (install_cli), for a shell on the host.
"""

from __future__ import annotations

import difflib
import filecmp
import json
import os
import re
import shutil
import socket
import stat
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import web

ENV = os.environ.get
QBIT = ENV("QBIT_URL", "http://qbittorrent_server_1:8080").rstrip("/")  # empty: no qBittorrent
TRANSMISSION = ENV("TRANSMISSION_URL", "http://transmission_server_1:9091/transmission/rpc")
RADARR = ENV("RADARR_URL", "http://radarr_server_1:7878").rstrip("/")
SONARR = ENV("SONARR_URL", "http://sonarr_server_1:8989").rstrip("/")
PROWLARR = ENV("PROWLARR_URL", "http://prowlarr_server_1:9696").rstrip("/")
KEYS: dict[str, str] = {}  # app -> API key, refreshed every tick from web.api_keys()
TV_CATEGORY = ENV("TV_CATEGORY", "tv-sonarr")
TV_ROOT = ENV("TV_ROOT", "/downloads/Media/TV")
TV_PROFILE = ENV("TV_PROFILE", "WEB-1080p")
TV_PROFILE_UHD = ENV("TV_PROFILE_UHD", "WEB-2160p")
JELLYFIN = ENV("JELLYFIN_URL", "http://jellyfin_server_1:8096").rstrip("/")
JELLYSEERR = ENV("JELLYSEERR_URL", "http://jellyseerr_server_1:5055").rstrip("/")  # only asked whether it runs
PYLOAD = ENV("PYLOAD_URL", "http://pyload-ng_web_1:8000").rstrip("/")  # only asked whether it runs
APP_TIMEOUT = 5  # seconds an app gets to answer the page's "does it run" check
DOWNLOADS = Path(ENV("DOWNLOADS", "/downloads"))
REPORT = DOWNLOADS / "Keeper report.md"
INTERVAL = int(ENV("INTERVAL", "60"))
CATEGORY = ENV("MOVIE_CATEGORY", "radarr")
MOVIE_ROOT = ENV("MOVIE_ROOT", "/downloads/Media/Movies")
PROFILE = ENV("QUALITY_PROFILE", "HD Bluray + WEB")
PROFILE_UHD = ENV("QUALITY_PROFILE_UHD", "UHD Bluray + WEB")
UHD_RE = re.compile(r"\b(2160p|4k|uhd)\b", re.I)
RATIO = float(ENV("SEED_RATIO", "2"))
SEED_MINUTES = int(ENV("SEED_MINUTES", str(7 * 24 * 60)))
RADARR_GRACE = int(ENV("RADARR_GRACE", "180"))  # seconds Radarr gets to import a finished torrent itself
DRY_RUN = ENV("DRY_RUN", "") == "1"

TORRENTS_DIR = "/downloads/Torrents"
INCOMPLETE_DIR = "/downloads/Torrents/_incomplete"
MOVIES_DL_DIR = "/downloads/Torrents/Movies"
TV_DL_DIR = "/downloads/Torrents/TV"
LAYOUT = {"Torrents", "Media", "Files", "Keeper report.md"}
BLOCKED_FILES = ["*.exe", "*.scr", "*.lnk", "*.bat", "*.cmd", "*.com", "*.vbs", "*.msi", "*.zipx"]  # malware in public torrents
APP_LITTER = {"complete", "incomplete", "movies", "shows", "tv", "temp", "watch"}  # empty folders apps recreate

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm"}
MIN_VIDEO = 200 * 1024 * 1024
COMPARE_MAX = 64 * 1024 * 1024  # bytes: a bigger same-name file in Media that is not a hardlink is kept, never read
TV_RE = re.compile(
    r"\bS\d{1,2}[ ._-]?E\d{1,3}\b|\bS\d{1,2}\b|\b\d{1,2}x\d{2}\b|\bSeasons?[ ._-]?\d+|"
    r"\bComplete[ ._-]Series\b|\bEpisodes?[ ._-]?\d+|\bE\d{2,3}[ ._-]?E\d{2,3}\b",
    re.I,
)
PARTIAL_RE = re.compile(r"\.(part|chunk\d*|!qB|crdownload|tmp)$", re.I)


# ----------------------------------------------------------------------------- small helpers

def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def http(method: str, url: str, body=None, headers=None, form=None, timeout=60):
    data = None
    h = dict(headers or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    if not raw:
        return None
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text


def radarr(method: str, path: str, body=None, **params):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    return http(method, f"{RADARR}/api/v3{path}{q}", body, {"X-Api-Key": KEYS.get("radarr", "")}, timeout=120)


def sonarr(method: str, path: str, body=None, **params):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    return http(method, f"{SONARR}/api/v3{path}{q}", body, {"X-Api-Key": KEYS.get("sonarr", "")}, timeout=120)


def qbit(path: str, form=None):
    """qBittorrent Web API call. None without qBittorrent (QBIT_URL empty: the app is not installed)."""
    if not QBIT:
        return None
    if form is None:
        return http("GET", f"{QBIT}/api/v2{path}")
    if DRY_RUN:
        log(f"[dry-run] qbit {path} {form}")
        return None
    return http("POST", f"{QBIT}/api/v2{path}", form=form)


_tr_session = {"id": ""}


def transmission(method: str, write: bool = False, **arguments):
    """Transmission RPC call (handles the X-Transmission-Session-Id handshake). Returns `arguments`."""
    if write and DRY_RUN:
        log(f"[dry-run] transmission {method} {arguments}")
        return {}
    body = json.dumps({"method": method, "arguments": arguments}).encode()
    for _ in range(2):
        req = urllib.request.Request(TRANSMISSION, data=body, method="POST",
                                     headers={"X-Transmission-Session-Id": _tr_session["id"],
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 409:
                _tr_session["id"] = e.headers.get("X-Transmission-Session-Id", "")
                continue
            raise
        if out.get("result") != "success":
            raise RuntimeError(f"transmission {method}: {out.get('result')}")
        return out.get("arguments") or {}
    raise RuntimeError("transmission: no session id")


TR_FIELDS = ["hashString", "name", "downloadDir", "percentDone", "status", "files", "wanted", "doneDate",
             "addedDate", "metadataPercentComplete", "uploadRatio"]
TR_BUSY = {1, 2}  # queued for checking, checking
TR_STOPPED = 0


def torrents() -> list[dict]:
    """Transmission torrents in the shape the rest of the keeper uses (qBittorrent-like keys)."""
    out = []
    for t in transmission("torrent-get", fields=TR_FIELDS).get("torrents", []):
        d = os.path.normpath(t["downloadDir"])
        out.append({
            "hash": t["hashString"].lower(), "name": t["name"], "save_path": d,
            "content_path": os.path.join(d, t["name"]),
            "category": CATEGORY if d == MOVIES_DL_DIR else TV_CATEGORY if d == TV_DL_DIR else "",
            "progress": t["percentDone"] if t["metadataPercentComplete"] >= 1 else 0,
            "busy": t["status"] in TR_BUSY, "stopped": t["status"] == TR_STOPPED,
            "files": [{"name": f["name"], "size": f["length"]} for f in t["files"]] if t["metadataPercentComplete"] >= 1 else [],
            "wanted": t.get("wanted") or [], "ratio": t.get("uploadRatio") or 0, "done_at": t["doneDate"] or (t["addedDate"] if t["percentDone"] >= 1 else 0),
        })
    return out


def blocked(name: str) -> bool:
    import fnmatch
    return any(fnmatch.fnmatch(os.path.basename(name).lower(), pat) for pat in BLOCKED_FILES)


def unwant_blocked(t: dict) -> list[str]:
    """Untick executables and similar (common malware in public torrents). Returns the file names unticked."""
    idx = [i for i, f in enumerate(t["files"]) if blocked(f["name"]) and (i >= len(t["wanted"]) or t["wanted"][i])]
    if idx and len(idx) < len(t["files"]):  # never untick everything
        transmission("torrent-set", write=True, ids=[t["hash"]], **{"files-unwanted": idx})
        return [os.path.basename(t["files"][i]["name"]) for i in idx]
    return []


def set_location(h: str, folder: str) -> None:
    transmission("torrent-set-location", write=True, ids=[h], location=folder, move=True)


def set_share_limits(h: str) -> None:
    """Seed to ratio RATIO (Transmission stops it; SEED_MINUTES is enforced by enforce_seed_time)."""
    transmission("torrent-set", write=True, ids=[h], seedRatioMode=1, seedRatioLimit=RATIO)


def jellyfin(method: str, path: str, body=None):
    return http(method, f"{JELLYFIN}{path}", body, {"Authorization": f'MediaBrowser Token="{KEYS.get("jellyfin", "")}"'})


def norm(title: str) -> str:
    t = title.lower().replace("&", " and ")
    t = re.sub(r"['’`]", "", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def similarity(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    score = difflib.SequenceMatcher(None, a, b).ratio()
    if (a in b or b in a) and min(len(a), len(b)) >= 6:
        score = max(score, 0.9)
    return score


def is_tv(name: str) -> bool:
    return bool(TV_RE.search(name.replace("_", " ")))


def is_video(name: str) -> bool:
    return Path(name).suffix.lower() in VIDEO_EXT


def main_videos(files: list[dict]) -> list[dict]:
    """The real video files of a torrent: big enough, not samples or trailers."""
    out = []
    for f in files:
        n = f["name"]
        low = n.lower()
        if not is_video(n) or f["size"] < MIN_VIDEO:
            continue
        if re.search(r"(^|[/ ._-])(sample|trailer|featurette|extras?)([/ ._-]|$)", low):
            continue
        out.append(f)
    return out


def pick_match(parsed_title: str, year: int | None, results: list[dict]) -> dict | None:
    """Best TMDB result for a parsed title and year, or None if nothing is close enough."""
    best, best_score = None, 0.0
    for r in results[:10]:
        ry = r.get("year") or 0
        if year and ry and abs(ry - year) > 1:
            continue
        titles = [r.get("title", ""), r.get("originalTitle", "")]
        titles += [a.get("title", "") for a in r.get("alternateTitles") or []]
        score = max(similarity(parsed_title, t) for t in titles if t is not None)
        if year and ry == year:
            score += 0.05
        if score > best_score:
            best, best_score = r, score
    if best is None:
        return None
    need = 0.85 if year else 0.97  # without a year only an exact title counts
    return best if best_score >= need else None


# ----------------------------------------------------------------------------- state

class State:
    def __init__(self, path: Path):
        self.path = path
        empty = {"torrents": {}, "pyload": {}, "qbit": {}, "events": [], "needs_look": {}, "fixes": [], "problems": {},
                 "kept": {}, "apps": {}, "qbit_dismissed": {}}
        self.data = dict(empty)
        if path.exists():
            try:
                loaded = json.loads(path.read_text())
            except ValueError:
                loaded = None
            if isinstance(loaded, dict):
                self.data.update(loaded)
            else:
                bad = path.with_name(f"{path.name}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
                path.replace(bad)
                self.event(f"{path.name} was unreadable or not a JSON object: started fresh, the old file is {bad.name}",
                           "state_reset", bad=bad.name)
        for k, v in empty.items():  # a field of the wrong type (another version wrote it) starts fresh
            if not isinstance(self.data.get(k), type(v)):
                self.data[k] = v

    def save(self):
        if DRY_RUN:  # a dry run's decisions must not stop the real run from handling a torrent
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.replace(self.path)

    def event(self, text: str, kind: str = "", **data):
        """Log `text` and keep it for the page and the report as [time, text, {"kind": kind, ...data}]. The page
        says it in plain words from `kind` and `data` (web.sentence); events from before 1.0.4 are [time, text]."""
        log(text)
        entry = [time.time(), text] + ([{"kind": kind, **data}] if kind else [])
        self.data["events"] = ([entry] + self.data["events"])[:200]

    def flag(self, key: str, text: str, kind: str, **data):
        """Something the owner has to sort by hand: {"text", "kind", "ts", ...data}, shown under Needs you.
        Before 1.0.4 the value was the text alone."""
        old = self.data["needs_look"].get(key)
        same = (old.get("text") if isinstance(old, dict) else old) == text
        if not same:
            self.event(f"needs a look: {text}", "needs_look", need=kind, **data)
        since = old.get("ts") if same and isinstance(old, dict) else None
        self.data["needs_look"][key] = {"text": text, "kind": kind, "ts": since or time.time(), **data}

    def unflag(self, key: str):
        self.data["needs_look"].pop(key, None)


# ----------------------------------------------------------------------------- Radarr movie matching

def profile_id(uhd: bool = False) -> int:
    """Radarr profile for new movies: the UHD one for 4K releases (looked up each time; cheap)."""
    profs = radarr("GET", "/qualityprofile")
    want = PROFILE_UHD if uhd else PROFILE
    return next((p["id"] for p in profs if p["name"] == want),
                next((p["id"] for p in profs if p["name"] == PROFILE), profs[0]["id"]))


def resolve(name: str) -> dict | None:
    """A file or release name -> {'tmdbId','title','year','id'(if in Radarr)} or None."""
    stem = Path(name).name
    if is_video(stem):
        stem = Path(stem).stem
    parsed = radarr("GET", "/parse", title=stem) or {}
    if parsed.get("movie"):
        m = parsed["movie"]
        return {"tmdbId": m["tmdbId"], "title": m["title"], "year": m.get("year"), "id": m["id"]}
    info = parsed.get("parsedMovieInfo") or {}
    titles = info.get("movieTitles") or ([info["primaryMovieTitle"]] if info.get("primaryMovieTitle") else [])
    year = info.get("year") or None
    if not titles:
        return None
    for t in titles:
        term = f"{t} {year}" if year else t
        results = radarr("GET", "/movie/lookup", term=term) or []
        m = pick_match(t, year, results)
        if m:
            return {"tmdbId": m["tmdbId"], "title": m["title"], "year": m.get("year"), "id": m.get("id") or 0,
                    "_lookup": m}
    return None


def ensure_movie(match: dict, release: str = "") -> int:
    """Radarr movie id for a match, adding the movie (monitored, no search) if needed."""
    if match.get("id"):
        return match["id"]
    existing = radarr("GET", "/movie", tmdbId=match["tmdbId"]) or []
    if existing:
        return existing[0]["id"]
    body = dict(match.get("_lookup") or radarr("GET", "/movie/lookup/tmdb", tmdbId=match["tmdbId"]))
    body.update(qualityProfileId=profile_id(bool(UHD_RE.search(release))), rootFolderPath=MOVIE_ROOT, monitored=True,
                minimumAvailability="released", addOptions={"searchForMovie": False, "monitor": "movieOnly"})
    if DRY_RUN:
        log(f"[dry-run] would add {match['title']} ({match['year']}) to Radarr")
        return 0
    added = radarr("POST", "/movie", body)
    return added["id"]


def arr_history(arr, download_id: str, event: str) -> bool:
    """True if Radarr/Sonarr history has `event` (grabbed, downloadFolderImported) for this torrent."""
    h = arr("GET", "/history", downloadId=download_id.upper(), pageSize=50) or {}
    recs = h.get("records", h if isinstance(h, list) else [])
    return any(r.get("eventType") == event and (r.get("downloadId") or "").upper() == download_id.upper() for r in recs)


def radarr_grabbed(download_id: str) -> bool:
    """True if Radarr or Sonarr itself grabbed this torrent: it then does everything."""
    return arr_history(radarr, download_id, "grabbed") or (bool(KEYS.get("sonarr")) and arr_history(sonarr, download_id, "grabbed"))


def radarr_imported(download_id: str) -> bool:
    return arr_history(radarr, download_id, "downloadFolderImported")


# ----------------------------------------------------------------------------- Sonarr series matching

def resolve_series(name: str) -> dict | None:
    """A release or file name -> {'tvdbId','title','year','id'(if in Sonarr)} or None."""
    if not KEYS.get("sonarr"):
        return None
    stem = Path(name).name
    if is_video(stem):
        stem = Path(stem).stem
    parsed = sonarr("GET", "/parse", title=stem) or {}
    if parsed.get("series"):
        m = parsed["series"]
        return {"tvdbId": m["tvdbId"], "title": m["title"], "year": m.get("year"), "id": m["id"]}
    info = parsed.get("parsedEpisodeInfo") or {}
    title = info.get("seriesTitle")
    if not title:
        return None
    year = (info.get("seriesTitleInfo") or {}).get("year") or None
    m = pick_match(title, year, sonarr("GET", "/series/lookup", term=title) or [])
    if not m:
        return None
    return {"tvdbId": m["tvdbId"], "title": m["title"], "year": m.get("year"), "id": m.get("id") or 0, "_lookup": m}


def ensure_series(match: dict, release: str = "") -> int:
    """Sonarr series id, adding the show (no automatic search, no episodes monitored) if needed."""
    if match.get("id"):
        return match["id"]
    existing = sonarr("GET", "/series", tvdbId=match["tvdbId"]) or []
    if existing:
        return existing[0]["id"]
    profs = sonarr("GET", "/qualityprofile")
    want = TV_PROFILE_UHD if UHD_RE.search(release) else TV_PROFILE
    pid = next((p["id"] for p in profs if p["name"] == want), profs[0]["id"])
    body = dict(match["_lookup"])
    body.update(qualityProfileId=pid, rootFolderPath=TV_ROOT, monitored=True, seasonFolder=True,
                addOptions={"monitor": "none", "searchForMissingEpisodes": False, "searchForCutoffUnmetEpisodes": False})
    if DRY_RUN:
        log(f"[dry-run] would add show {match['title']} to Sonarr")
        return 0
    return sonarr("POST", "/series", body)["id"]


IMPORT_NOTE = 600  # seconds: an import still running after this is listed under Needs a look until it ends


def post_import(arr, app: str, files: list[dict], mode: str, problems: list[str]) -> dict:
    """Start a ManualImport of `files` and return it as a job for the state. The keeper never waits for an
    import: later runs ask how it is doing (import_status)."""
    job = {"app": app, "command": 0, "posted": time.time(), "files": len(files), "problems": problems}
    if DRY_RUN:
        log(f"[dry-run] would ask {app} to import {len(files)} file(s)")
    else:
        job["command"] = arr("POST", "/command", {"name": "ManualImport", "files": files, "importMode": mode})["id"]
    return job


def import_status(job: dict) -> tuple[str, str]:
    """('running' | 'completed' | 'failed', why it failed) for a started import. One request, no waiting."""
    if not job["command"]:  # a dry run started nothing
        return "completed", ""
    arr = radarr if job["app"] == "Radarr" else sonarr
    try:
        st = arr("GET", f"/command/{job['command']}") or {}
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return "failed", f"{job['app']} no longer knows the import it was given"
    status = st.get("status")
    if status == "completed":
        return "completed", ""
    if status in ("failed", "aborted", "cancelled", "orphaned"):
        why = str(st.get("message") or st.get("exception") or "")[:200]
        return "failed", f"{job['app']} import {status}" + (f": {why}" if why else "")
    return "running", ""


def imported(job: dict) -> int:
    """What a completed import brought in: movies that now have a file (Radarr), or episode files (Sonarr)."""
    if job["app"] == "Sonarr" or not job["command"]:
        return job["files"]
    return sum(bool((radarr("GET", f"/movie/{mid}") or {}).get("hasFile")) for mid in job["movies"])


def sonarr_import(path: str, series_id: int, download_id: str | None, mode: str) -> tuple[dict | None, list[str]]:
    """Ask Sonarr to import every episode file under `path` for this show. Returns (the started import, or None
    when Sonarr offered nothing to import, problems)."""
    params = {"folder": path, "filterExistingFiles": "true", "seriesId": series_id}
    if download_id:
        params["downloadId"] = download_id.upper()
    items = sonarr("GET", "/manualimport", **params) or []
    files, problems = [], []
    for it in items:
        eps = [e["id"] for e in it.get("episodes") or []]
        if not eps:
            problems.append(f"{os.path.basename(it['path'])}: episode not recognised")
            continue
        f = {"path": it["path"], "seriesId": series_id, "episodeIds": eps, "quality": it.get("quality"),
             "languages": it.get("languages") or [], "releaseGroup": it.get("releaseGroup") or "",
             "indexerFlags": it.get("indexerFlags") or 0, "releaseType": it.get("releaseType") or "unknown"}
        if download_id:
            f["downloadId"] = download_id.upper()
        files.append(f)
    if not files:
        return None, problems or ["Sonarr found no importable episodes"]
    return post_import(sonarr, "Sonarr", files, mode, problems), problems


def manual_import(path: str, movie_by_file: dict[str, int], download_id: str | None, mode: str
                  ) -> tuple[dict | None, list[str]]:
    """Ask Radarr to import the given files (path -> movie id). Returns (the started import, or None when Radarr
    offered nothing to import, problems)."""
    params = {"folder": path, "filterExistingFiles": "true"}
    if download_id:
        params["downloadId"] = download_id.upper()
    items = radarr("GET", "/manualimport", **params) or []
    files, problems = [], []
    for it in items:
        mid = movie_by_file.get(it["path"]) or movie_by_file.get(os.path.basename(it["path"]))
        if not mid:
            continue
        f = {"path": it["path"], "movieId": mid, "quality": it.get("quality"), "languages": it.get("languages") or [],
             "releaseGroup": it.get("releaseGroup") or "", "indexerFlags": it.get("indexerFlags") or 0}
        if download_id:
            f["downloadId"] = download_id.upper()
        files.append(f)
    if not files:
        return None, problems or ["Radarr found no importable video files"]
    job = post_import(radarr, "Radarr", files, mode, problems)
    job["movies"] = sorted({f["movieId"] for f in files})
    return job, problems


# ----------------------------------------------------------------------------- classification

def classify(name: str, videos: list[dict]) -> dict:
    """{'kind': 'movie'|'tv'|'other'|'look', 'files': {file name: match}, 'series': match (tv), 'why': str}."""
    if not videos:
        return {"kind": "other", "files": {}, "why": "no video files"}
    if is_tv(name) or any(is_tv(v["name"]) for v in videos):
        m = resolve_series(name) or resolve_series(videos[0]["name"])
        if m:
            return {"kind": "tv", "files": {}, "series": m, "why": f"TV: {m['title']}"}
        return {"kind": "other", "files": {}, "why": "looks like TV"}
    matches, unmatched = {}, []
    single = len(videos) == 1
    for v in videos:
        m = resolve(v["name"])
        if not m and single:
            m = resolve(name)  # the torrent name is often cleaner than the file name
            if not m and "/" in v["name"]:
                m = resolve(v["name"].split("/")[0])
        if m:
            matches[v["name"]] = m
        else:
            unmatched.append(v)
    total = sum(v["size"] for v in videos)
    got = sum(v["size"] for v in videos if v["name"] in matches)
    if matches and got >= 0.8 * total:
        return {"kind": "movie", "files": matches, "why": f"{len(matches)} movie(s)"}
    if matches:
        names = ", ".join(os.path.basename(v["name"]) for v in unmatched[:5])
        return {"kind": "look", "files": matches, "why": f"some files not recognised: {names}"}
    has_year = any(re.search(r"\b(19|20)\d{2}\b", v["name"]) for v in videos) or re.search(r"\b(19|20)\d{2}\b", name)
    if has_year:
        return {"kind": "look", "files": {}, "why": "has a year but no movie matched"}
    return {"kind": "other", "files": {}, "why": "not a movie"}


# ----------------------------------------------------------------------------- Transmission

def handle_torrents(state: State) -> None:
    errors = {}
    for t in torrents():
        try:
            sort_torrent(state, t)
        except Exception as e:  # one torrent an app refuses must not hold up the others
            errors[f"torrent error {t['hash']}"] = (
                f"torrent \"{t['name']}\": {type(e).__name__}: {e} (tried again every run)",
                {"name": t["name"], "source": "torrent", "detail": f"{type(e).__name__}: {e}"})
    set_errors(state, "torrent error ", errors)


def set_errors(state: State, prefix: str, errors: dict[str, tuple[str, dict]]) -> None:
    """Needs a look lists exactly these errors (key -> (text, facts)) among its `prefix` entries: an item that ran
    fine or is gone drops its entry."""
    for key in [k for k in state.data["needs_look"] if k.startswith(prefix) and k not in errors]:
        state.unflag(key)
    for key, (text, facts) in errors.items():
        state.flag(key, text, "error", **facts)


def sort_torrent(state: State, t: dict) -> None:
    seen = state.data["torrents"]
    h = t["hash"]
    rec = seen.get(h)
    if rec and rec.get("status") in ("done", "other", "radarr"):
        return
    if not rec:
        files = t["files"]
        if not files:
            return  # magnet without metadata yet
        dropped = unwant_blocked(t)
        if dropped:
            state.event(f"unticked in \"{t['name']}\": {', '.join(dropped[:5])}", "unticked", name=t["name"],
                        files=dropped[:5], count=len(dropped))
        if t["category"] and radarr_grabbed(h):
            seen[h] = {"name": t["name"], "status": "radarr", "ts": time.time()}
            set_share_limits(h)
            return
        c = classify(t["name"], main_videos(files))
        rec = seen[h] = {"name": t["name"], "status": c["kind"], "why": c["why"], "ts": time.time(),
                         "files": {f: {"movieId": 0, **{k: m[k] for k in ("tmdbId", "title", "year")}}
                                   for f, m in c["files"].items()}}
        if c["kind"] == "other":
            return
        if c["kind"] == "tv":
            m = c["series"]
            try:
                rec["seriesId"] = ensure_series(m, t["name"])
            except urllib.error.HTTPError as e:
                rec["status"] = "other"
                state.flag(h, f"torrent \"{t['name']}\": could not add {m['title']} to Sonarr ({e.code})",
                           "add_failed", name=t["name"], source="torrent", app="Sonarr", title=m["title"], code=e.code)
                state.save()
                return
            rec["series"] = m["title"]
            if t["category"] != TV_CATEGORY:
                set_location(h, TV_DL_DIR)
            set_share_limits(h)
            state.event(f"TV torrent: {t['name']} -> {m['title']}", "show_added", name=t["name"], title=m["title"])
            state.save()
            return
        if c["kind"] == "look":
            state.flag(h, f"torrent \"{t['name']}\": {c['why']}", "unmatched", name=t["name"], source="torrent",
                       app="Radarr", detail=c["why"])
        for f, m in c["files"].items():
            try:
                rec["files"][f]["movieId"] = ensure_movie(m, f"{t['name']} {f}")
            except urllib.error.HTTPError as e:
                state.flag(h, f"torrent \"{t['name']}\": could not add {m['title']} to Radarr ({e.code})",
                           "add_failed", name=t["name"], source="torrent", app="Radarr", title=m["title"], code=e.code)
        if c["files"]:
            if t["category"] != CATEGORY:
                set_location(h, MOVIES_DL_DIR)
            set_share_limits(h)
            titles = movie_titles(c["files"].values())
            state.event(f"movie torrent: {t['name']} -> {', '.join(titles)}", "movie_added", name=t["name"],
                        titles=titles)
        state.save()
    if rec.get("status") == "tv":
        handle_tv_completion(state, t, rec)
        return
    if rec.get("status") not in ("movie", "look") or not rec.get("files"):
        return
    if t["progress"] < 1 or t["busy"] or not os.path.exists(t["content_path"]):
        return
    rec.setdefault("completed", time.time())
    if "import" not in rec:
        if radarr_imported(h):
            finish(state, h, rec, "imported by Radarr", app="Radarr", by="app")
            return
        if time.time() - rec["completed"] < RADARR_GRACE:
            return
    by_file = {}
    for f, m in rec["files"].items():
        if m.get("movieId"):
            by_file[os.path.join(t["save_path"], f)] = m["movieId"]
            by_file[os.path.basename(f)] = m["movieId"]
    follow_import(state, t, rec, "Radarr", lambda: manual_import(t["content_path"], by_file, h, "copy"))
    state.save()


def handle_tv_completion(state: State, t: dict, rec: dict) -> None:
    h = t["hash"]
    if t["progress"] < 1 or t["busy"] or not os.path.exists(t["content_path"]):
        return
    rec.setdefault("completed", time.time())
    if "import" not in rec:
        if arr_history(sonarr, h, "downloadFolderImported"):
            finish(state, h, rec, "imported by Sonarr", app="Sonarr", by="app")
            return
        if time.time() - rec["completed"] < RADARR_GRACE:
            return
    follow_import(state, t, rec, "Sonarr", lambda: sonarr_import(t["content_path"], rec["seriesId"], h, "copy"))
    state.save()


def follow_import(state: State, t: dict, rec: dict, app: str, start,
                  source: str = "torrent", flag_key: str | None = None) -> None:
    """Radarr or Sonarr (`app`) did not import a finished torrent on its own: ask it once (`start()` starts the
    import and returns (job, problems)), then on each later run look at how that import is doing, without
    waiting. An import still running is not a failure: only one that failed or brought nothing in is a try."""
    h, job = t["hash"], rec.get("import")
    key = flag_key or h
    what_src = "qBittorrent download" if source == "qbit" else "torrent"
    if job is None:
        job, problems = start()
        if job:
            rec["import"] = job
            return
        n = 0
    else:
        status, why = import_status(job)
        if status == "running":
            if time.time() - job["posted"] > IMPORT_NOTE:
                state.flag(key, f'{what_src} "{t["name"]}": {app} is still importing it', "still_importing",
                           name=t["name"], source=source, app=app)
            return
        problems = job["problems"] + ([why] if why else [])
        n = imported(job) if status == "completed" else 0
        del rec["import"]  # only now: had Radarr not answered, the next run asks again
    if n:
        what = "movie(s)" if app == "Radarr" else "episode file(s)"
        finish(state, key, rec, f"imported {n} {what}" + (f" ({'; '.join(problems[:3])})" if problems else ""),
               source=source, app=app, by="keeper", count=n, notes=problems[:3])
        return
    if app == "Radarr":
        rec["status"] = "look"
    rec["tries"] = rec.get("tries", 0) + 1
    why = "; ".join(problems[:3]) or f"{app} imported nothing"
    state.flag(key, f'{what_src} "{t["name"]}": {"TV " if app == "Sonarr" else ""}import failed: {why}',
               "import_failed", name=t["name"], source=source, app=app, detail=why)
    if rec["tries"] >= 3:
        rec["status"] = "done"


def library_has(t: dict) -> bool:
    """True if every main video of a finished torrent is hardlinked elsewhere (the library copy exists)."""
    vids = main_videos(t["files"])
    if not vids:
        return False
    try:
        return all(os.stat(os.path.join(t["save_path"], v["name"])).st_nlink > 1 for v in vids)
    except OSError:
        return False


def library_index() -> tuple[set, dict]:
    """Every file in Media/Movies and Media/TV: their inodes, and a path for each (name, size)."""
    inodes, by_name = set(), {}
    for root in (MOVIE_ROOT, TV_ROOT):
        for folder, _, names in os.walk(root):
            for name in names:
                path = os.path.join(folder, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue  # a symlink (even to the torrent's own file) or a pipe is no copy of anything
                inodes.add((st.st_dev, st.st_ino))
                by_name.setdefault((name, st.st_size), path)
    return inodes, by_name


def same_bytes(a: str, b: str, size: int) -> bool:
    """True if two files of `size` bytes hold the same bytes. Files over COMPARE_MAX are not read (that would
    stall the loop for minutes) and count as different, as does a file that cannot be read: on doubt the
    torrent's copy is kept."""
    if size > COMPARE_MAX:
        return False
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def without_library_copy(t: dict, library: tuple[set, dict]) -> list[str]:
    """The torrent's files on disk that Media has no copy of: neither the same file (a hardlink) nor one with
    the same name, size and bytes. Deleting the torrent's data would lose these."""
    inodes, by_name = library
    out = []
    for f in t["files"]:
        path = os.path.join(t["save_path"], f["name"])
        try:
            st = os.stat(path)
        except FileNotFoundError:
            continue  # never downloaded (unticked): nothing to lose
        except OSError:
            out.append(f["name"])  # cannot tell: keep it
            continue
        twin = by_name.get((os.path.basename(path), st.st_size))
        if (st.st_dev, st.st_ino) not in inodes and not (twin and same_bytes(path, twin, st.st_size)):
            out.append(f["name"])
    return out


def enforce_seed_time(state: State) -> None:
    """Movie/TV torrents: stop seeding after SEED_MINUTES; once stopped and already in the library,
    remove them from Transmission. The data goes too only when Media has a copy of every file (most are
    hardlinks, so they stay); otherwise it stays in Torrents/ and the report lists it."""
    now = time.time()
    library = None
    for t in torrents():
        if not t["category"] or t["progress"] < 1 or t["busy"]:
            continue
        time_up = bool(t["done_at"]) and now - t["done_at"] > SEED_MINUTES * 60
        if not t["stopped"]:
            if time_up:
                transmission("torrent-stop", write=True, ids=[t["hash"]])
                state.event(f"seeding time reached, stopped: {t['name']}", "seed_stopped", name=t["name"],
                            days=round(SEED_MINUTES / 1440, 1))
            continue
        if not (time_up or t["ratio"] >= RATIO):
            continue  # paused by hand, not finished seeding: leave it
        if not library_has(t) or state.data["torrents"].get(t["hash"], {}).get("status") not in ("done", "radarr", None):
            continue
        library = library or library_index()
        lost = without_library_copy(t, library)
        transmission("torrent-remove", write=True, ids=[t["hash"]], **{"delete-local-data": not lost})
        if lost:
            if not DRY_RUN:
                state.data["kept"][t["hash"]] = {"name": t["name"], "path": t["content_path"], "files": lost, "ts": now}
            state.event(f"finished seeding, removed from Transmission; its files stay in Torrents/ "
                        f"({len(lost)} not in Media): {t['name']}", "seed_done", name=t["name"], kept=len(lost))
        else:
            state.event(f"finished seeding, removed from Transmission (library copy kept): {t['name']}", "seed_done",
                        name=t["name"], kept=0)


def movie_titles(matches) -> list[str]:
    """'Title (Year)' for each match, each once (a movie in two parts is one title)."""
    return list(dict.fromkeys(f"{m['title']} ({m['year']})" if m.get("year") else m["title"] for m in matches))


def finish(state: State, h: str, rec: dict, how: str, source: str = "torrent", **data) -> None:
    """A torrent is in the library. `data` says which app imported it (app) and whether it did so on its own
    (by="app") or because the keeper asked (by="keeper")."""
    rec["status"] = "done"
    rec["finished"] = time.time()
    state.unflag(h)
    titles = movie_titles((rec.get("files") or {}).values()) or ([rec["series"]] if rec.get("series") else [])
    state.event(f"sorted: {rec['name']} - {how}", "imported", name=rec["name"], titles=titles, source=source, **data)


# ----------------------------------------------------------------------------- loose items (pyLoad output) and tidy

def is_empty_tree(p: Path) -> bool:
    """Only folders all the way down. A symlink is content, never followed."""
    return not p.is_symlink() and p.is_dir() and all(is_empty_tree(c) for c in p.iterdir())


def remove_empty_dirs(p: Path) -> None:
    """Remove the empty folders in `p`, deepest first, then `p` itself if that leaves it empty. Never a file."""
    if DRY_RUN or p.is_symlink():
        return
    for folder, _, _ in os.walk(p, topdown=False):
        try:
            os.rmdir(folder)
        except OSError:
            pass  # not empty


def tree_files(p: Path) -> list[Path]:
    """The regular files of a loose item (or the item itself). Symlinks are skipped, never followed."""
    if p.is_symlink():
        return []
    return [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file() and not f.is_symlink()]


def quiet(p: Path, now: float, secs: int = 1800) -> bool:
    """Nothing in it changed for `secs` and no partial download files: the download is finished."""
    for f in [p, *tree_files(p)]:
        try:
            if now - f.lstat().st_mtime < secs or PARTIAL_RE.search(f.name):
                return False
        except OSError:
            return False
    return True


def start_loose_import(state: State, p: Path) -> bool:
    """A finished loose download (pyLoad) that is a movie or a show: ask Radarr or Sonarr to move it into the
    library. The import is kept in state.data["pyload"] and followed by follow_loose_import; the item stays in
    Downloads until it ends. True if an import started; False sends the item to Files/."""
    if p.is_symlink():
        links = [p]
    elif p.is_dir():
        links = [f for f in p.rglob("*") if f.is_symlink()]
    else:
        links = []
    files = [f for f in tree_files(p) if is_video(f.name)]
    vids = main_videos([{"name": str(f.relative_to(p.parent)), "size": f.stat().st_size} for f in files])
    if links and (vids or any(is_video(f.name) for f in links)):  # Radarr and Sonarr would follow them
        state.flag(p.name, f"loose download \"{p.name}\": holds symlinks, so it was not imported (moved to Files/)",
                   "symlinks", name=p.name, source="loose")
        return False
    if not vids:
        return False
    c = classify(p.name, vids)
    if c["kind"] == "other":
        return False
    if c["kind"] == "look" and not c["files"]:
        state.flag(p.name, f"loose download \"{p.name}\": {c['why']} (moved to Files/)", "unmatched",
                   name=p.name, source="loose", app="Radarr", detail=c["why"])
        return False
    if c["kind"] == "tv":
        app, titles = "Sonarr", [c["series"]["title"]]
        job, problems = sonarr_import(str(p), ensure_series(c["series"], p.name), None, "move")
    else:
        by_file = {}
        for rel, m in c["files"].items():
            mid = ensure_movie(m, f"{p.name} {rel}")
            by_file[str(p.parent / rel)] = mid
            by_file[os.path.basename(rel)] = mid
        app, titles = "Radarr", movie_titles(c["files"].values())
        job, problems = manual_import(str(p), by_file, None, "move")
    if not job:
        what = "TV import" if c["kind"] == "tv" else "import"
        why = "; ".join(problems[:3])
        state.flag(p.name, f"loose download \"{p.name}\": {what} failed: {why} (moved to Files/)", "import_failed",
                   name=p.name, source="loose", app=app, detail=why)
        return False
    job.update(titles=titles, look=c["why"] if c["kind"] == "look" else "")
    state.data["pyload"][p.name] = job
    log(f"asked {job['app']} to import {p.name} -> {', '.join(titles)}")
    return True


def follow_loose_import(state: State, name: str, job: dict) -> None:
    """A pyLoad download's import, looked at once per run without waiting. Once it completed, what Radarr or
    Sonarr left moves into Files/. When it failed, the item stays in Downloads (part of it may have moved) and
    stays listed until it is gone."""
    imports, p, app = state.data["pyload"], DOWNLOADS / name, job["app"]
    if "failed" in job:
        if not os.path.lexists(p):
            del imports[name]
            state.unflag(name)
        return
    status, why = import_status(job)
    if status == "running":
        if time.time() - job["posted"] > IMPORT_NOTE:
            state.flag(name, f"loose download \"{name}\": {app} is still importing it", "still_importing",
                       name=name, source="loose", app=app)
        return
    if status == "failed":
        job["failed"] = why
        state.flag(name, f"loose download \"{name}\": {why}. It stays in Downloads, since {app} may have moved part "
                         "of it", "import_failed", name=name, source="loose", app=app, detail=why, left="Downloads")
        return
    n = imported(job)
    del imports[name]  # only now: had Radarr not answered, the next run asks again
    state.unflag(name)
    titles = job["titles"] if isinstance(job["titles"], list) else [job["titles"]]  # 1.0.3 kept one string
    if n:
        episodes = f" ({n} episode file(s))" if app == "Sonarr" else ""
        state.event(f"sorted: {name} -> {', '.join(titles)}{episodes}", "imported", name=name, titles=titles,
                    source="loose", app=app, by="keeper", count=n)
        if job["look"]:
            state.flag(name, f"loose download \"{name}\": {job['look']} (rest moved to Files/)", "unmatched",
                       name=name, source="loose", app=app, detail=job["look"])
    else:
        why = "; ".join(job["problems"][:3]) or f"{app} imported nothing"
        state.flag(name, f"loose download \"{name}\": import failed: {why} (moved to Files/)", "import_failed",
                   name=name, source="loose", app=app, detail=why)
    if os.path.lexists(p):
        remove_empty_dirs(p)  # anything Radarr or Sonarr left (nfo, notes, photos) moves into Files/
    if os.path.lexists(p):
        move_to_files(state, p, "leftover" if n else "look")


def move_to_files(state: State, p: Path, why: str) -> None:
    """`why`: leftover (what an import left), look (it could not be imported) or other (not a movie or show)."""
    files_dir = DOWNLOADS / "Files"
    stem, suffix = (p.stem, p.suffix) if p.is_file() else (p.name, "")
    dest = files_dir / p.name
    i = 2
    while os.path.lexists(dest):  # a broken symlink there is still taken
        dest = files_dir / f"{stem} ({i}){suffix}"
        i += 1
    if not DRY_RUN:
        shutil.move(str(p), str(dest))
        look = state.data["needs_look"].get(p.name)
        if isinstance(look, dict):
            look["path"] = f"Files/{dest.name}"  # where it waits for the owner now (prune_needs)
    state.event(f"moved loose item into Files/: {p.name}", "to_files", name=p.name, dest=dest.name, why=why)


def within(path: str, folder: str) -> bool:
    """True if `path` is `folder` or inside it. Both are normalised."""
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def held_by_torrent(p: Path, held: list[tuple[str, bool]]) -> bool:
    """True if a torrent's data or save folder is this item or inside it, or the item is inside a torrent's data.
    `held` is (path, is the torrent's data) for every torrent. A save folder above the item, such as Downloads
    itself, holds only that torrent's own data, which its data path names."""
    item = os.path.normpath(p)
    return any(within(path, item) or (data and within(item, path)) for path, data in held)


def loose_error(name: str, e: Exception) -> tuple[str, dict]:
    return (f"loose download \"{name}\": {type(e).__name__}: {e} (tried again every run)",
            {"name": name, "source": "loose", "detail": f"{type(e).__name__}: {e}"})


def tidy(state: State) -> None:
    held = [(os.path.normpath(t[k]), k == "content_path")
            for t in (qbit("/torrents/info") or []) + torrents() for k in ("content_path", "save_path") if t.get(k)]
    (DOWNLOADS / "Files").mkdir(exist_ok=True)
    imports, errors = state.data["pyload"], {}
    for name, job in list(imports.items()):
        try:
            follow_loose_import(state, name, job)
        except Exception as e:  # Radarr or Sonarr not answering: asked again next run
            errors[f"loose error {name}"] = loose_error(name, e)
    now = time.time()
    for p in list(DOWNLOADS.iterdir()):
        if p.name in LAYOUT or p.name.startswith(".") or p.name in imports:
            continue
        if p.name.lower() in APP_LITTER and is_empty_tree(p):
            remove_empty_dirs(p)
            log(f"removed empty app folder {p.name}/")
            continue
        if held_by_torrent(p, held) or not quiet(p, now):
            continue
        try:
            if not start_loose_import(state, p) and os.path.lexists(p):
                move_to_files(state, p, "look" if p.name in state.data["needs_look"] else "other")
        except Exception as e:  # one item an app refuses, or that cannot be read or moved, must not stop the rest
            errors[f"loose error {p.name}"] = loose_error(p.name, e)
    set_errors(state, "loose error ", errors)


QBIT_LOOSE = "qbit "  # Needs you key prefix: a finished qBittorrent movie or show nobody sorts


def handle_qbit(state: State) -> None:
    """Finished qBittorrent torrents in CATEGORY or TV_CATEGORY are imported once via Radarr or Sonarr as a copy
    (hardlink), so qBittorrent keeps seeding its files. Never pauses, removes, re-categorises or deletes."""
    if not QBIT:
        return
    errors = {}
    for t in qbit("/torrents/info") or []:
        h = str(t.get("hash", "")).lower()
        cat = t.get("category") or ""
        if not h or cat not in (CATEGORY, TV_CATEGORY) or (t.get("progress") or 0) < 1:
            continue
        try:
            sort_qbit(state, t)
        except Exception as e:
            name = t.get("name") or h
            errors[f"qbit error {h}"] = (
                f'qBittorrent download "{name}": {type(e).__name__}: {e} (tried again every run)',
                {"name": name, "source": "qbit", "detail": f"{type(e).__name__}: {e}"})
    set_errors(state, "qbit error ", errors)


def sort_qbit(state: State, t: dict) -> None:
    seen = state.data["qbit"]
    h = str(t.get("hash", "")).lower()
    cat = t.get("category") or ""
    name = t.get("name") or h
    content = os.path.normpath(t.get("content_path") or "")
    save = os.path.normpath(t.get("save_path") or (os.path.dirname(content) if content else TORRENTS_DIR))
    rec = seen.get(h)
    if rec and rec.get("status") in ("done", "other"):
        return
    if not t.get("content_path") or not os.path.exists(content):
        return
    key = f"qbit:{h}"
    qt = {"hash": h, "name": name, "save_path": save, "content_path": content}
    if not rec:
        raw = qbit(f"/torrents/files?hash={h}") or []
        files = [f for f in raw if isinstance(f, dict) and "name" in f and "size" in f]
        if not files:
            return
        if library_has({"files": files, "save_path": save}):
            return
        vids = main_videos(files)
        c = classify(name, vids)
        rec = seen[h] = {"name": name, "category": cat, "status": c["kind"], "why": c["why"], "ts": time.time(),
                         "files": {f: {"movieId": 0, **{k: m[k] for k in ("tmdbId", "title", "year")}}
                                   for f, m in c["files"].items()}}
        if c["kind"] == "other":
            if vids:
                app = "Sonarr" if c["why"] == "looks like TV" or cat == TV_CATEGORY else "Radarr"
                if cat == CATEGORY and c["why"] == "looks like TV":
                    state.event(f'qBittorrent "{name}" has category {cat}, looks like TV; using Sonarr',
                                "qbit_mismatch", name=name, category=cat, app="Sonarr")
                rec["status"] = "look"
                state.flag(key, f'qBittorrent download "{name}": {c["why"]}', "unmatched", name=name,
                           source="qbit", app=app, detail=c["why"])
            state.save()
            return
        if c["kind"] == "tv":
            if cat != TV_CATEGORY:
                state.event(f'qBittorrent "{name}" has category {cat}, looks like TV; using Sonarr',
                            "qbit_mismatch", name=name, category=cat, app="Sonarr")
            m = c["series"]
            try:
                rec["seriesId"] = ensure_series(m, name)
            except urllib.error.HTTPError as e:
                rec["status"] = "other"
                state.flag(key, f'qBittorrent download "{name}": could not add {m["title"]} to Sonarr ({e.code})',
                           "add_failed", name=name, source="qbit", app="Sonarr", title=m["title"], code=e.code)
                state.save()
                return
            rec["series"] = m["title"]
        else:
            if cat != CATEGORY and c["files"]:
                state.event(f'qBittorrent "{name}" has category {cat}, looks like a movie; using Radarr',
                            "qbit_mismatch", name=name, category=cat, app="Radarr")
            if c["kind"] == "look":
                state.flag(key, f'qBittorrent download "{name}": {c["why"]}', "unmatched", name=name,
                           source="qbit", app="Radarr", detail=c["why"])
            for f, m in c["files"].items():
                try:
                    rec["files"][f]["movieId"] = ensure_movie(m, f"{name} {f}")
                except urllib.error.HTTPError as e:
                    state.flag(key, f'qBittorrent download "{name}": could not add {m["title"]} to Radarr ({e.code})',
                               "add_failed", name=name, source="qbit", app="Radarr", title=m["title"], code=e.code)
                    if len(c["files"]) == 1:
                        rec["status"] = "look"
                        state.save()
                        return
        state.save()
    elif "import" not in rec:
        raw = qbit(f"/torrents/files?hash={h}") or []
        files = [f for f in raw if isinstance(f, dict) and "name" in f and "size" in f]
        if files and library_has({"files": files, "save_path": save}):
            rec["status"] = "done"
            state.unflag(key)
            state.save()
            return
    if rec.get("status") == "tv":
        follow_import(state, qt, rec, "Sonarr", lambda: sonarr_import(content, rec["seriesId"], None, "copy"),
                      source="qbit", flag_key=key)
        state.save()
        return
    if rec.get("status") not in ("movie", "look") or not rec.get("files"):
        return
    by_file = {}
    for f, m in rec["files"].items():
        if m.get("movieId"):
            by_file[os.path.join(save, f)] = m["movieId"]
            by_file[os.path.basename(f)] = m["movieId"]
    if not by_file:
        return
    follow_import(state, qt, rec, "Radarr", lambda: manual_import(content, by_file, None, "copy"),
                  source="qbit", flag_key=key)
    state.save()


def watch_qbittorrent(state: State) -> None:
    """Flags a finished qBittorrent torrent that holds a movie or episodes, has no category and sits loose in
    Torrents/, until its videos are in the library (hardlinked) or it gets categorised or leaves qBittorrent.
    Categorised movies and shows (CATEGORY / TV_CATEGORY) are imported by handle_qbit; uncategorised ones stay
    loose in Torrents/ and are flagged under Needs you."""
    if not QBIT:
        return
    found = set()
    for t in qbit("/torrents/info") or []:
        h, content = str(t.get("hash", "")).lower(), os.path.normpath(t.get("content_path") or "")
        if not h or t.get("category") or (t.get("progress") or 0) < 1 or not within(content, TORRENTS_DIR) \
                or any(within(content, d) for d in (MOVIES_DL_DIR, TV_DL_DIR, INCOMPLETE_DIR)):
            continue
        files = qbit(f"/torrents/files?hash={h}") or []
        save = t.get("save_path") or TORRENTS_DIR
        videos = main_videos([f for f in files if isinstance(f, dict) and "name" in f and "size" in f])
        try:
            in_library = bool(videos) and all(os.stat(os.path.join(save, v["name"])).st_nlink > 1 for v in videos)
        except OSError:
            in_library = False
        if not videos or in_library:
            continue
        found.add(QBIT_LOOSE + h)
        if QBIT_LOOSE + h in state.data["qbit_dismissed"]:  # the owner dismissed it: left alone while it stays
            continue
        app = "Sonarr" if is_tv(t.get("name") or "") else "Radarr"
        state.flag(QBIT_LOOSE + h, f'qBittorrent download "{t.get("name")}" is not sorted', "qbit_unsorted",
                   name=t.get("name") or h, source="qbit", app=app,
                   path=os.path.relpath(content, str(DOWNLOADS)) if within(content, str(DOWNLOADS)) else content)
    state.data["qbit_dismissed"] = {k: v for k, v in state.data["qbit_dismissed"].items() if k in found}
    for key in [k for k in state.data["needs_look"] if k.startswith(QBIT_LOOSE) and k not in found]:
        name = state.data["needs_look"][key].get("name", key) if isinstance(state.data["needs_look"][key], dict) else key
        state.unflag(key)
        state.event(f"no longer needs a look (sorted or gone from qBittorrent): {name}", "need_cleared", name=name,
                    source="qbit", where="the unsorted qBittorrent downloads")


# ----------------------------------------------------------------------------- needs a look that are gone

def need_subject(key: str, look) -> tuple[str, str]:
    """What a Needs a look entry is about: ("torrent", its hash) or ("loose", the download's name), or ("", "")
    for an entry this version cannot place. Torrent entries are keyed by hash and loose ones by name, either alone
    or after "torrent error " or "loose error "; an entry from 1.0.3 or older is its text alone."""
    source = look.get("source") if isinstance(look, dict) else \
        "torrent" if str(look).startswith('torrent "') else "loose" if str(look).startswith('loose download "') else ""
    if source == "torrent":
        return source, key.removeprefix("torrent error ")
    if source == "loose":
        return source, key.removeprefix("loose error ")
    if source == "qbit":
        if key.startswith(QBIT_LOOSE):
            return source, key.removeprefix(QBIT_LOOSE)
        return source, key.removeprefix("qbit error ").removeprefix("qbit:")
    return "", ""


def loose_places(name: str, look, files: list[str]) -> list[Path]:
    """Where a loose download a Needs a look entry is about may be now. move_to_files records its place in Files/;
    without one (an older entry) it is in Downloads, or in Files/ under its name or a numbered one (`files`)."""
    if isinstance(look, dict) and look.get("path"):
        return [DOWNLOADS / look["path"]]
    stem, suffix = Path(name).stem, Path(name).suffix
    numbered = re.compile(rf"{re.escape(stem)} \(\d+\){re.escape(suffix)}|{re.escape(name)} \(\d+\)")
    return [DOWNLOADS / name, DOWNLOADS / "Files" / name] + [DOWNLOADS / "Files" / f for f in files if numbered.fullmatch(f)]


def prune_needs(state: State) -> None:
    """Drops each Needs a look entry whose subject is gone: a torrent no longer in Transmission, or a loose download
    no longer where it was left. One whose import is still followed stays, and so does an entry this version cannot
    place. While Transmission does not answer, or Downloads cannot be read, nothing is known about what is gone,
    so those entries stay."""
    try:
        hashes = {t["hashString"].lower() for t in transmission("torrent-get", fields=["hashString"]).get("torrents", [])}
    except (OSError, RuntimeError, ValueError):  # not answering: its own status on the page says so
        hashes = None
    try:
        os.listdir(DOWNLOADS)  # unreadable: nothing is known about what is in it
        files = os.listdir(DOWNLOADS / "Files") if os.path.lexists(DOWNLOADS / "Files") else []
    except OSError:
        files = None
    need_qbit = QBIT and any(
        isinstance(look, dict) and look.get("source") == "qbit" and look.get("kind") != "qbit_unsorted"
        for look in state.data["needs_look"].values()
    )
    qbit_hashes = None
    if need_qbit:
        try:
            qbit_hashes = {
                str(t.get("hash", "")).lower()
                for t in qbit("/torrents/info") or []
                if t.get("category") in (CATEGORY, TV_CATEGORY)
            }
        except (OSError, RuntimeError, ValueError):
            qbit_hashes = None
    for key, look in list(state.data["needs_look"].items()):
        source, subject = need_subject(key, look)
        if source == "torrent" and hashes is not None and subject not in hashes:
            where = "Transmission"
        elif source == "qbit" and _get(look, "kind") != "qbit_unsorted" and qbit_hashes is not None and \
                subject not in qbit_hashes:
            where = "qBittorrent"
        elif source == "loose" and files is not None and subject not in state.data["pyload"] and \
                not any(os.path.lexists(p) for p in loose_places(subject, look, files)):
            where = "Files/" if isinstance(look, dict) and str(look.get("path", "")).startswith("Files/") else "Downloads"
        else:
            continue
        name = look.get("name") if isinstance(look, dict) else None
        name = name or (str(look).split('"')[1] if str(look).count('"') >= 2 else subject)
        state.unflag(key)
        state.event(f"no longer needs a look (not in {where} any more): {name}", "need_cleared", name=name,
                    source=source, where=where)


# ----------------------------------------------------------------------------- settings drift + report

def make_library_roots(state: State) -> None:
    """Media/Movies and Media/TV, made as this app's user. Radarr and Sonarr refuse a root folder or a new
    movie or show whose folder does not exist, so this runs first on every tick, before any app answers."""
    if not DRY_RUN:
        for root in (MOVIE_ROOT, TV_ROOT):
            os.makedirs(root, exist_ok=True)


def fix_settings(state: State) -> None:
    """Puts drifted app settings back, each app on its own: one that does not answer is skipped and the others
    are still checked. The step then fails, so it runs again next tick."""
    checks = [("qBittorrent", fix_qbittorrent)] if QBIT else []
    checks += [("Transmission", fix_transmission), ("Radarr", fix_radarr)]
    if KEYS.get("sonarr"):
        checks.append(("Sonarr", fix_sonarr))
    checks += [("Prowlarr", check_prowlarr), ("Jellyfin", check_jellyfin)]
    fixes, failed = [], []  # fixes: (text for the log, kind, facts for the page), see State.event
    for app, check in checks:
        try:
            fixes += check(state)
        except Exception as e:
            failed.append(f"{app}: {type(e).__name__}: {e}")
    for text, kind, data in fixes:
        state.event(text, kind, **data)
    state.data["fixes"] = ([[time.time(), text] for text, _, _ in fixes] + state.data["fixes"])[:50]
    if failed:
        raise RuntimeError("; ".join(failed))


def fix_qbittorrent(state: State) -> list[tuple[str, str, dict]]:
    prefs = qbit("/app/preferences") or {}
    want = {"save_path": TORRENTS_DIR, "temp_path_enabled": True, "temp_path": INCOMPLETE_DIR, "auto_tmm_enabled": True,
            "category_changed_tmm_enabled": True, "torrent_changed_tmm_enabled": True, "upnp": False}
    bad = {k: v for k, v in want.items() if os.path.normpath(str(prefs.get(k))) != os.path.normpath(str(v))
           if not isinstance(v, bool)} | {k: v for k, v in want.items() if isinstance(v, bool) and prefs.get(k) != v}
    fixes = []
    if bad:
        qbit("/app/setPreferences", {"json": json.dumps(bad)})
        fixes.append((f"qBittorrent settings put back: {', '.join(bad)}", "settings",
                      {"app": "qBittorrent", "keys": list(bad)}))
    cats = qbit("/torrents/categories") or {}
    fixed_cats = []
    for cat, path in ((CATEGORY, MOVIES_DL_DIR), (TV_CATEGORY, TV_DL_DIR)):
        cur = cats.get(cat) if isinstance(cats, dict) else None
        if not isinstance(cur, dict):
            qbit("/torrents/createCategory", {"category": cat, "savePath": path})
            fixed_cats.append(cat)
        elif os.path.normpath(str(cur.get("savePath") or "")) != os.path.normpath(path):
            qbit("/torrents/editCategory", {"category": cat, "savePath": path})
            fixed_cats.append(cat)
    if fixed_cats:
        keys = ["movie_category" if c == CATEGORY else "tv_category" for c in fixed_cats]
        fixes.append((f"qBittorrent categories put back: {', '.join(fixed_cats)}", "settings",
                      {"app": "qBittorrent", "keys": keys}))
    return fixes


def fix_transmission(state: State) -> list[tuple[str, str, dict]]:
    sess = transmission("session-get")
    want = {"download-dir": TORRENTS_DIR, "incomplete-dir": INCOMPLETE_DIR, "incomplete-dir-enabled": True,
            "seedRatioLimited": True, "seedRatioLimit": RATIO, "port-forwarding-enabled": False,
            "rename-partial-files": True}
    bad = {k: v for k, v in want.items() if sess.get(k) != v}
    if not bad:
        return []
    transmission("session-set", write=True, **bad)
    return [(f"Transmission settings put back: {', '.join(bad)}", "settings", {"app": "Transmission", "keys": list(bad)})]


def fix_radarr(state: State) -> list[tuple[str, str, dict]]:
    fixes = fix_clients("Radarr", radarr, "movieDirectory", "movieCategory", MOVIES_DL_DIR)
    roots = radarr("GET", "/rootfolder") or []
    paths = {os.path.normpath(r["path"]): r for r in roots}
    if MOVIE_ROOT not in paths and not DRY_RUN:
        radarr("POST", "/rootfolder", {"path": MOVIE_ROOT})
        fixes.append(("Radarr root folder Media/Movies re-added", "root_added",
                      {"app": "Radarr", "folder": "Media/Movies"}))
    movies = radarr("GET", "/movie") or []
    for p, r in paths.items():
        if p != MOVIE_ROOT and not any(os.path.normpath(m["path"]).startswith(p + "/") for m in movies) and not DRY_RUN:
            radarr("DELETE", f"/rootfolder/{r['id']}")
            fixes.append((f"Radarr extra root folder {p} removed", "root_removed", {"app": "Radarr", "folder": p}))
    return fixes


def fix_sonarr(state: State) -> list[tuple[str, str, dict]]:
    fixes = fix_clients("Sonarr", sonarr, "tvDirectory", "tvCategory", TV_DL_DIR)
    if not any(os.path.normpath(r["path"]) == TV_ROOT for r in sonarr("GET", "/rootfolder") or []) and not DRY_RUN:
        sonarr("POST", "/rootfolder", {"path": TV_ROOT})
        fixes.append(("Sonarr root folder Media/TV re-added", "root_added", {"app": "Sonarr", "folder": "Media/TV"}))
    return fixes


def check_prowlarr(state: State) -> list[tuple[str, str, dict]]:
    """Umbrel's Prowlarr app ships FlareSolverr, and an app update brings it back: noted once each time."""
    if not KEYS.get("prowlarr"):
        return []
    try:
        proxy = bool(http("GET", f"{PROWLARR}/api/v1/indexerproxy", headers={"X-Api-Key": KEYS["prowlarr"]}))
    except (urllib.error.URLError, OSError) as e:
        return [(f"Prowlarr not reachable for the check: {e}", "check_failed", {"app": "Prowlarr", "error": str(e)})]
    fixes = [("NOTE: Prowlarr has an indexer proxy (FlareSolverr) again; remove it if unused", "indexer_proxy", {})] \
        if proxy and not state.data.get("indexer_proxy") else []
    state.data["indexer_proxy"] = proxy
    return fixes


def check_jellyfin(state: State) -> list[tuple[str, str, dict]]:
    """A Jellyfin library on all of Downloads: noted once each time it appears; the page lists it while it lasts."""
    if not KEYS.get("jellyfin"):
        state.data.pop("jellyfin_all_downloads", None)  # without a key nothing is known about the libraries
        return []
    try:
        libs = jellyfin("GET", "/Library/VirtualFolders") or []
    except (urllib.error.URLError, OSError) as e:
        return [(f"Jellyfin not reachable for the check: {e}", "check_failed", {"app": "Jellyfin", "error": str(e)})]
    whole = "/downloads" in [l for v in libs for l in v.get("Locations", [])]
    fixes = [("WARNING: a Jellyfin library points at all of Downloads again", "jellyfin_library", {})] \
        if whole and not state.data.get("jellyfin_all_downloads") else []
    state.data["jellyfin_all_downloads"] = whole
    return fixes


def fix_clients(app: str, arr, dir_field: str, cat_field: str, folder: str) -> list[tuple[str, str, dict]]:
    """Radarr/Sonarr download through Transmission only (into `folder`); qBittorrent stays disabled there.
    Umbrel's media-app configurator can re-add or reset these clients. Returns fix_settings' fixes."""
    fixes = []
    for d in arr("GET", "/downloadclient") or []:
        fields = {f["name"]: f for f in d["fields"]}
        if d["implementation"] == "Transmission":
            if d["enable"] and fields[dir_field].get("value") == folder and not fields[cat_field].get("value"):
                continue
            d["enable"] = True
            fields[dir_field]["value"] = folder
            fields[cat_field]["value"] = ""
            fixes.append((f"{app}: Transmission client put back (enabled, {folder})", "client",
                          {"app": app, "client": "Transmission", "folder": folder}))
        elif d["implementation"] == "QBittorrent" and d["enable"]:
            d["enable"] = False
            fixes.append((f"{app}: qBittorrent client disabled again", "client", {"app": app, "client": "qBittorrent"}))
        else:
            continue
        if not DRY_RUN:
            arr("PUT", f"/downloadclient/{d['id']}", d)
    return fixes


def du(p: Path) -> int:
    total = 0
    seen = set()
    for root, _, files in os.walk(p):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except OSError:
                continue
            if (st.st_ino, st.st_dev) in seen:
                continue
            seen.add((st.st_ino, st.st_dev))
            total += st.st_size
    return total


def report(state: State) -> None:
    lines = ["# Downloads keeper report", "", f"Updated {time.strftime('%Y-%m-%d %H:%M')} (every hour).", ""]
    lines += ["## Needs a look", ""]
    looks = state.data["needs_look"]
    lines += [f"- {v.get('text', '') if isinstance(v, dict) else v}" for v in looks.values()] \
        or ["Nothing. Everything was sorted."]
    lines += ["", "In Radarr, use Wanted → Manual Import (or Activity → Queue) to sort these by hand.", ""]
    kept = {h: k for h, k in state.data["kept"].items() if os.path.lexists(k["path"])}
    if not DRY_RUN:
        state.data["kept"] = kept
    if kept:
        lines += ["## Left in Torrents after seeding", "",
                  "These left Transmission, but Media has no copy of some of their files, so nothing was deleted. "
                  "Keep what you need and delete the rest.", ""]
        for k in kept.values():
            names = [os.path.basename(f) for f in k["files"]]
            more = f" and {len(names) - 10} more" if len(names) > 10 else ""
            lines.append(f"- {os.path.relpath(k['path'], DOWNLOADS)}: {', '.join(names[:10])}{more}")
        lines.append("")
    lines += ["## Space", "", "| Folder | Size |", "|---|---|"]
    space = {name: du(DOWNLOADS / name) for name in ("Media", "Torrents", "Files") if (DOWNLOADS / name).exists()}
    state.data["space"] = space  # the page shows these next to the folders
    lines += [f"| {name} | {web.human(size)} |" for name, size in space.items()]
    lines += ["", "Torrents/Movies and Media/Movies share the same files (hardlinks), so a seeding movie takes space once.", ""]
    old = []
    cutoff = time.time() - 90 * 86400
    files_dir = DOWNLOADS / "Files"
    if files_dir.is_dir():
        for p in files_dir.iterdir():
            try:
                if p.stat().st_mtime < cutoff:
                    old.append(p.name)
            except OSError:
                pass
    state.data["old_files"] = len(old)
    lines += ["## Old items in Files/ (untouched 90+ days, delete if you no longer need them)", ""]
    lines += [f"- {n}" for n in sorted(old)[:50]] or ["None."]
    lines += ["", "## Recent activity", ""]
    lines += [f"- {time.strftime('%m-%d %H:%M', time.localtime(e[0]))} {web.sentence(e)[0]}"
              for e in web.events(state.data)[:30]] or ["None yet."]
    text = "\n".join(lines) + "\n"
    if not DRY_RUN:
        web.atomic_write(web.REPORT_FILE, text, 0o644)  # the page shows only this copy
        web.atomic_write(REPORT, text, 0o644)  # a rename replaces whatever is at the path; a symlink is not followed


# ----------------------------------------------------------------------------- the apps, for the page

def app_checks() -> dict[str, tuple[str, dict | None]]:
    """app -> (an address that answers while it runs, its key as a header; None for an app the keeper needs no key
    for). An empty address means it is not installed (QBIT_URL is empty then)."""
    def key(app: str) -> dict:
        return {"X-Api-Key": KEYS.get(app, "")}
    return {
        "transmission": (TRANSMISSION, None),
        "radarr": (f"{RADARR}/api/v3/system/status", key("radarr")),
        "sonarr": (f"{SONARR}/api/v3/system/status", key("sonarr")),
        "prowlarr": (f"{PROWLARR}/api/v1/system/status", key("prowlarr")),
        "jellyfin": (f"{JELLYFIN}/System/Info", {"Authorization": f'MediaBrowser Token="{KEYS.get("jellyfin", "")}"'}),
        "qbittorrent": (QBIT and f"{QBIT}/api/v2/app/version", None),
        "jellyseerr": (JELLYSEERR and f"{JELLYSEERR}/api/v1/status", None),
        "pyload": (PYLOAD, None),
    }


def app_state(app: str, url: str, headers: dict | None) -> dict:
    """{"state": ok | no_key | bad_key | down | absent, "detail": why} from one request. Any answer means the app
    runs, except 401 or 403 from an app that needs a key (its key is missing or wrong) and a 5xx (it is starting
    or broken). A name Docker cannot resolve means the app is not installed, or stopped."""
    if not url:
        return {"state": "absent", "detail": "not installed"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=APP_TIMEOUT):
            return {"state": "ok", "detail": ""}
    except urllib.error.HTTPError as e:
        e.close()
        if headers is not None and e.code in (401, 403):
            return {"state": "bad_key" if KEYS.get(app) else "no_key", "detail": f"HTTP {e.code}"}
        if e.code >= 500:
            return {"state": "down", "detail": f"HTTP {e.code}"}
        return {"state": "ok", "detail": ""}
    except urllib.error.URLError as e:
        if isinstance(e.reason, socket.gaierror):
            return {"state": "absent", "detail": "not found on Umbrel's network"}
        return {"state": "down", "detail": str(getattr(e.reason, "strerror", None) or e.reason)}
    except (OSError, ValueError) as e:  # a timeout while reading, a malformed address
        return {"state": "down", "detail": str(e) or type(e).__name__}


def check_apps(state: State) -> None:
    """Whether each app the page shows answers, asked all at once so a hung app costs one timeout."""
    checks = app_checks()
    with ThreadPoolExecutor(len(checks)) as pool:
        found = pool.map(lambda item: (item[0], app_state(item[0], *item[1])), checks.items())
        state.data["apps"] = dict(found)


# ----------------------------------------------------------------------------- what the keeper command asks

CLI_FILES = {"keeper": "cli.py", "web.py": "web.py", "VERSION": "VERSION"}  # name in web.CLI_DIR -> file here


def install_cli() -> None:
    """Copies the `keeper` command into the data folder, which the host keeps (Umbrel: app-data/<app id>/data), so
    a shell on the host runs the version that matches this app: python3 <data folder>/cli/keeper status."""
    here = Path(__file__).parent
    web.CLI_DIR.mkdir(parents=True, exist_ok=True)
    for name, src in CLI_FILES.items():
        web.atomic_write(web.CLI_DIR / name, (here / src).read_text(), 0o755 if name == "keeper" else 0o644)


def requests() -> list[Path]:
    """The waiting requests, oldest first: regular files only, so nothing else in the folder wakes the loop."""
    return sorted(p for p in web.REQUESTS.glob("*.json")
                  if not p.name.startswith(".") and not p.is_symlink() and p.is_file())


def request_waiting() -> bool:
    return bool(requests())


def wait(secs: float) -> None:
    """Sleeps until the next run is due, or until the `keeper` command asks for something."""
    end = time.time() + secs
    while time.time() < end and not request_waiting():
        time.sleep(min(1, max(0, end - time.time())))


def do_request(state: State, action: str, need: str) -> tuple[bool, str]:
    """One request: run (this run is it), or dismiss or retry the Needs you entry `need` (its web.Need key)."""
    if action == "run":
        return True, "ran"
    if action not in ("dismiss", "retry"):
        return False, f"unknown action {action!r}"
    if DRY_RUN:
        return False, "this keeper is a dry run (DRY_RUN=1): it saves no state, so there is nothing to change"
    kind, colon, key = need.partition(":")
    looks, kept = state.data["needs_look"], state.data["kept"]
    if kind == "kept" and key in kept:
        if action == "retry":
            return False, "nothing to retry: its files wait in Torrents/ until you sort them, then dismiss it"
        name = str(_get(kept.pop(key), "name") or key)
        state.event(f"dismissed from the keeper command: {name}", "cli", name=name, how=action)
        return True, f"dismissed {name}; its files stay where they are"
    if kind != "look" or key not in looks:
        if not colon:  # errors, an app, jellyfin-library: they clear on their own once fixed
            return False, (f"{need!r} is not something to {action}: `keeper run` tries every step again now, and an "
                           "app's entry clears once the app answers")
        return False, f"no entry {need!r} under Needs you (`keeper needs` lists them)"
    look = looks[key]
    name = str(_get(look, "name") or key)
    done = "it stays sorted by hand"
    if key.startswith(QBIT_LOOSE):
        if action == "retry":
            return False, ("nothing to retry: set its category in qBittorrent to radarr (movies) or tv-sonarr "
                           "(shows) so the keeper imports it, or dismiss it")
        state.data["qbit_dismissed"][key] = time.time()
        done = "it stays off Needs you while it is in qBittorrent"
    if action == "retry":
        source, subject = need_subject(key, look)
        if _get(look, "kind") in ("still_importing", "error"):  # an import may still run: asking again doubles it
            return False, ("nothing to retry: the keeper already tries it every run. `keeper run` tries now, and "
                           "the entry clears on its own once it works")
        if web.importing(state.data, source, subject):
            return False, "Radarr or Sonarr is importing it right now: wait for that import to end, then retry"
        if source == "torrent":
            state.data["torrents"].pop(subject, None)
            done = "this run sorts the torrent again from the start"
        elif source == "qbit":
            state.data["qbit"].pop(subject, None)
            done = "this run imports the torrent again from the start"
        elif source == "loose":
            if not os.path.lexists(DOWNLOADS / subject):
                where = str(_get(look, "path") or "Files/")
                return False, (f"it is not at the top of Downloads (it was left in {where}): move it back there "
                               "first, then retry")
            state.data["pyload"].pop(subject, None)
            done = "this run imports it again once nothing in it changed for 30 minutes"
        else:
            return False, "an entry from an older version cannot be retried: dismiss it instead"
    state.unflag(key)
    state.event(f"{action} from the keeper command: {name}", "cli", name=name, how=action)
    return True, f"{'dismissed' if action == 'dismiss' else 'retrying'} {name}: {done}"


def _get(value, field: str):
    return value.get(field) if isinstance(value, dict) else None


def apply_requests(state: State) -> None:
    """Does what the `keeper` command asked, oldest first, and leaves each answer as <id>.out for it to read."""
    if not web.REQUESTS.is_dir():
        return
    before = state.data.get("last_run") or 0  # the command waits for a run newer than this one: the one now running
    answers = []
    for p in requests():
        try:
            req = json.loads(p.read_text())
            ok, message = do_request(state, str(req.get("action")), str(req.get("id") or ""))
        except (OSError, ValueError, AttributeError) as e:
            ok, message = False, f"unreadable request: {e}"
        answers.append((p, ok, message))
    if answers:
        state.save()  # what was asked is kept even if this run is stopped halfway
    for p, ok, message in answers:
        web.atomic_write(web.REQUESTS / f"{p.stem}.out", json.dumps({"ok": ok, "message": message, "after": before,
                                                                          "dry_run": DRY_RUN}),
                         0o600)
        p.unlink(missing_ok=True)
    for p in web.REQUESTS.glob("*.out"):  # answers nobody read: the command was stopped while it waited
        try:
            if p.stat().st_mtime < time.time() - 86400:
                p.unlink()
        except OSError:
            pass


# ----------------------------------------------------------------------------- main loop

SETTINGS_STEP = "Checking app settings"
REPORT_STEP = "Writing the report"
HOURLY = (SETTINGS_STEP, REPORT_STEP)  # each keeps its own clock in main()


def tick(state: State, hourly=()) -> None:
    """One run. `hourly`: the hourly steps due now."""
    KEYS.clear()
    KEYS.update({app: key for app, (key, _) in web.api_keys().items()})
    web.write_recyclarr_secrets(KEYS)
    problems = state.data["problems"]  # step -> its latest failure; a step that runs fine clears its entry
    steps = [("Doing what the keeper command asked", apply_requests),  # before the steps, so a retry runs now
             ("Creating Media/Movies and Media/TV", make_library_roots),  # with or without a Radarr key
             ("Checking the apps", check_apps)]  # the page shows which apps answer, also without a Radarr key
    keyed = [("Sorting Transmission torrents", handle_torrents), ("Sorting qBittorrent torrents", handle_qbit),
             ("Seeding limits", enforce_seed_time), ("Tidying Downloads", tidy),
             ("Checking qBittorrent for movies and shows", watch_qbittorrent)]
    clear = ("Clearing what is gone", prune_needs)  # after the steps that flag, before the report lists them
    if KEYS["radarr"]:
        problems.pop("Radarr API key", None)
        steps += keyed + [clear]
        steps += [(label, step) for label, step in ((SETTINGS_STEP, fix_settings), (REPORT_STEP, report))
                  if label in hourly]
    else:
        steps.append(clear)
        for label in [label for label, _ in keyed] + list(HOURLY):
            problems.pop(label, None)  # it did not run, so an old failure of it is not what needs the owner now
        problems["Radarr API key"] = "not found in Radarr's settings. Paste it under Settings."
    for label, step in steps:
        try:
            step(state)
            problems.pop(label, None)
        except Exception as e:  # one failing app must not stop the others
            problems[label] = f"{type(e).__name__}: {e}"
            log(f"{label} failed: {e!r}")
            traceback.print_exc()
    state.data["last_run"] = time.time()
    state.save()


def main() -> None:
    web.setup()
    try:
        install_cli()
    except OSError as e:  # the page and the loop work without it
        log(f"could not copy the keeper command into {web.CLI_DIR}: {e}")
    state = State(web.STATE_FILE)
    web.serve()
    log(f"downloads keeper started (every {INTERVAL}s{', DRY RUN' if DRY_RUN else ''}), page on port {web.PORT}")
    due = dict.fromkeys(HOURLY, 0.0)  # hourly step -> when it runs next
    once = "--once" in sys.argv
    while True:
        hourly = [label for label, at in due.items() if once or time.time() >= at]
        tick(state, hourly)
        if KEYS["radarr"]:  # without a Radarr key no hourly step ran
            for label in hourly:
                if label != SETTINGS_STEP or label not in state.data["problems"]:
                    due[label] = time.time() + 3600  # a failed settings check (apps still starting) runs next tick
        if once:
            return
        wait(INTERVAL)


if __name__ == "__main__":
    main()
