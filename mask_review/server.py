"""The web server: one bundle, its review, and the page. Standard library only.

    mask-review serve BUNDLE [--cut N | --tune] [--port 8780] [--bind 127.0.0.1] [--edits DIR]

The bundle's frames are never changed. The reviewers' version of a frame is edits/<frame>.json, and every save is also
appended to edits/history.jsonl with who sent it, so nothing is lost: /activity shows it per person, /api/history/<frame>
per label, and /export/activity.csv lists every change. Several people can work at once: labels are saved
one by one, each with its own revision, and every page asks /api/sync for the others' changes about once a second.
People have a profile (a name, and an email if they give one, in edits/users.json); an email never leaves that file.

A visit starts with /api/start, every frame and label without what only an open frame needs. The outlines and the agents'
reasons follow from /shapes.json in parts, and the browser keeps those, the pictures and the clips: their addresses carry
the bundle's build time, so a new bundle has new ones. /api/all has everything at once, for scripts and older pages.

Several bundles can share one server, a tab each (hub.py): each is then at /s/<site>/, with the same routes under it.
"""
from __future__ import annotations

import functools
import gzip
import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import activity
from .store import ID, Refused, Store, Unknown

MAX_BODY = 4 * 1024 * 1024
MAX_BIG = 32 * 1024 * 1024  # a new frame's picture, a decisions file
FRAME = re.compile(rf"/api/frame/({ID})")
FILE = re.compile(rf"/(img|thumb)/({ID})\.jpg")
CROP = re.compile(rf"/crop/({ID})/(m\d{{1,7}})\.jpg")
VIDEO = re.compile(rf"/video/({ID})\.mp4")
RANGE = re.compile(r"bytes=(\d*)-(\d*)")
DROP = re.compile(rf"/api/new/({ID})")
HISTORY = re.compile(rf"/api/history/({ID})")
SHAPES = re.compile(rf"/shapes/({ID})\.json")
SITE = re.compile(r"/s/([a-z0-9][a-z0-9-]{0,39})(/.*)?")
TOP = ("/", "/activity", "/activity.html", "/api/activity", "/export/activity.csv")  # with several sites: the pages above them
HOST = re.compile(r"([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:\d+)?")


