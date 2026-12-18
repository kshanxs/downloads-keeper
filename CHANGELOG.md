# Changelog

## Unreleased

- **Movies and shows added in qBittorrent with the `radarr` or `tv-sonarr` category reach the library.**
  Once finished, the keeper imports them once through Radarr or Sonarr as a hardlink/copy (never moving,
  pausing, removing, or re-categorising the torrent or its files, so qBittorrent keeps seeding). Unfinished,
  already-hardlinked, and other-category torrents stay untouched; if the files disagree with the category,
  the keeper follows what they are and notes it.
- **qBittorrent categories repaired hourly.** The hourly settings repair ensures `radarr` saves to
  `Torrents/Movies` and `tv-sonarr` saves to `Torrents/TV`, while keeping qBittorrent disabled in Radarr
  and Sonarr.
- **Flowchart and Needs you wording updated.** The flowchart connects `radarr` and `tv-sonarr` qBittorrent
  downloads to Radarr and Sonarr, keeps other categories dashed as untouched, and tells uncategorised
  qBittorrent movies and shows to set their category to `radarr` or `tv-sonarr`.

## 1.0.6

- **Single-page redesign with a live interactive flowchart.** Replaced the four hidden tabs with one page and
  a sticky jump bar (`Needs`, `Now`, `Flow`, `Activity`, `Settings`). Needs you collapses to one green line
  when empty; Now shows in-flight torrents and pyLoad imports, storage usage across `Media/`, `Torrents/`,
  and `Files/`, and grouped app pills; Activity adds category filter chips and a `Show 5` / `Show all` toggle;
  Settings splits API keys and the port 9092 phone login into two cards with password show/hide toggles.
- **Interactive live flowchart.** Shows sources, keeper decisions, staging folders, Jellyfin, and the hourly
  loop in one responsive grid (five columns on desktop, vertical lanes on phones) with live SVG connectors,
  node counts and statuses, click/keyboard node inspection, and **Follow an item** path tracing that survives
  30-second `/live` refreshes. Draws qBittorrent honestly with a dashed untouched path for categorized
  downloads and a dashed warning path to Needs you for uncategorized movies and shows (`qbit_unsorted`).
- **qBittorrent movies and shows nobody sorts are listed.** A finished qBittorrent torrent with no category
  that holds a movie or episodes and sits loose in `Torrents/` never reaches Radarr, Sonarr or Jellyfin, since
  the keeper leaves qBittorrent's torrents alone. It is now listed under Needs you, and in the report, with where
  to import it, until the library has it or it leaves qBittorrent. Dismissing it keeps it off while it stays.

## 1.0.5

- **A page you do not have to scroll.** Four tabs: Overview, Activity, How it works and Settings, each
  about one screen. The Overview puts Needs you beside a tile per app and the five latest events. Each
  thing that needs you is one line until you tap it, except what stops the keeper, which is open. Each
  activity line keeps its reason one tap away. The tabs work without a script and can be bookmarked.
- **The keeper command, for you and for agents.** `keeper status`, `needs`, `events`, `show`, `report`,
  `run`, `retry`, `dismiss` and `set-key`, each with `--json`. `keeper mcp` serves them as MCP tools. Each
  entry under Needs you has an id, what the command can do about it and a hint for an agent. It runs in the
  container, and on the host from the app's data folder, where the app copies it on every start.
- **Run, retry and dismiss go through the keeper loop.** The command leaves a request and the loop
  wakes at once, does it first in its next run and answers, so only the loop writes its state. Retry makes the
  keeper forget a torrent or download so it is sorted again from the start; dismiss takes an entry off
  Needs you. The activity list records both.

## 1.0.4

- **A page that explains itself.** It says what the app does, shows how Jellyseerr, Transmission,
  pyLoad, qBittorrent, Radarr, Sonarr, Prowlarr, Recyclarr and Jellyfin connect through the keeper's
  folders, whether each app answers, what needs you and where to fix it, what it did recently and
  why, and the rules it follows. Settings come last and work as before. The status refreshes every
  30 seconds without a reload, on a phone too, in light and dark.
- **On a phone, Needs you comes first.** How it connects folds into a short list of the apps and whether
  each answers; tap one to see what the keeper uses it for. A wide screen shows the full diagram.
- **Every app is checked every minute,** also without a Radarr key: connected, key missing or
  refused, unreachable, or not installed.
