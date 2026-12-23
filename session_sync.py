"""Follow Codex session names in Herdr tabs and publish sidebar metadata."""

import argparse
import json
import os
import re
import socket
import sqlite3
import sys
import time
import unicodedata
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

SOURCE = "local:herdr-session-sync"
KEYS = ("session_name", "provider", "model", "effort")
PROVIDER_COLUMNS = 8
POLL_SECONDS = 2
REFRESH_SECONDS = 40
TTL_MS = 120_000
MAX_RESPONSE = 8 * 1024 * 1024


class Unavailable(Exception):
    """A local dependency is absent or returned an unexpected response."""


class Herdr:
    def __init__(self, path):
        self.path = path

    def request(self, method, **params):
        request = {"id": SOURCE, "method": method, "params": params}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.5)
            client.connect(str(self.path))
            client.sendall(json.dumps(request).encode() + b"\n")
            with client.makefile("rb") as stream:
                line = stream.readline(MAX_RESPONSE + 1)
        if not line or len(line) > MAX_RESPONSE:
            raise Unavailable("Invalid Herdr response size")
        reply = json.loads(line)
        if reply.get("id") != SOURCE or "error" in reply or "result" not in reply:
            raise Unavailable(f"Herdr rejected {method}")
        return reply["result"]

    def snapshot(self):
        # Read labels and pane-to-tab bindings at the same point in time.
        snap = self.request("session.snapshot").get("snapshot") or {}
        if not all(isinstance(snap.get(k), list) for k in ("panes", "tabs")):
            raise Unavailable("Incomplete Herdr session snapshot")
        return snap

    def rename(self, tab_id, title):
        self.request("tab.rename", tab_id=tab_id, label=title)

    def publish(self, pane_id, tokens):
        # Only change our display tokens. Never claim agent lifecycle authority.
        self.request("pane.report_metadata", pane_id=pane_id, source=SOURCE,
                     tokens=tokens, ttl_ms=TTL_MS)


def index_path(home):
    indexes = []
    for path in home.glob("state_*.sqlite"):
        version = re.fullmatch(r"state_(\d+)\.sqlite", path.name)
        if version and path.is_file():
            indexes.append((int(version[1]), path))
    if not indexes:
        raise Unavailable("No local Codex thread index")
    return max(indexes)[1]


def clean(value):
    if not isinstance(value, str):
        return None
    # Match Herdr's 80-character token limit and keep each row on one line.
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())[:80].strip() or None


def provider_short(value):
    """Use the first alphanumeric word and fit the ellipsis inside the column limit."""
    word = []
    columns = 0
    for char in unicodedata.normalize("NFC", value or ""):
        if char.isalnum():
            width = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            if columns + width > PROVIDER_COLUMNS:
                if columns == PROVIDER_COLUMNS:
                    word.pop()  # Make room for the ellipsis, keeping marks with their letter.
                return "".join(word) + "…"
            word.append(char)
            columns += width
        elif word:
            if not unicodedata.category(char).startswith("M"):
                break
            word[-1] += char
    return "".join(word) or None


class Session(NamedTuple):
    name: str | None
    tokens: dict


def session(name, provider, model, effort):
    # Tab labels have no sidebar token length limit. Preserve spacing and Unicode.
    title = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", name or "").strip()
    tokens = dict(zip(KEYS, map(clean, (name, provider, model, effort))))
    tokens["provider_short"] = provider_short(tokens["provider"])
    return Session(title or None, tokens)


def read_threads(home, ids):
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    sql = ("SELECT id, name, model_provider, model, reasoning_effort "
           f"FROM threads WHERE id IN ({marks})")
    uri = index_path(home).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only = ON")
        return {sid: session(*fields) for sid, *fields in db.execute(sql, tuple(ids))}


def thread_id(pane):
    session = pane.get("agent_session") or {}
    if (pane.get("agent") == "codex" and session.get("agent") == "codex"
            and session.get("kind") == "id" and isinstance(session.get("value"), str)):
        return session["value"] or None
    return None


def tab_owners(snapshot):
    """Map Codex tabs to one unambiguous session ID or None. Ignore plain shells."""
    owners = defaultdict(set)
    codex_tabs = set()
    for pane in snapshot["panes"]:
        tab = pane.get("tab_id")
        if not tab or not pane.get("agent"):
            continue
        if pane["agent"] == "codex":
            codex_tabs.add(tab)
        # Other agents and unbound Codex panes both contribute a None veto.
        owners[tab].add(thread_id(pane))
    return {tab: next(iter(owners[tab])) if len(owners[tab]) == 1 else None
            for tab in codex_tabs}


