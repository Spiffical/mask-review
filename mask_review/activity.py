"""Who did what, and when: the review's history (edits/history.jsonl) read back as one entry per change of a label, with the
person who made it, the time, and what it changed. The activity page and each label's history come from here; nothing new
is stored, since every save has always been written to the history with its author. Standard library only.
"""
from __future__ import annotations

import collections
import csv
import heapq
import io
import json
import threading
from pathlib import Path

FIELDS = ("box", "taxon", "note", "unsure", "removed", "ok")
RECENT = 600  # changes listed on the activity page, newest first


def start(lab):
    """A label as the agents left it."""
    return dict(box=lab["box"], taxon=lab.get("taxon"), note="", unsure=False, removed=False, ok=False)


def named(t):
    return (t.get("id"), t.get("name")) if t else None


def changed(prev, new):
    """What one change did, as short words: prev is the label before it (None: a box a reviewer drew)."""
    if prev is None:
        return ["added"] + (["removed"] if new.get("removed") else [])
    out = []
    if bool(new.get("removed")) != bool(prev.get("removed")):
        out.append("removed" if new.get("removed") else "put back")
    a, b = named(new.get("taxon")), named(prev.get("taxon"))
    if a != b:
        out.append("name cleared" if a is None else "renamed" if b else "named")
    if any(abs(float(x) - float(y)) >= 0.5 for x, y in zip(new.get("box") or [], prev.get("box") or [])):
        out.append("box moved")
    if bool(new.get("ok")) != bool(prev.get("ok")):
        out.append("checked" if new.get("ok") else "unchecked")
    if bool(new.get("unsure")) != bool(prev.get("unsure")):
        out.append("not sure" if new.get("unsure") else "sure again")
    if (new.get("note") or "") != (prev.get("note") or ""):
        out.append("note")
    return out or ["saved again"]


class History:
    """The history file, read as it grows: each call reads only the lines added since the last one, and works out only their
    changes. A shorter file than before (replaced) is read again from the start."""

    def __init__(self, path: Path):
        self.path, self.pos, self.lines = Path(path), 0, []
        self.lock = threading.Lock()
        self._restart()

    def _restart(self):
        self.pos, self.lines = 0, []
        self._done, self._last, self._bases, self._revs, self._marks = 0, {}, {}, [], []

    def _grow(self):
        """Read the lines added since the last call. Call with the lock held."""
        size = self.path.stat().st_size if self.path.exists() else 0
        if size < self.pos:
            self._restart()
        if size > self.pos:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read(size - self.pos)
            end = data.rfind(b"\n") + 1  # whole lines only; a line being written is read next time
            for line in data[:end].splitlines():
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    self.lines.append(d)
            self.pos += end
        return self.lines

    def read(self):
        with self.lock:
            return list(self._grow())

    def changes(self, store):
        """(label changes, frame marks), oldest first. A label change: frame, id, rev, at, by, user, state (the label after
        it), what (changed()), and why when it came from a loaded decisions file. A frame mark: frame, done, at, by, user.
        Both carry seq, their place in the file, so the two lists can be merged in order (entries())."""
        with self.lock:
            lines = self._grow()
            for n in range(self._done, len(lines)):
                self._take(store, n, lines[n])
            self._done = len(lines)
            return list(self._revs), list(self._marks)

    def _take(self, store, n, d):
        fr = d.get("frame")
        if not isinstance(fr, str):
            return
        labs = d.get("labels")
        if isinstance(labs, list):  # written before labels had their own revisions
            labs = {x["id"]: x for x in labs if isinstance(x, dict) and isinstance(x.get("id"), str)}
        if isinstance(labs, dict) and labs:
            if fr not in self._bases:
                try:
                    self._bases[fr] = {lab["id"]: start(lab) for lab in store.base(fr)["labels"]} if store.exists(fr) else {}
                except (OSError, ValueError, KeyError):
                    self._bases[fr] = {}
            for j, (i, x) in enumerate(labs.items()):
                if not isinstance(x, dict):
                    continue
                state = {k: x.get(k) for k in FIELDS}
                prev = self._last.get((fr, i), self._bases[fr].get(i))
                r = dict(seq=(n, j), frame=fr, id=i, rev=x.get("rev"), at=x.get("at") or d.get("at"), by=x.get("by") or d.get("by") or "",
                         user=x.get("user") or d.get("user"), state=state, what=changed(prev, state))
                if d.get("why"):
                    r["why"] = d["why"]
                self._revs.append(r)
                self._last[(fr, i)] = state
        if isinstance(d.get("done"), bool):  # after the labels saved with it
            self._marks.append(dict(seq=(n, 1 << 30), frame=fr, done=d["done"], at=d.get("at"), by=d.get("by") or "", user=d.get("user")))


def entries(revs, marks):
    """Label changes and frame marks together, in the order they were saved."""
    return list(heapq.merge(revs, marks, key=lambda e: e["seq"]))