@functools.lru_cache(maxsize=8)
def packed(data):
    return gzip.compress(data, 6)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mask-review"
    sys_version = ""
    timeout = 60
    wbufsize = 1 << 16  # headers and a small body leave together: apart, the body waits a round trip for the headers' receipt
    disable_nagle_algorithm = True

    site = None  # with several sites: the one this request is for (set per request: a connection serves several)

    @property
    def store(self) -> Store:
        return self.site["store"] if self.site else self.server.store

    def redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def which_site(self, url):
        """With several sites: the request's site and its path under /s/<site>/, or None after replying (a redirect, a
        top-level page, a 404). With one bundle: the path as it is."""
        self.site, hub, path = None, self.server.hub, url.path
        if not hub:
            return path
        m, was, main = SITE.fullmatch(path), self.server.was, self.server.main
        if main and self.command == "GET" and (m or path in TOP[:3]):  # a site's old port: its pages are on the hub's port now
            host = HOST.fullmatch(self.headers.get("Host") or "")
            to = self.path if m else f"/s/{was}/" if path == "/" else f"/activity?site={was}"
            return self.redirect(f"http://{host[1] if host else '127.0.0.1'}:{main}{to}")
        if not m and was and (main or path not in TOP):  # a page opened before the sites shared a server: it must still save
            self.site = hub.sites[was]
            return path
        if not m:
            return self.top(path, parse_qs(url.query)) if self.command == "GET" else self.reply(400, dict(error="bad request"))
        if m[1] not in hub.sites:
            return self.reply(404, dict(error="no such site"))
        if not m[2]:
            return self.redirect(f"/s/{m[1]}/" + (f"?{url.query}" if url.query else ""))
        if m[2] in ("/activity", "/activity.html") and self.command == "GET":
            return self.redirect(f"/activity?site={m[1]}")
        self.site = hub.sites[m[1]]
        return m[2]

    def top(self, path, q):
        """The pages above the sites: the first site, the activity of all of them, and its CSV."""
        hub = self.server.hub
        site = q.get("site", [""])[0]
        if path == "/":
            self.redirect(f"/s/{hub.first()}/")
        elif path in ("/activity", "/activity.html"):
            self.reply(200, (Store.page_path.parent / "activity.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/activity":
            self.reply(200, hub.activity(site))
        elif path == "/export/activity.csv":
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", hub.title).strip("_")[:60] or "review"
            self.reply(200, hub.activity_csv(site), "text/csv; charset=utf-8", name=f"{stem}_{site if site in hub.sites else 'all_sites'}_activity.csv")
        else:
            self.reply(404, dict(error="not found"))

    def log_message(self, form, *args):
        if not getattr(self, "path", "").endswith("/api/sync") and not getattr(self.server, "quiet", False):  # no path yet: a timeout
            super().log_message(form, *args)

    def reply(self, code, data, kind="application/json", cache="no-store", name=None, again=False):
        """again: something a browser asks for on every visit. It keeps its copy and asks whether that still holds, and the
        answer is a short 304 when it does."""
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        tag = f'W/"{hashlib.blake2b(data, digest_size=12).hexdigest()}"' if again else ""
        if again:
            cache = "no-cache"  # kept, and checked before every use
            if tag in self.headers.get("If-None-Match", ""):
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", cache)
                self.end_headers()
                return
        pack = kind != "image/jpeg" and len(data) > 1400 and "gzip" in self.headers.get("Accept-Encoding", "")
        if pack:
            data = packed(data) if again else gzip.compress(data, 5)
        self.send_response(code)
        self.send_header("Content-Type", kind)
        if tag:
            self.send_header("ETag", tag)
        if pack:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        if name:
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.end_headers()
        self.wfile.write(data)

    def part(self, data, cache):
        """Outlines, gzipped once and kept."""
        if "gzip" not in self.headers.get("Accept-Encoding", ""):
            return self.reply(200, gzip.decompress(data), cache=cache)
        self.send_response(200)
        for k, v in (("Content-Type", "application/json"), ("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding"),
                     ("Content-Length", str(len(data))), ("Cache-Control", cache), ("X-Content-Type-Options", "nosniff")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def clip(self, path, cache):
        """A video, whole or by byte range."""
        size = path.stat().st_size
        start, end = 0, size - 1
        asked = RANGE.fullmatch(self.headers.get("Range", "").strip())
        if asked and (asked[1] or asked[2]):
            start, end = (int(asked[1]), min(int(asked[2] or end), end)) if asked[1] else (max(size - int(asked[2]), 0), end)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(206 if asked else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if asked:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", cache)
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                part = f.read(min(left, 256 * 1024))
                if not part:
                    break
                try:
                    self.wfile.write(part)
                except (BrokenPipeError, ConnectionResetError):  # the player jumped elsewhere and dropped this request
                    self.close_connection = True
                    return
                left -= len(part)

    def do_GET(self):
        url = urlsplit(self.path)
        path, q = self.which_site(url), parse_qs(url.query)
        if path is None:
            return
        s = self.store
        fr, file, crop, video = FRAME.fullmatch(path), FILE.fullmatch(path), CROP.fullmatch(path), VIDEO.fullmatch(path)
        hist, shape = HISTORY.fullmatch(path), SHAPES.fullmatch(path)
        # The page asks for pictures, clips and outlines with the bundle's build time in the address: a new bundle, a new address.
        keep = "max-age=31536000, immutable" if url.query else "max-age=86400"
        stem = s.index.get("title") or "labels"
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")[:60] or "labels"
        if path in ("/", "/index.html"):
            self.reply(200, s.page_path.read_bytes(), "text/html; charset=utf-8", again=True)
        elif path == "/api/start":
            self.reply(200, s.start(hub=self.server.hub.info(self.site["key"])) if self.site else s.start(), again=True)
        elif path == "/shapes.json":
            k = q.get("part", [""])[0]
            data = s.shapes_part(int(k)) if k.isascii() and k.isdigit() and len(k) < 7 else None
            self.part(data, keep) if data else self.reply(404, dict(error="not found"))
        elif shape and shape[1] in s.ids:
            self.reply(200, s.shapes([shape[1]]), cache=keep)
        elif path == "/api/all":
            self.reply(200, dict(s.everything(), hub=self.server.hub.info(self.site["key"])) if self.site else s.everything())
        elif path in ("/activity", "/activity.html"):
            self.reply(200, (s.page_path.parent / "activity.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/activity":
            self.reply(200, activity.summary(s, s.history))
        elif hist and s.exists(hist[1]):
            self.reply(200, activity.label_history(s, s.history, hist[1]))
        elif path == "/export/activity.csv":
            self.reply(200, activity.export_csv(s, s.history), "text/csv; charset=utf-8", name=f"{stem}_activity.csv")
        elif path == "/taxa.json":
            self.reply(200, s.taxa_path.read_bytes() if s.taxa_path.exists() else b'{"taxa": [], "above": {}, "classes": {}}', again=True)
        elif path in ("/export/labels.csv", "/labels.csv"):
            self.reply(200, s.export_csv(), "text/csv; charset=utf-8", name=f"{stem}_labels.csv")
        elif path in ("/export/labels.coco.json", "/labels.coco.json"):
            checked = q.get("frames", ["checked" if path == "/labels.coco.json" else "all"])[0] == "checked"
            poly = q.get("seg", ["rle"])[0] == "polygon"
            self.reply(200, s.export_coco(checked_only=checked, polygons=poly),
                       name=f"{stem}_{'checked' if checked else 'all'}{'_polygons' if poly else ''}.coco.json")
        elif path == "/export/decisions.json":
            self.reply(200, json.dumps(s.decisions(), indent=1).encode(), name=f"{stem}_decisions.json")
        elif fr and s.exists(fr[1]):
            self.reply(200, s.merged(fr[1]))
        elif (file and file[2] in s.ids or crop and crop[1] in s.ids) and (s.root / path[1:]).exists():
            self.reply(200, (s.root / path[1:]).read_bytes(), "image/jpeg", keep)
        elif file and (s.new / f"{file[2]}.json").exists():
            self.reply(200, (s.new / (file[2] + ("_t" if file[1] == "thumb" else "") + ".jpg")).read_bytes(), "image/jpeg", keep)
        elif video and video[1] in s.videos:
            self.clip(s.root / path[1:], keep)
        else:
            self.reply(404, dict(error="not found"))

    def do_POST(self):
        path = self.which_site(urlsplit(self.path))
        if path is None:
            self.close_connection = True
            return
        here, s = self.client_address[0], self.store
        acts = {"/api/save": lambda b: s.save(b, here), "/api/sync": s.sync, "/api/bye": s.bye, "/api/profile": s.set_profile,
                "/api/fav": s.set_fav, "/api/hello": lambda b: s.mine(b["uid"], s.person(b["uid"])),
                "/api/new": lambda b: s.placed(s.add_frame(b, here)), "/api/cut": lambda b: s.set_cut(b, here),
                "/api/decisions": lambda b: s.load_decisions(b, here)}
        act = acts.get(path)
        drop = DROP.fullmatch(path)
        if drop and (s.new / f"{drop[1]}.json").exists():
            act = lambda b: s.drop_frame(drop[1], bool(b.get("removed")), b, here) or s.placed(drop[1])  # noqa: E731
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        big = path in ("/api/new", "/api/decisions")
        if not act or not 0 < length <= (MAX_BIG if big else MAX_BODY):
            self.close_connection = True
            self.reply(400, dict(error="bad request"))
            return
        try:
            self.reply(200, act(json.loads(self.rfile.read(length))))
        except Unknown:
            self.reply(401, dict(error="no such user"))
        except Refused as err:
            self.reply(403, dict(error=str(err)))
        except (ValueError, AttributeError, TypeError, KeyError) as err:
            self.reply(400, dict(error=str(err)))


def make(root, mode="fixed", cut=None, port=8780, bind="127.0.0.1", quiet=False, edits=None):
    """A server for a bundle, not started yet."""
    store = Store(root, mode=mode, cut=cut, edits=edits)
    server = ThreadingHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    server.store, server.hub = store, None
    server.quiet = quiet
    try:
        store.log(serve=dict(mode=mode, cut=store.cut, port=server.server_port))
    except OSError as e:
        server.server_close()
        raise SystemExit(f"cannot write the review to {store.edits} ({e.strerror}). Give --edits DIR, a folder you can write to.")
    return server


class HubServer(ThreadingHTTPServer):
    """The hub's port, and the ports its sites had when they were served on their own (hub.py, "port")."""
    daemon_threads = True
    store = hub = was = main = None  # was: the site this port served alone; main: the hub's port, on the sites' old ports
    more, running = (), False

    def serve_forever(self, poll_interval=0.5):
        self.running = True
        for s in self.more:
            threading.Thread(target=s.serve_forever, daemon=True).start()
        super().serve_forever(poll_interval)

    def server_close(self):
        for s in self.more:
            if s.running:
                s.shutdown()
            s.server_close()
        super().server_close()


def make_hub(sites, port=8780, bind="127.0.0.1", quiet=False):
    """A server for several bundles (a SITES.json file, hub.py), not started yet."""
    from .hub import Hub
    hub = Hub(sites)
    server = HubServer((bind, port), Handler)
    server.hub, server.quiet = hub, quiet
    server.more = more = []
    for key, site in hub.sites.items():
        if site["port"] == server.server_port:
            server.was = key
        elif site["port"]:
            try:
                s = HubServer((bind, site["port"]), Handler)
            except OSError as e:
                server.server_close()
                raise SystemExit(f"site {key}: port {site['port']}: {e.strerror}")
            s.hub, s.quiet, s.was, s.main = hub, quiet, key, server.server_port
            more.append(s)
    for key, site in hub.sites.items():
        s = site["store"]
        try:
            s.log(serve=dict(mode=s.mode, cut=s.cut, port=server.server_port, site=key))
        except OSError as e:
            server.server_close()
            raise SystemExit(f"site {key}: cannot write the review to {s.edits} ({e.strerror}). Give it \"edits\", a folder you can write to.")
    return server


def serve_hub(sites, port=8780, bind="127.0.0.1", open_browser=False, port_given=False, log=print):
    """Serve several bundles until Ctrl+C."""
    for p in range(port, port + (1 if port_given else 20)):
        try:
            server = make_hub(sites, p, bind)
            break
        except OSError as e:
            if port_given or p == port + 19:
                raise SystemExit(f"port {p}: {e.strerror}")
    hub = server.hub
    host = "127.0.0.1" if bind in ("0.0.0.0", "::", "") else bind
    url = f"http://{host}:{server.server_port}/"
    log(f"{hub.title}: {len(hub.sites)} sites, one list of reviewers in {hub.users_path}")
    for key, site in hub.sites.items():
        s = site["store"]
        log(f"  {site['name']} ({url}s/{key}/): {len(s.index['frames'])} frames; the reviewers' work is in {s.edits}")
    log(f"Open {url}  (activity of all sites: {url}activity; Ctrl+C stops it)")
    if bind in ("0.0.0.0", "::"):
        log("Anyone who can reach this machine on that port can open and edit the review: there is no password.")
    run(server, [site["store"] for site in hub.sites.values()], open_browser and url, log)


def run(server, stores, url, log):
    """Serve until Ctrl+C, opening url in the browser when there is one."""
    threading.Thread(target=lambda: [s.warm() for s in stores], daemon=True).start()
    if url:
        import webbrowser
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("stopped")
    finally:
        server.server_close()


def serve(root, mode="fixed", cut=None, port=8780, bind="127.0.0.1", open_browser=False, port_given=False, edits=None, log=print):
    """Serve a bundle until Ctrl+C. When the port is taken and was not asked for, the next free one is used."""
    for p in range(port, port + (1 if port_given else 20)):
        try:
            server = make(root, mode, cut, p, bind, edits=edits)
            break
        except OSError as e:
            if port_given or p == port + 19:
                raise SystemExit(f"port {p}: {e.strerror}")
    s = server.store
    host = "127.0.0.1" if bind in ("0.0.0.0", "::", "") else bind
    url = f"http://{host}:{server.server_port}/"
    n = sum(len(s.base(f["id"])["labels"]) for f in s.index["frames"])
    how = ("no scores, so nothing is cut" if s.cut is None else
           f"cut {s.cut} on the {s.index.get('score') or 'score'}, " + ("which reviewers can move" if s.mode == "tune" else "fixed"))
    log(f"{s.index.get('title', 'Mask review')}: {len(s.index['frames'])} frames, {n} labels; {how}.")
    log(f"Open {url}  (Ctrl+C stops it; the reviewers' work is in {s.edits})")
    if bind in ("0.0.0.0", "::"):
        log("Anyone who can reach this machine on that port can open and edit the review: there is no password.")
    run(server, [s], open_browser and url, log)
