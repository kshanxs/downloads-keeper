"""The app's page with made-up state, for working on the page: python3 demo.py [port] [--calm]

Serves on 127.0.0.1 only (default port 8765), from a throwaway data folder; nothing here talks to any app.
The state has a few days of activity, things that need the owner (including an import Radarr is still running
and an unsorted qBittorrent movie in Torrents/), Sonarr unreachable and Jellyfin without a key. It also holds
a need whose torrent has left Transmission: the keeper's own prune_needs takes it off before the page is
served, as a tick would. --calm shows the page with every app answering and nothing to do. Not part of the image.
"""

import json
import os
import sys
import tempfile
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

if any(a in ("-h", "--help") for a in sys.argv[1:]):
    print(__doc__.strip())
    sys.exit(0)

ROOT = Path(tempfile.mkdtemp(prefix="keeper-demo-"))
os.environ["DATA_DIR"] = str(ROOT / "data")
os.environ["DOWNLOADS"] = str(ROOT / "downloads")
os.environ.setdefault("FOUND_RADARR_KEY", "0123456789abcdef0123456789abcdef")  # made up, and never shown
os.environ.setdefault("FOUND_SONARR_KEY", "fedcba9876543210fedcba9876543210")
os.environ.setdefault("FOUND_PROWLARR_KEY", "00112233445566778899aabbccddeeff")
import keeper  # noqa: E402
import web  # noqa: E402

H, D = 3600, 86400