- **The keeper records why.** Each event and each thing to sort by hand keeps its facts (titles, app,
  reason), so the page and the report say it in plain words. Older entries still show their text.
- **A Jellyfin library on all of Downloads** is noted once when it appears, not every hour, and stays
  under Needs you while it lasts.
- **Needs you forgets what is gone.** An entry clears once its torrent is no longer in Transmission or its
  download is no longer in Downloads or Files/, and the activity list says so. Before, the header could
  say "N things need you" forever. Without a Radarr key, only the missing key is listed, not the old errors
  of steps that cannot run.
- **1.0.3's notes read as sentences:** an import still running says where to look, a failed pyLoad import
  says it stayed in Downloads and why, and an item that failed this run says it is tried again.

## 1.0.3

- **A slow import no longer stalls the keeper.** It asks Radarr or Sonarr for an import once and checks
  on it every minute without waiting, so unticking, sorting, seeding limits, settings and the report
  keep running. 1.0.2 waited up to 10 minutes on every run and asked again each time.
- **An import still running is not a failure.** A torrent stays unsorted until its import ends, and the
  "still importing" note clears when it does.
- **A failed import leaves the download in place.** A pyLoad download whose import failed stays in
  Downloads and the report lists it, since part of it may already be in the library.
- **Folders holding a torrent are left alone,** however deep the torrent saves inside them.
- **One app, torrent or download that fails no longer stops the rest.** Each is listed under Needs a
  look and tried again next run. Media/Movies and Media/TV are made even without a Radarr key.
- **The report keeps its own hour,** even while the settings check is retried every minute.
- **A broken symlink at the top of Downloads moves to Files,** and a folder whose only videos are
  symlinks gets a note.
- **The page refuses a bad Content-Length and a NUL in a password,** and shows a report table that is
  only a separator line.

## 1.0.2

- **Media/Movies and Media/TV are made first,** on every run, even while the other apps are still
  starting. A settings check that failed (an app not answering yet) runs again a minute later, not an
  hour later.
- **Nothing moves while Radarr or Sonarr still imports it.** An import that takes longer than 10 minutes
  is no longer taken as done: a pyLoad download stays in Downloads until it ends, and a torrent is not
  called sorted.
- **Symlinks are never followed.** A symlink in Media is not a copy of a torrent's file, a download holding
  symlinks is not handed to Radarr or Sonarr, a broken symlink in Files is not replaced, and an app folder
  holding a symlink is not taken for empty.
- **No long reads on the loop.** A same-name file in Media that is not a hardlink is compared only up to
  64 MB; a larger one counts as different, so the torrent's copy is kept.
- **The password limit is in bytes,** 8 to 256, and the page says so.
- **DRY_RUN keeps no state,** so a dry run never stops the real run from handling a torrent.

## 1.0.1

- **Files the library lacks stay.** After seeding, a torrent's data is deleted only when Media has a
  copy of every file. Otherwise its folder stays in Torrents and the report lists it.
- **Leftovers move to Files.** After a pyLoad import, only empty folders are removed.
- **Safer report.** The page shows the app's own copy, and a symlink in Downloads is never followed.
- **Media/Movies and Media/TV are created** before Radarr and Sonarr use them.
- **Passwords are capped** at 256 bytes.
- **A damaged state.json is set aside** instead of stopping the app.
- **Port 9092 is plain HTTP:** use it over Tailscale.

## 1.0.0

- **An Umbrel app.** Downloads Keeper installs from the kshanx's App community store and ships as one
  image; nothing runs from a source folder any more. Recyclarr and the Transmission phone login come with it.
- **Its own page.** Open the app to see the last run, any problems, where each API key came from and
  the latest Keeper report, and to change settings.
- **No keys to copy.** Radarr, Sonarr and Prowlarr API keys are read from those apps' own settings when
  the app starts. Only Jellyfin's key (optional) is entered on the page, along with any key that could
  not be found.
- **Transmission from your phone.** Set the login for port 9092 on the page; it is stored as an htpasswd
  file (SHA-256 crypt) in the app's data folder.
- **qBittorrent is optional.** Without it installed, the keeper skips its checks instead of failing.
- **Quieter Prowlarr check.** An indexer proxy (FlareSolverr) is noted once when it appears, not every hour.
