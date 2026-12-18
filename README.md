# Downloads Keeper

An [Umbrel](https://umbrel.com) app that keeps the **Downloads** folder sorted and hands every movie to
Radarr and every TV show to Sonarr, which file them for Jellyfin. It also runs
[Recyclarr](https://recyclarr.dev) for TRaSH Guides quality profiles, and gives phone apps their own
login to Transmission.

Install it from the **kshanx's App** community store:
`https://github.com/kshanxs/kshanxs-umbrel-store` (App Store → ⋯ → Community App Stores).

It needs Transmission, Radarr and Sonarr from the Umbrel App Store. It also works with qBittorrent,
Prowlarr, Jellyfin and pyLoad when they are installed.

## Two torrent clients, two jobs

Transmission is for movies and TV: Radarr and Sonarr use it, and the keeper sorts what you add there by
hand. qBittorrent, if you have it, is for everything else (programs, games, music); if you add a movie or
show there with the `radarr` or `tv-sonarr` category, the keeper imports it as a hardlink once it finishes
while leaving qBittorrent's torrent and files untouched to keep seeding. Torrents in qBittorrent with any
other category (or none) stay untouched, so installers download normally there.

## Layout

```
Downloads/
├── Torrents/              torrent clients save here; anything not a movie or show stays here
│   ├── _incomplete/       unfinished torrents
│   ├── Movies/            movie torrents while they seed (Radarr's folder / qBittorrent radarr category)
│   └── TV/                TV torrents while they seed (Sonarr's folder / qBittorrent tv-sonarr category)
├── Media/
│   ├── Movies/            Radarr's library (point a Jellyfin movie library here)
│   └── TV/                Sonarr's library (point a Jellyfin shows library here)
├── Files/                 everything else (finished pyLoad downloads, your own files)
└── Keeper report.md       hourly copy of the report: what needs a look, space, old files, recent activity
```

## How a movie flows

- **Added in Transmission:** as soon as the file list is known, the keeper unticks executables
  (`.exe`, `.msi`, `.bat`, `.scr`, ...: common malware in fake movie torrents) and checks the names
  against TMDB through Radarr. A movie (or a pack of movies) moves to `Torrents/Movies`, gets seeding
  limits (ratio 2 or 7 days, then stop) and is added to Radarr without a search. When it finishes,
  Radarr imports it as a hardlink into `Media/Movies/Title (Year) [tmdbid-N]/` (no extra space) and
  tells Jellyfin. If Radarr cannot do it alone within 3 minutes (packs, odd names), the keeper asks it
  to import each file explicitly, once, and checks on that import every minute without waiting for it
  (one still running after 10 minutes is listed until it ends). After seeding, the torrent is removed from Transmission (by Radarr at ratio 2,
  by the keeper after 7 days, only once the library copy exists); the library copy stays. The keeper
  deletes the torrent's own files only when `Media/` has a copy of every one of them: a hardlink, or a
  file with the same name, size and bytes (compared up to 64 MB; a symlink in `Media/` never counts).
  If a subtitle, a sample or an episode was not imported, the folder stays in `Torrents/` and the report
  lists it under "Left in Torrents after seeding".
- **TV added in Transmission:** recognised through Sonarr's parser and lookup, the show is added to
  Sonarr (monitored, but no episodes monitored and no search), the torrent moves to `Torrents/TV`, and
  Sonarr imports the episodes by hardlink into `Media/TV/Show (Year) [tvdbid-N]/`. The same 3-minute
  fallback applies.
- **Requested in Radarr, Sonarr or Jellyseerr:** they search, download through Transmission, import and
  tell Jellyfin. The keeper leaves these alone.
- **pyLoad:** it saves to the top of Downloads. Once a loose item there has not changed for 30 minutes,
  a movie or show is moved into the library through Radarr or Sonarr and anything else moves into `Files/`.
  While Radarr or Sonarr is still importing it, the item stays where it is. If the import fails, the item
  stays in Downloads (part of it may already be in the library) and the report lists it. An item holding
  symlinks is never imported, since Radarr and Sonarr would follow them: it moves into `Files/` as it is
  and the report says so. A folder holding a torrent's files, at any depth, is never touched.
- **Added in qBittorrent:** if you set its category to `radarr` (movies, saved in `Torrents/Movies`) or
  `tv-sonarr` (shows, saved in `Torrents/TV`), once it finishes the keeper asks Radarr or Sonarr to import it
  as a hardlink (never a move) into `Media/` and tell Jellyfin; if the files actually look like the other type
  (such as a TV pack in `radarr`), it follows what they are and notes it. The keeper never pauses, removes,
  re-categorises or deletes qBittorrent torrents or their files, so qBittorrent keeps seeding. Torrents with
  any other category stay untouched; finished uncategorised movies or shows loose in `Torrents/` are flagged
  under "Needs you" until you set their category or sort them. Other torrents in Transmission (music,
  software, unknown) stay where they are.

Anything it cannot match is listed under "Needs you" on the app's page, with why and where to fix it,
and under "Needs a look" in `Keeper report.md`, as is a torrent or download that an app refused (the
others are still sorted; it is tried again every minute). Sort it in Radarr → Wanted → Manual Import.
An entry clears by itself once its torrent is no longer in Transmission or qBittorrent, or its download is
no longer in Downloads or `Files/`.
The keeper never deletes your files. It removes only empty folders, and anything left next to an
imported pyLoad download (an nfo, your notes, photos) moves into `Files/`.

`Media/Movies` and `Media/TV` are created whenever they are missing, before anything else runs. Every
hour it also puts drifted settings back: qBittorrent folders and `radarr`/`tv-sonarr` categories,
Transmission folders and seeding ratio, Radarr's and Sonarr's root folders, and Radarr and Sonarr
downloading through Transmission (qBittorrent disabled there). Each app is checked on its own, so one that does not answer yet (right after
the Umbrel starts) does not hold up the others, and the check runs again a minute later instead of an hour
later. The report keeps its own hourly clock. Umbrel's
media-app set-up can reset these when an app is reinstalled. With Prowlarr it notes once each time an
indexer proxy such as FlareSolverr appears (Umbrel's Prowlarr app ships one, and an update brings it
back), and with a Jellyfin key it warns when a Jellyfin library points at all of Downloads.

## The app's page

Open Downloads Keeper on Umbrel. The header shows what it does, when it last ran, and the overall state:
all good, how many things need you, or the worst problem by name. Below it is a sticky section bar for
jumping straight to **Needs**, **Now**, **Flow**, **Activity**, or **Settings** on one page:

- **Needs**: what the keeper could not sort on its own (stoppers like a down app or missing key open first,
  followed by unmatched items, failed imports, kept files, and unsorted qBittorrent movies or shows in
  `Torrents/`), with why, where to fix it, and a button to trace the item in the flowchart. Collapses to a
  single green bar when nothing needs you.
- **Now**: torrents and pyLoad downloads currently in flight, loose qBittorrent items, folder space across
  `Media/`, `Torrents/`, and `Files/` (plus files untouched for 90+ days), and grouped app status pills that
  jump to that step in the flowchart.
- **Flow**: a live interactive flowchart from sources (Transmission, qBittorrent, pyLoad, Radarr/Sonarr/Jellyseerr
  requests) through the keeper's checks and staging folders to Jellyfin, plus the hourly repair and report loop.
  Live counts and statuses appear on each box. Selecting a box opens an inspector with rules, active items,
  and recent events; **Follow an item** highlights an active item's exact path, including the `radarr`/`tv-sonarr`
  qBittorrent paths to Radarr/Sonarr and the dashed warning path for uncategorized qBittorrent media. The rules
  and the latest Keeper report sit in drawers underneath.
- **Activity**: what it did, grouped by day, with filter chips (`All`, `Imports`, `Needs & errors`, `Seeding`,
  `Settings`) and a `Show 5` / `Show all` toggle. Tap a row for the reason.
- **Settings**: side-by-side cards for API keys and the Transmission phone login on port 9092.

The page works without JavaScript (every section is readable and forms post normally). With JavaScript, the
status, counts, and flowchart update every 30 seconds in place without losing your selected node or traced
item, in light or dark mode.

**API keys.** Radarr, Sonarr and Prowlarr keys are read from those apps' own settings
(`config.xml`) when Downloads Keeper starts, so there is nothing to copy. Restart Downloads Keeper after
reinstalling one of them. Prowlarr and Jellyfin are optional. Jellyfin's key (Jellyfin → Dashboard →
API Keys) is entered on the page, like any key that could not be found. A key saved on the page wins
over a found one.

## The keeper command, for you and for agents

`keeper` reads what the page shows and can do what the page cannot: run now, retry or dismiss an entry
under Needs you, and save a key. Every answer has a `--json` form, and `keeper mcp` serves the same
commands as MCP tools, so an agent can find and fix problems on its own.

```sh
keeper status            # the overall state, what needs you (with ids), and each app
keeper needs             # each entry: why, where to fix it, what keeper can do, and a hint for an agent
keeper events -n 50      # what it did and why
keeper show 'look:<id>'  # the keeper's raw record behind an entry
keeper run               # run now, and wait for it
keeper retry 'look:<id>' # forget what the keeper decided, so this run sorts it again (after fixing the cause)
keeper dismiss '<id>'    # take an entry off Needs you once it is sorted by hand
keeper set-key sonarr    # save an API key read from stdin, as Settings does
keeper mcp               # MCP over stdio: every command above but set-key, which keeps keys out of transcripts
```

It runs in the app's container (`docker exec <container> keeper status`), and on the host without Docker:
the app copies the command into its data folder on every start, so it always matches the running
version. On Umbrel, as the `umbrel` user:

```sh
python3 ~/umbrel/app-data/kshan-downloads-keeper/data/cli/keeper status
```

An MCP client on another machine starts it over ssh:

```json
{"command": "ssh", "args": ["umbrel@umbrel.local", "python3",
  "~/umbrel/app-data/kshan-downloads-keeper/data/cli/keeper", "mcp"]}
```

The command only reads `state.json`. Run, retry and dismiss are requests it leaves in `requests/`; the
keeper loop wakes at once, carries them out first in its next run and answers, so the loop stays the
only writer of its state. Files are never touched: a retried download that was moved into Files/ has to
go back to the top of Downloads by hand first.

## Transmission from your phone

Umbrel's own Transmission page needs an Umbrel login, which phone apps cannot do. Downloads Keeper
opens Transmission on port **9092** with its own username and password, set on the app's page. Until
you set one, port 9092 refuses everyone.

Port 9092 is plain HTTP. The password (HTTP basic auth) and everything Transmission sends cross the
network unencrypted, and the port is open on every network the Umbrel is on, your home network included.
Use it over Tailscale, which encrypts the connection. On your home network, anyone who can watch the
traffic can read the password. Never forward port 9092 to the internet. The app cannot limit the port
to Tailscale alone: Docker would have to bind it to the Tailscale address, and the app would then fail
to start whenever Tailscale comes up after it.

In the phone app:

| Setting | Value |
|---|---|
| Address | your Umbrel's Tailscale name or IP |
| Port | `9092` |
| RPC path | `/transmission/rpc` |
| HTTPS | off (Tailscale encrypts the connection) |
| Web UI in a browser | `http://<umbrel>:9092/transmission/web/` |

## Recyclarr

Recyclarr syncs TRaSH Guides every day at 04:30 (Umbrel's time zone). Radarr gets the "HD Bluray + WEB"
(default) and "UHD Bluray + WEB" profiles, and Sonarr gets "WEB-1080p" (default) and "WEB-2160p", each
with their custom formats, quality sizes and the Jellyfin naming formats. The keeper adds new movies and
shows with the 4K profile when the release is 2160p, 4K or UHD, otherwise the 1080p one.

The config is `recyclarr/recyclarr.yml` in the app's data folder: the default from this repository is
written once, then it is yours to edit. The API keys come from `recyclarr/secrets.yml` next to it, which
the keeper keeps current.

## Files

Everything lives in the app's data folder (`~/umbrel/app-data/kshan-downloads-keeper/data/` on Umbrel):

| File | What |
|---|---|
| `state.json` | what the keeper has seen and done (a damaged one is set aside as `state.json.bad-<time>`) |
| `report.md` | the Keeper report the page shows (`Keeper report.md` in Downloads is a copy) |
| `api-keys.json` | keys saved on the page |
| `transmission-remote/htpasswd` | the phone login for port 9092 (SHA-256 crypt) |
| `recyclarr/` | Recyclarr's config, secrets and cache |
| `requests/` | what the `keeper` command asked, and the keeper's answers |
| `cli/` | the `keeper` command for the host, copied on every start |

## Settings for advanced use

Environment variables at the top of `keeper.py` change the interval, seeding limits, quality profile
names and service addresses. `DRY_RUN=1` logs what it would do without changing anything; it saves no state, so the page shows no
runs and a later real run starts fresh. On Umbrel they
go in the app's `docker-compose.yml`.

## Development

Standard library Python 3.13, no packages.

```sh
python3 -m unittest -v
python3 demo.py          # the page with made-up state on http://127.0.0.1:8765/ (--calm: nothing to do)
```

`keeper.py` is the sorting loop, `web.py` the page and settings, `cli.py` the `keeper` command. The keeper records each event with a
kind and its facts in `state.json`; `web.sentence` turns them into the page's sentences. Releases: bump `VERSION`, add a
`## x.y.z` section to `CHANGELOG.md` and push to `main`. The workflow tests, builds the image for amd64
and arm64, pushes it to `ghcr.io/kshanxs/downloads-keeper`, tags the release, and the store's hourly
check moves the app to the new image (pinned by digest).

## License

[MIT](LICENSE), © 2026 kshanxs.