def mark_words(m):
    return ["frame marked right"] if m["done"] else ["frame reopened"]


def same_people(users):
    """Each profile's first twin: profiles with the same email, or with the same name and no email, are one person (someone
    who signed in again on another computer, or on two sites before they shared one list of profiles)."""
    first, out = {}, {}
    for uid in sorted(users, key=lambda k: users[k].get("made") or ""):
        u = users[uid]
        k = ("email", u["email"].lower()) if u.get("email") else ("name", (u.get("name") or "").strip().lower())
        out[uid] = first.setdefault(k, uid)
    return out


def who(users, uid, by, twins=None):
    """A person's key and name: their profile when the change names one, else the name the change was saved under. The key
    is the profile's id, which lets a page save as that person: it never leaves the server."""
    if isinstance(uid, str) and uid in users:
        uid = (twins or {}).get(uid, uid)
        return uid, users[uid]["name"]
    return "name:" + (by or "?"), by or "someone"


def label_history(store, history, fr):
    """Each label of a frame that someone changed: its versions, the agents' first (rev 0), then every change."""
    revs, marks = history.changes(store)
    users = store.users()
    out = collections.defaultdict(list)
    base = {lab["id"]: lab for lab in store.base(fr)["labels"]} if store.exists(fr) else {}
    for r in revs:
        if r["frame"] != fr:
            continue
        if r["id"] not in out and r["id"] in base:
            lab = base[r["id"]]
            out[r["id"]].append(dict(rev=0, at=None, by=lab.get("made") or "the agents", state=start(lab), what=["found"]))
        out[r["id"]].append(dict(rev=r["rev"], at=r["at"], by=who(users, r["user"], r["by"])[1], state=r["state"],
                                 what=r["what"], **({"why": r["why"]} if "why" in r else {})))
    return dict(frame=fr, labels=out, marks=[dict(done=m["done"], at=m["at"], by=who(users, m["user"], m["by"])[1])
                                             for m in marks if m["frame"] == fr])


def summary(store, history, keys=False):
    """Everyone with a profile and everything they did: per person, counts by kind, first and last change; every change and
    frame mark as [time, person] for the page's charts; the latest changes in full. keys: keep each person's key (for
    combine(); never sent to a page)."""
    revs, marks = history.changes(store)
    users = store.users()
    twins = same_people(users)
    people, index = [], {}

    def person(uid, by):
        k, name = who(users, uid, by, twins)
        if k not in index:
            u = users.get(k) or {}
            index[k] = len(people)
            people.append(dict(key=k, name=name, joined=u.get("made"), changes=0, kinds=collections.Counter(), labels=set(), frames=set(),
                               marked=0, reopened=0, loaded=0, first=None, last=None))
        return index[k]

    for uid in sorted(users, key=lambda k: users[k].get("made") or ""):
        if twins[uid] == uid:
            person(uid, users[uid]["name"])
    events = []
    for r in revs:
        k = person(r["user"], r["by"])
        p = people[k]
        p["changes"] += 1
        p["kinds"].update(r["what"])
        p["labels"].add((r["frame"], r["id"]))
        p["frames"].add(r["frame"])
        if "why" in r:
            p["loaded"] += 1
        p["first"] = min(filter(None, (p["first"], r["at"])), default=None)
        p["last"] = max(filter(None, (p["last"], r["at"])), default=None)
        events.append([r["at"], k, 0])
    for m in marks:
        k = person(m["user"], m["by"])
        p = people[k]
        p["marked" if m["done"] else "reopened"] += 1
        p["frames"].add(m["frame"])
        p["first"] = min(filter(None, (p["first"], m["at"])), default=None)
        p["last"] = max(filter(None, (p["last"], m["at"])), default=None)
        events.append([m["at"], k, 1])
    for p in people:
        p.update(kinds=dict(p["kinds"]), labels=len(p["labels"]), frames=len(p["frames"]))
        if not keys:
            del p["key"]
    recent, every = [], entries(revs, marks)
    for r in reversed(every[-RECENT:]):
        k = index[who(users, r["user"], r["by"], twins)[0]]
        if "done" in r:  # a whole frame marked right or opened again: no label
            recent.append(dict(at=r["at"], who=k, frame=r["frame"], kind="frame", what=mark_words(r)))
            continue
        t = r["state"].get("taxon") or {}
        recent.append(dict(at=r["at"], who=k, frame=r["frame"], id=r["id"], rev=r["rev"], what=r["what"], name=t.get("name"),
                           removed=bool(r["state"].get("removed")), **({"why": r["why"]} if "why" in r else {})))
    times = [e[0] for e in events if e[0]]
    return dict(title=store.index.get("title", "Mask review"), people=people, events=[e for e in events if e[0]], recent=recent,
                entries=len(every), changes=len(revs), labels=len({(r["frame"], r["id"]) for r in revs}), **progress(store),
                first=min(times, default=None), last=max(times, default=None))