def state(now: float, calm: bool) -> dict:
    def ev(ago: float, kind: str, **facts) -> list:
        return [now - ago, f"({kind})", {"kind": kind, **facts}]

    wild = "The.Wild.Robot.2024.1080p.WEB-DL.DDP5.1.Atmos.H.264-FLUX"
    nosferatu = "Nosferatu.2024.1080p.WEB-DL.DDP5.1.H.264-FLUX"
    severance = "Severance.S02E07.1080p.WEB.H264-SuccessfulCrab"
    gladiator = "Gladiator.II.2024.2160p.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-FLUX"
    dune = "Dune.Part.Two.2024.2160p.UHD.BluRay.x265.10bit.HDR.DTS-HD.MA.7.1-SWTYBLZ"
    events = [  # newest first, as the keeper keeps them
        ev(4 * 60, "needs_look", need="still_importing", name=nosferatu, source="loose", app="Radarr"),
        ev(12 * 60, "imported", name="Anora.2024.1080p.WEB-DL.DDP5.1.H.264", titles=["Anora (2024)"], source="torrent",
           app="Radarr", by="app"),
        ev(25 * 60, "unticked", name=wild, files=["Setup.exe", "Codec.Installer.msi"], count=2),
        ev(2 * H, "needs_look", need="unmatched", name=wild, source="torrent", app="Radarr",
           detail="has a year but no movie matched"),
        ev(3 * H, "movie_added", name="Anora.2024.1080p.WEB-DL.DDP5.1.H.264", titles=["Anora (2024)"]),
        ev(5 * H, "needs_look", need="import_failed", name=severance, source="loose", app="Sonarr",
           detail="Sonarr found no importable episodes"),
        ev(6 * H, "settings", app="Transmission", keys=["seedRatioLimited", "seedRatioLimit"]),
        ev(D + H, "seed_done", name=dune, kept=3),
        ev(D + 3 * H, "imported", name="Conclave.2024.1080p.AMZN.WEB-DL", titles=["Conclave (2024)"],
           source="torrent", app="Radarr", by="keeper", count=1),
        ev(D + 5 * H, "to_files", name="Holiday photos.zip", dest="Holiday photos.zip", why="other"),
        ev(D + 8 * H, "show_added", name="Shrinking.S02E05.1080p.WEB.h264-ETHEL", title="Shrinking"),
        ev(2 * D, "needs_look", need="unmatched", name=gladiator, source="torrent", app="Radarr",
           detail="has a year but no movie matched"),
        ev(2 * D + 2 * H, "imported", name="The.Bear.S03.1080p.HULU.WEB-DL", titles=["The Bear"], source="loose",
           app="Sonarr", by="keeper", count=10),
        ev(2 * D + 4 * H, "client", app="Radarr", client="qBittorrent"),
        ev(3 * D + H, "seed_stopped", name="Oppenheimer.2023.1080p.BluRay.x264-SPARKS", days=7),
        ev(3 * D + 2 * H, "seed_done", name="Past.Lives.2023.1080p.WEB.H264", kept=0),
        [now - 3 * D - 5 * H, "sorted: Aftersun.2022.1080p.MUBI.WEB-DL - imported by Radarr"],  # written by 1.0.x
    ]
    apps = {app: {"state": "ok", "detail": ""} for app in web.FLOW_APPS}
    out = {"last_run": now - 40, "apps": apps, "events": events, "problems": {}, "torrents": {},
           "space": {"Media": 1.62 * 1024**4, "Torrents": 318 * 1024**3, "Files": 21.4 * 1024**3}, "old_files": 4}
    if calm:
        return out | {"events": events[5:]}
    apps["sonarr"] = {"state": "down", "detail": "Connection refused"}
    apps["jellyfin"] = {"state": "no_key", "detail": "HTTP 401"}
    anora = "Anora.2024.1080p.WEB-DL.DDP5.1.H.264"
    qbit_movie = "Flow.2024.1080p.WEB-DL.DDP5.1.H.264"
    out["torrents"] = {
        "4f1c": {"name": wild, "status": "look", "why": "has a year but no movie matched", "ts": now - 2 * H},
        "a11c": {"name": anora, "status": "movie", "ts": now - 20 * 60, "files": {"Anora.mkv": {"title": "Anora", "year": 2024}}},
    }
    out["needs_look"] = {
        "4f1c": {"text": f'torrent "{wild}": has a year but no movie matched', "kind": "unmatched",
                 "ts": now - 2 * H, "name": wild, "source": "torrent", "app": "Radarr",
                 "detail": "has a year but no movie matched"},
        nosferatu: {"text": f'loose download "{nosferatu}": Radarr is still importing it', "kind": "still_importing",
                    "ts": now - 4 * 60, "name": nosferatu, "source": "loose", "app": "Radarr"},
        severance: {"text": f'loose download "{severance}": import failed', "kind": "import_failed",
                    "ts": now - 5 * H, "name": severance, "source": "loose", "app": "Sonarr",
                    "detail": "Sonarr found no importable episodes", "path": f"Files/{severance}"},
        "qbit d4e5": {"text": f'qBittorrent download "{qbit_movie}" is not sorted', "kind": "qbit_unsorted",
                      "ts": now - 45 * 60, "name": qbit_movie, "source": "qbit", "app": "Radarr",
                      "path": f"Torrents/{qbit_movie}"},
        "77aa": {"text": f'torrent "{gladiator}": has a year but no movie matched', "kind": "unmatched",
                 "ts": now - 2 * D, "name": gladiator, "source": "torrent", "app": "Radarr",
                 "detail": "has a year but no movie matched"}}  # removed from Transmission since
    out["pyload"] = {nosferatu: {"app": "Radarr", "command": 41, "posted": now - 14 * 60, "files": 1, "problems": [],
                                 "titles": ["Nosferatu (2024)"], "look": ""}}
    out["kept"] = {"9a2e": {"name": dune, "path": f"/downloads/Torrents/Movies/{dune}", "ts": now - D - H,
                            "files": [f"{dune}/Subs/English.srt", f"{dune}/Subs/French.srt", f"{dune}/Sample.mkv"]}}
    return out


def main() -> None:
    port = next((int(a) for a in sys.argv[1:] if a.isdigit()), 8765)
    web.setup()
    downloads = Path(os.environ["DOWNLOADS"])
    (downloads / "Files").mkdir(parents=True)
    (downloads / "Files" / "Severance.S02E07.1080p.WEB.H264-SuccessfulCrab").write_text("made up")  # its need says so
    web.STATE_FILE.write_text(json.dumps(state(time.time(), "--calm" in sys.argv)))
    st = keeper.State(web.STATE_FILE)
    in_transmission = {"torrents": [{"hashString": "4f1c"}, {"hashString": "9a2e"}]}  # not 77aa any more
    with mock.patch.object(keeper, "transmission", return_value=in_transmission):
        keeper.prune_needs(st)  # as a tick does: the need whose torrent left Transmission goes
    st.save()
    keeper.report(st)  # the real report, from the same state
    real = web.needs_you
    web.needs_you = lambda state, now, exists=None: real(state, now, lambda path: True)  # the kept folder is made up
    server = ThreadingHTTPServer(("127.0.0.1", port), web.Handler)
    print(f"http://127.0.0.1:{port}/  (data in {ROOT})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
