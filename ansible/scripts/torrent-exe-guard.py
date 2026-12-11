#!/usr/bin/env python3
"""Remove torrents that contain Windows executables from Transmission.

Fake TV/movie releases on public trackers ship .exe/.scr payloads under
normal-looking titles, so Sonarr/Radarr can't reject them at grab time.
This looks at each torrent's file list as soon as its metadata is in:

- tracked by Sonarr/Radarr/Lidarr: delete it through that app's queue API
  with removeFromClient + blocklist, so the data goes, the release is never
  grabbed again, and the app searches for a real copy
- not tracked by any app: remove it from Transmission with its data

Run from cron every couple of minutes. Pass --dry-run to only report.
API keys are read from each app's config.xml at run time.
Managed by pez-infra (media_stack role).
"""
import json
import re
import sys
import syslog
import urllib.error
import urllib.request

TRANSMISSION_RPC = "http://localhost:9091/transmission/rpc"
ARRS = [
    # name, base url, api version, config.xml
    ("sonarr", "http://localhost:8989", "v3", "/var/lib/sonarr/config.xml"),
    ("radarr", "http://localhost:7878", "v3", "/var/lib/radarr/config.xml"),
    ("lidarr", "http://localhost:8686", "v1", "/var/lib/lidarr/config.xml"),
]
BAD_EXT = re.compile(r"\.(exe|scr|lnk|msi|bat|cmd|pif|vbs|ps1|hta|jar)$", re.I)

DRY_RUN = "--dry-run" in sys.argv


def log(msg):
    print(msg)
    syslog.syslog(syslog.LOG_WARNING, msg)


class Transmission:
    def __init__(self):
        self.session = ""

    def call(self, method, arguments):
        body = json.dumps({"method": method, "arguments": arguments}).encode()
        for _ in range(2):
            req = urllib.request.Request(
                TRANSMISSION_RPC, data=body,
                headers={"X-Transmission-Session-Id": self.session,
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return json.load(r)["arguments"]
            except urllib.error.HTTPError as e:
                if e.code != 409:
                    raise
                self.session = e.headers["X-Transmission-Session-Id"]
        raise RuntimeError("Transmission RPC session handshake failed")


def arr_key(path):
    with open(path) as f:
        return re.search(r"<ApiKey>([^<]+)", f.read()).group(1)


def arr_request(base, key, path, method="GET"):
    req = urllib.request.Request(base + path, method=method,
                                 headers={"X-Api-Key": key})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
        return json.loads(data) if data else None


def arr_queues():
    """Map torrent hash (upper case) -> (arr name, base, version, key, queue id, title)."""
    tracked = {}
    for name, base, ver, cfg in ARRS:
        try:
            key = arr_key(cfg)
            page = 1
            while True:
                # Known items only: with includeUnknown*Items every app lists
                # every torrent in the shared Transmission as its own.
                d = arr_request(base, key, f"/api/{ver}/queue?page={page}&pageSize=500")
                for r in d["records"]:
                    if r.get("downloadId"):
                        tracked.setdefault(r["downloadId"].upper(), (name, base, ver, key, r["id"], r.get("title", "")))
                if page * 500 >= d["totalRecords"]:
                    break
                page += 1
        except Exception as e:  # one app being down must not stop the others
            log(f"torrent-exe-guard: could not read {name} queue: {e}")
    return tracked


def main():
    tr = Transmission()
    torrents = tr.call("torrent-get", {"fields": ["id", "hashString", "name", "files", "metadataPercentComplete"]})["torrents"]
    bad = []
    for t in torrents:
        if t["metadataPercentComplete"] < 1:
            continue
        hits = [f["name"] for f in t["files"] if BAD_EXT.search(f["name"])]
        if hits:
            bad.append((t, hits))
    if not bad:
        return 0

    tracked = arr_queues()
    for t, hits in bad:
        h = t["hashString"].upper()
        what = f"'{t['name']}' ({h[:8]}) contains {', '.join(hits[:3])}"
        if h in tracked:
            name, base, ver, key, qid, title = tracked[h]
            if DRY_RUN:
                log(f"torrent-exe-guard: [dry-run] would blocklist+remove via {name}: {what}")
                continue
            arr_request(base, key, f"/api/{ver}/queue/{qid}?removeFromClient=true&blocklist=true", method="DELETE")
            log(f"torrent-exe-guard: blocklisted and removed via {name}: {what}")
        else:
            if DRY_RUN:
                log(f"torrent-exe-guard: [dry-run] would remove from Transmission (untracked): {what}")
                continue
            tr.call("torrent-remove", {"ids": [t["id"]], "delete-local-data": True})
            log(f"torrent-exe-guard: removed from Transmission (untracked): {what}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