def combine(title, sites):
    """Several sites' summaries (made with keys=True) as one: a person is the same on every site (one list of profiles), so
    their counts add up. sites: [(key, name, summary)]. Each change and event says its site; each site has its own totals."""
    people, index = [], {}
    events, recent, out_sites = [], [], []
    for n, (key, name, a) in enumerate(sites):
        here = {}
        for i, p in enumerate(a["people"]):
            if p["key"] not in index:
                index[p["key"]] = len(people)
                people.append(dict(p, kinds=collections.Counter(), changes=0, labels=0, frames=0, marked=0, reopened=0, loaded=0,
                                   first=None, last=None, joined=p["joined"]))
            q = people[index[p["key"]]]
            here[i] = index[p["key"]]
            for f in ("changes", "labels", "frames", "marked", "reopened", "loaded"):
                q[f] += p[f]
            q["kinds"].update(p["kinds"])
            q["first"] = min(filter(None, (q["first"], p["first"])), default=None)
            q["last"] = max(filter(None, (q["last"], p["last"])), default=None)
            q["joined"] = min(filter(None, (q["joined"], p["joined"])), default=None)
        events += [[e[0], here[e[1]], e[2], n] for e in a["events"]]
        recent += [dict(r, who=here[r["who"]], site=n) for r in a["recent"]]
        out_sites.append(dict(key=key, name=name, title=a["title"], animals=a["animals"], checked=a["checked"], frames=a["frames"],
                              marked=a["marked"], changes=a["changes"], entries=a["entries"], last=a["last"],
                              active=sum(1 for p in a["people"] if p["changes"] or p["marked"] or p["reopened"])))
    order = sorted(range(len(people)), key=lambda i: (people[i]["joined"] or "9999", i))  # in the order they joined, as on one site
    new = {old: k for k, old in enumerate(order)}
    people = [dict(people[i], kinds=dict(people[i]["kinds"])) for i in order]
    for p in people:
        del p["key"]
    for e in events:
        e[1] = new[e[1]]
    for r in recent:
        r["who"] = new[r["who"]]
    recent.sort(key=lambda r: r["at"] or "", reverse=True)
    total = lambda f: sum(s[f] for s in out_sites)  # noqa: E731
    times = [e[0] for e in events]
    return dict(title=title, people=people, events=events, recent=recent[:RECENT], sites=out_sites, entries=total("entries"),
                changes=total("changes"), labels=sum(a["labels"] for _, _, a in sites), animals=total("animals"), checked=total("checked"),
                frames=total("frames"), marked=total("marked"), first=min(times, default=None), last=max(times, default=None))


def progress(store):
    """The review page's own counts, by the same rule: animals checked of those it shows (a label under the cut or
    removed is not one), and frames marked right of all frames."""
    from .store import checked, kept  # here: the store imports this module
    animals = done = frames = marked = 0
    for x in store.listed():
        f = store.merged(x["id"])
        frames += 1
        marked += bool(f["done"])
        for lab in f["labels"]:
            if kept(f, lab, store.cut):
                animals += 1
                done += checked(f, lab)
    return dict(animals=animals, checked=done, frames=frames, marked=marked)


HEAD = ["time_utc", "person", "frame", "label", "revision", "what_changed", "scientific_name", "aphia_id", "removed", "checked",
        "not_sure", "note", "x0", "y0", "x1", "y1", "from_file"]


def csv_rows(store, history):
    """Every change, oldest first: when, who, which label, what it changed, and the label after it. A frame marked right or
    opened again is a row of its own, with the label's columns empty."""
    revs, marks = history.changes(store)
    users = store.users()
    twins = same_people(users)
    for r in entries(revs, marks):
        if "done" in r:
            yield [r["at"] or "", who(users, r["user"], r["by"], twins)[1], r["frame"], "", "", " + ".join(mark_words(r))] + [""] * 11
            continue
        s, t = r["state"], r["state"].get("taxon") or {}
        yield [r["at"] or "", who(users, r["user"], r["by"], twins)[1], r["frame"], r["id"], r["rev"], " + ".join(r["what"]),
               t.get("name", ""), t.get("id") or "", "yes" if s.get("removed") else "", "yes" if s.get("ok") else "",
               "yes" if s.get("unsure") else "", s.get("note") or "", *(s.get("box") or ["", "", "", ""]), r.get("why", "")]


def export_csv(store, history):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(HEAD)
    w.writerows(csv_rows(store, history))
    return out.getvalue().encode()


def export_csv_sites(sites):
    """Every change on every site, oldest first, with the site in the first column. sites: [(key, store)]."""
    rows = [[key] + row for key, store in sites for row in csv_rows(store, store.history)]
    rows.sort(key=lambda r: r[1])
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["site"] + HEAD)
    w.writerows(rows)
    return out.getvalue().encode()
