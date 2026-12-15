# Changelog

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