def tab_plan(snapshot, threads):
    owners = tab_owners(snapshot)
    changes = []
    matched = skipped = 0
    for tab in snapshot["tabs"]:
        key = tab["tab_id"]
        if key not in owners:
            continue
        sid = owners[key]
        thread = threads.get(sid)
        if not thread or not thread.name:
            skipped += 1
        elif tab["label"] == thread.name:
            matched += 1
        else:
            changes.append(dict(tab=key, session=sid, before=tab["label"], after=thread.name))
    return changes, matched, skipped


class Sync:
    def __init__(self, herdr, home):
        self.herdr = herdr
        self.home = home
        self.sent = {}

    def tick(self, *, check=False, preview=False):
        check = check or preview
        snapshot = self.herdr.snapshot()
        rows = snapshot["panes"]
        bindings = {p["pane_id"]: thread_id(p) for p in rows if p.get("agent") == "codex"}
        ids = {sid for sid in bindings.values() if sid}
        threads = read_threads(self.home, ids)
        changes, aligned, skipped = tab_plan(snapshot, threads)
        now = time.monotonic()
        counts = dict(codex=len(bindings), waiting=0, missing=0, matched=0,
                      complete=0, in_sync=0, published=0, conflicts=0,
                      tabs_in_sync=aligned, tabs_skipped=skipped,
                      tabs_pending=len(changes), renamed=0)
        if preview:
            counts["changes"] = changes
        live = {p["pane_id"] for p in rows}
        self.sent = {k: v for k, v in self.sent.items() if k in live}
        for pane in rows:
            pid = pane["pane_id"]
            sid = bindings.get(pid)
            last = self.sent.get(pid)
            current = pane.get("tokens") or {}
            thread = threads.get(sid)
            desired = thread.tokens if thread else None
            if desired is None:
                if pid in bindings:
                    counts["missing" if sid else "waiting"] += 1
                if last and not check:
                    # A pane can be reused for another agent or an unbound picker.
                    clear = {k: None for k, v in last[1].items() if v and current.get(k) == v}
                    if clear:
                        self.herdr.publish(pid, clear)
                    del self.sent[pid]
                continue
            counts["matched"] += 1
            counts["complete"] += int(all(desired.values()))
            equal = all(current.get(k) == v for k, v in desired.items())
            counts["in_sync"] += int(equal)
            # Do not take over fields written by a different reporter.
            previous = last[1] if last else {}
            if any(current.get(k) not in (None, value, previous.get(k)) for k, value in desired.items()):
                counts["conflicts"] += 1
                continue
            if check:
                continue
            if last and last[0] == sid and last[1] == desired and equal and now - last[2] < REFRESH_SECONDS:
                continue
            self.herdr.publish(pid, desired)
            self.sent[pid] = (sid, desired, now)
            counts["in_sync"] += int(not equal)
            counts["published"] += 1
        if changes and not check:
            # A pane could have moved, closed or switched sessions during the DB read.
            fresh = self.herdr.snapshot()
            owners = tab_owners(fresh)
            labels = {t["tab_id"]: t["label"] for t in fresh["tabs"]}
            for change in changes:
                tab = change["tab"]
                if owners.get(tab) != change["session"] or labels.get(tab) != change["before"]:
                    continue
                try:
                    self.herdr.rename(tab, change["after"])
                except Unavailable:
                    # One tab closing must not block updates to its neighbours.
                    continue
                counts["renamed"] += 1
                counts["tabs_in_sync"] += 1
                counts["tabs_pending"] -= 1
        return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--watch", action="store_true", help="Watch for changes until stopped")
    mode.add_argument("--check", action="store_true", help="Compare saved and displayed values without writing")
    mode.add_argument("--preview", action="store_true", help="List proposed tab renames without writing")
    mode.add_argument("--once", action="store_true", help="Publish one update")
    args = parser.parse_args()
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex").expanduser()
    path = Path(os.getenv("HERDR_SOCKET_PATH") or Path.home() / ".config/herdr/herdr.sock")
    sync = Sync(Herdr(path), home)
    while True:
        try:
            status = sync.tick(check=args.check, preview=args.preview)
        except (OSError, sqlite3.Error, ValueError, Unavailable) as exc:
            if not args.watch:
                print(f"Cannot sync local metadata: {exc}", file=sys.stderr)
                return 2
            # Herdr may be stopped or the local index may be temporarily locked.
            time.sleep(5)
            continue
        if not args.watch:
            print(json.dumps(status, ensure_ascii=False))
            if args.preview:
                return 0
            return int(bool(status["conflicts"] or status["tabs_pending"]
                            or status["in_sync"] != status["matched"]))
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
