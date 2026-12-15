"""Several bundles on one server, a tab each ("sites"), with one list of reviewers and one activity page for all of them.
Standard library only.

    mask-review hub SITES.json [--port 8780] [--bind 127.0.0.1]

SITES.json, with paths relative to the file:

    {"title": "Canyon species review",
     "sites": [{"key": "upper", "name": "Upper slope", "bundle": "upper/review"},
               {"key": "mid", "name": "Mid-slope", "bundle": "mid/review", "cut": 70}]}

A site may also give "tune": true (reviewers move its cut) and "edits" (where its review is kept; default BUNDLE/edits, the
same place `mask-review serve BUNDLE` keeps it, so a bundle reviewed on its own carries on here). "port" is the port a site was
served on by itself before: the hub answers there too, so pages left open keep saving and old links open the site's tab (give
the hub's own port for the site that had it). The reviewers' profiles
are one file for every site, "users" (default users.json beside SITES.json): someone who signs in on one site is signed in on
all of them. Each start adds to it the profiles the sites' own files hold, so nobody has to sign in again.

Each site is at /s/<key>/; / opens the first; /activity shows every site's activity together or one site's.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from . import activity
from .store import Store, write

KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


class Hub:
    def __init__(self, path):
        path = Path(path).resolve()
        try:
            cfg = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            raise SystemExit(f"{path}: {e}")
        sites = cfg.get("sites") if isinstance(cfg, dict) else None
        if not isinstance(sites, list) or not sites:
            raise SystemExit(f"{path}: give \"sites\", a list of {{\"key\", \"name\", \"bundle\"}}")
        base = path.parent
        self.title = str(cfg.get("title") or "Mask review")
        self.users_path = base / str(cfg.get("users") or "users.json")
        self.users_lock = threading.RLock()
        self.sites = {}
        ports = set()
        for x in sites:
            key = x.get("key") if isinstance(x, dict) else None
            if not isinstance(key, str) or not KEY.fullmatch(key) or key in self.sites:
                raise SystemExit(f"{path}: each site needs its own \"key\": lowercase letters, digits and dashes (got {key!r})")
            if not isinstance(x.get("bundle"), str):
                raise SystemExit(f"{path}: site {key} needs \"bundle\", the folder of its bundle")
            port = x.get("port")
            if port is not None and (type(port) is not int or not 0 < port < 65536 or port in ports):
                raise SystemExit(f"{path}: site {key}: \"port\" is a number, the port this site alone was served on before (got {port!r})")
            ports.add(port)
            store = Store(base / x["bundle"], mode="tune" if x.get("tune") else "fixed", cut=x.get("cut"),
                          edits=base / x["edits"] if isinstance(x.get("edits"), str) else None,
                          users=self.users_path, users_lock=self.users_lock)
            self.sites[key] = dict(key=key, name=str(x.get("name") or store.index.get("title") or key), store=store, port=port)
        self.gather()

    def gather(self):
        """Add the profiles each site's own file holds to the shared one. Profile ids are random, so they never clash; a person
        with a profile on two sites is still counted once (activity.same_people)."""
        with self.users_lock:
            u = json.loads(self.users_path.read_text()) if self.users_path.exists() else {}
            n = len(u)
            for site in self.sites.values():
                own = site["store"].edits / "users.json"
                if own.exists() and own.resolve() != self.users_path.resolve():
                    for k, v in json.loads(own.read_text()).items():
                        u.setdefault(k, v)
            if len(u) != n or not self.users_path.exists():
                self.users_path.parent.mkdir(parents=True, exist_ok=True)
                write(self.users_path, json.dumps(u, indent=1))

    def first(self):
        return next(iter(self.sites))

    def info(self, here=None):
        """What a page needs to draw the tabs."""
        return dict(title=self.title, sites=[dict(key=k, name=s["name"]) for k, s in self.sites.items()], here=here)

    def activity(self, site=None):
        """One site's activity, or every site's together (site None or unknown)."""
        if site in self.sites:
            s = self.sites[site]["store"]
            return dict(activity.summary(s, s.history), hub=self.info(site))
        parts = [(k, x["name"], activity.summary(x["store"], x["store"].history, keys=True)) for k, x in self.sites.items()]
        return dict(activity.combine(self.title, parts), hub=self.info("all"))

    def activity_csv(self, site=None):
        if site in self.sites:
            s = self.sites[site]["store"]
            return activity.export_csv(s, s.history)
        return activity.export_csv_sites([(k, x["store"]) for k, x in self.sites.items()])
