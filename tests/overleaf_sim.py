"""A simulated Overleaf project with its local Dropbox folder and one clock.

The history follows Overleaf's published source (services/project-history,
SummarizedUpdatesManager.js): a change takes one version, neighbouring changes
of the same origin less than five minutes apart are shown as one update, and a
file that arrives through Dropbox replaces the document without a merge.
Everything else is the real cli.refresh_project and cli.cmd_hook.
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import time as _time
import types
import unittest
import zipfile

import _env  # noqa: F401

from overleaf_sync_now import cli

PID = "c" * 24
ME, COAUTHOR = "a" * 24, "b" * 24
START = 1_790_000_000.0


class Clock:
    """Stands in for the time module; `sleep` moves the clock."""

    def __init__(self):
        self.now = START
        self.module = types.SimpleNamespace(
            time=lambda: self.now, monotonic=_time.monotonic, sleep=self.advance,
            strftime=lambda f, t=None: _time.strftime(f, t or _time.localtime(self.now)),
            gmtime=lambda: _time.gmtime(self.now))

    def advance(self, seconds):
        self.now += seconds


class Overleaf:
    def __init__(self, clock):
        self.clock, self.docs, self.log, self.snapshots = clock, {}, [], [{}]
        self.downloads = 0
        self.zip_error = None       # raised by the next downloads
        self.missing_in_zip = set()
        self.has_diff = True

    def _push(self, origin, user, paths=(), ops=()):
        self.log.append({"ts": int(self.clock.now * 1000), "origin": origin, "user": user,
                         "paths": list(paths), "ops": list(ops)})
        self.snapshots.append(dict(self.docs))

    # -- on overleaf.com
    def web(self, path, text, user=COAUTHOR):
        op = [] if path in self.docs else [{"add": {"pathname": path}}]
        self.docs[path] = text
        self._push(None, user, [] if op else [path], op)

    def web_append(self, path, line):
        self.web(path, self.docs[path] + line + "\n")

    def web_remove(self, path):
        del self.docs[path]
        self._push(None, COAUTHOR, ops=[{"remove": {"pathname": path}}])

    def web_rename(self, old, new):
        self.docs[new] = self.docs.pop(old)
        self._push(None, COAUTHOR, ops=[{"rename": {"pathname": old, "newPathname": new}}])

    def web_restore(self, path, text):
        """"Restore this version" of one file deletes it and adds it again."""
        del self.docs[path]
        self._push("file-restore", COAUTHOR, ops=[{"remove": {"pathname": path}}])
        self.docs[path] = text
        self._push("file-restore", COAUTHOR, ops=[{"add": {"pathname": path}}])

    def web_comment(self):
        self._push(None, COAUTHOR)

    # -- through somebody's Dropbox
    def upload(self, path, text, user=ME):
        if self.docs.get(path) == text:
            return
        new = path not in self.docs
        self.docs[path] = text
        self._push("dropbox", user, [] if new else [path], [{"add": {"pathname": path}}] if new else [])

    def upload_rename(self, old, new, text):
        """A local rename arrives as a delete and a new file."""
        del self.docs[old]
        self._push("dropbox", ME, ops=[{"remove": {"pathname": old}}])
        self.upload(new, text)

    # -- what the tool asks for
    @property
    def version(self):
        return len(self.log)

    def updates(self, page=25):
        out, to_v = [], None
        for v in range(len(self.log) - 1, -1, -1):
            u = self.log[v]
            to_v = v + 1 if to_v is None else to_v
            if not u["paths"] and not u["ops"]:
                continue  # a comment: the version goes up, no update is listed
            ops = [{**o, "atV": v} for o in u["ops"]]
            last = out[-1] if out else None
            if (last and last["meta"].get("origin", {}).get("kind") == u["origin"]
                    and last["meta"]["end_ts"] - u["ts"] < 300_000
                    and not (u["paths"] and last["project_ops"]) and not (ops and last["pathnames"])):
                last["fromV"] = v
                last["meta"]["start_ts"] = u["ts"]
                last["project_ops"] += ops
                last["pathnames"] += [p for p in u["paths"] if p not in last["pathnames"]]
                if u["user"] not in [x["id"] for x in last["meta"]["users"]]:
                    last["meta"]["users"].append({"id": u["user"]})
            else:
                meta = {"users": [{"id": u["user"]}], "start_ts": u["ts"], "end_ts": u["ts"]}
                if u["origin"]:
                    meta["origin"] = {"kind": u["origin"]}
                out.append({"fromV": v, "toV": to_v, "meta": meta, "pathnames": list(u["paths"]),
                            "project_ops": ops})
            to_v = v
        return {"updates": out[:page]}

    def zip(self):
        self.downloads += 1
        if self.zip_error:
            raise self.zip_error
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for path, text in self.docs.items():
                if path not in self.missing_in_zip:
                    z.writestr(path, text)
        return buf.getvalue()

    def doc_versions(self, path, from_v, to_v):
        if not self.has_diff:
            return None
        for v in range(from_v, to_v):
            if {"add": {"pathname": path}} in self.log[v]["ops"]:
                from_v = v + 1  # a file that is added again has no history before that
        a, b = self.snapshots[from_v].get(path), self.snapshots[to_v].get(path)
        return None if a is None or b is None else (a, b)

    def doc_authors(self, path, from_v, to_v):
        return {u["user"] for u in self.log[from_v:to_v] if path in u["paths"]} if self.has_diff else None


class SimTest(unittest.TestCase):
    """self.ol is overleaf.com, self.folder the local copy, self.clock the time."""
    FILES = {"main.tex": "intro\n", "b.tex": "b\n", "refs.bib": "r\n"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = pathlib.Path(tmp.name).resolve()
        self.data, self.folder = base / "data", base / "Dropbox" / "Apps" / "Overleaf" / "Paper"
        self.data.mkdir()
        self.folder.mkdir(parents=True)
        self.clock = Clock()
        self.ol = Overleaf(self.clock)
        for name, file in (("CACHE_DIR", ""), ("CACHE_FILE", "cookies.json"), ("STATE_FILE", "state.json"),
                           ("VERSIONS_FILE", "versions.json"), ("INDEX_FILE", "projects.json"),
                           ("WEB_REMOVED_FILE", "web-removed.json"), ("_VALIDATION_FILE", ".validated-at")):
            self.patch(name, self.data / file)
        records = [{"id": PID, "name": "Paper", "trashed": False, "archived": False}]
        self.patch("time", self.clock.module)
        self.patch("fetch_updates", lambda pid: self.ol.updates())
        self.patch("fetch_longer_history", lambda pid: self.ol.updates(page=200))
        self.patch("download_zip", lambda pid: self.ol.zip())
        self.patch("fetch_doc_versions", lambda pid, *a: self.ol.doc_versions(*a))
        self.patch("fetch_doc_authors", lambda pid, *a: self.ol.doc_authors(*a))
        self.patch("_load_projects_records", lambda **k: records)
        self.patch("_load_cached_projects_records", lambda: records)
        real = cli._replace_with_retry

        def replace(src, dst):
            real(src, dst)
            os.utime(dst, (self.clock.now, self.clock.now))
        self.patch("_replace_with_retry", replace)
        (self.folder / cli.PROJECT_MARKER).write_text(json.dumps({"project_id": PID}))
        (self.data / "account.json").write_text(json.dumps({"id": ME}))

    def patch(self, name, value):
        self.addCleanup(setattr, cli, name, getattr(cli, name))
        setattr(cli, name, value)

    def synced(self):
        """An hour-old project whose local copy is up to date."""
        for path, text in self.FILES.items():
            self.ol.web(path, text)
        self.later(3600)
        self.sync()
        self.later(3600)

    def later(self, seconds):
        self.clock.advance(seconds)

    def read(self, rel):
        return (self.folder / rel).read_text() if (self.folder / rel).exists() else None

    def save(self, rel, text, ago=0):
        path = self.folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (self.clock.now - ago, self.clock.now - ago))

    def append(self, rel, line):
        self.save(rel, self.read(rel) + line + "\n")

    def dropbox(self, rel):
        """Dropbox uploads the local file and Overleaf takes it."""
        self.ol.upload(rel, self.read(rel))

    def version(self):
        return cli._load_versions().get(PID)

    def sync(self, **kw):
        self.report = {}
        with _quiet() as err:
            status = cli.refresh_project(PID, self.folder, report=self.report, **kw)
        self.err = err.getvalue()
        return status

    def hook(self, tool, rel=None, command=None, session="s1", cwd=None, agent=None):
        """(exit code, everything the agent is told)."""
        tool_input = {"command": command} if command else {"file_path": str(self.folder / rel)}
        if tool == "Grep":
            tool_input = {"pattern": "x", "path": tool_input["file_path"], "output_mode": "content"}
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or self.folder),
                   "session_id": session, "hook_event_name": "PreToolUse"}
        if agent:
            payload["agent_id"] = agent
        stdin, stdout = sys.stdin, sys.stdout
        sys.stdin, sys.stdout = io.StringIO(json.dumps(payload)), io.StringIO()
        try:
            with _quiet() as err, self.assertRaises(SystemExit) as cm:
                cli.cmd_hook([])
            out = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = stdin, stdout
        code = cm.exception.code or 0
        note = json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""
        return code, err.getvalue() if code == 2 else note

    def aside(self, kind):
        """The texts kept under backups/ or conflicts/."""
        return [p.read_text() for p in sorted((self.data / kind).rglob("*")) if p.is_file()]


class _quiet:
    def __enter__(self):
        self.stderr, sys.stderr = sys.stderr, io.StringIO()
        return sys.stderr

    def __exit__(self, *exc):
        sys.stderr = self.stderr
