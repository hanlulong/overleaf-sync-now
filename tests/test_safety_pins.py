"""Data-safety behaviour that no other test pinned (found by mutation testing)."""
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest
import zipfile
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _env  # noqa: E402,F401
import requests  # noqa: E402
from overleaf_sync_now import cli  # noqa: E402

PID, PID2 = "a" * 24, "b" * 24
COOKIE = {cli.SESSION_COOKIE: "v"}


def zip_of(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


def upd(from_v, to_v, paths, minutes_ago, kind=None, ops=()):
    u = {"fromV": from_v, "toV": to_v, "pathnames": list(paths),
         "meta": {"end_ts": (time.time() - minutes_ago * 60) * 1000}}
    if kind:
        u["meta"]["origin"] = {"kind": kind}
    if ops:
        u["project_ops"] = list(ops)
    return u


class Env(unittest.TestCase):
    """Every data-dir path in a temp dir; anything patched is restored."""
    FILES = {"CACHE_FILE": "cookies.json", "STATE_FILE": "state.json", "VERSIONS_FILE": "versions.json",
             "INDEX_FILE": "projects.json", "WEB_REMOVED_FILE": "web-removed.json",
             "_VALIDATION_FILE": ".validated-at"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(tmp.name).resolve()
        self.data = self.base / "data"
        self.data.mkdir()
        self.overleaf = self.base / "Dropbox" / "Apps" / "Overleaf"
        self.overleaf.mkdir(parents=True)
        self.patch(cli, "CACHE_DIR", self.data)
        for attr, name in self.FILES.items():
            self.patch(cli, attr, self.data / name)
        self.err = io.StringIO()
        self.patch(sys, "stderr", self.err)
        self.patch(sys, "stdout", io.StringIO())

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def project(self, name="Paper", pid=PID, files=("main.tex",), minutes_ago=600):
        folder = self.overleaf / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / cli.PROJECT_MARKER).write_text(json.dumps({"project_id": pid}))
        for f in files:
            self.local(folder / f, "LOCAL " + f, minutes_ago)
        return folder

    def local(self, path, text, minutes_ago):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        t = time.time() - minutes_ago * 60
        os.utime(path, (t, t))

    def serve(self, updates, files):
        self.patch(cli, "fetch_updates", lambda pid: {"updates": updates})
        self.patch(cli, "download_zip", lambda pid: zip_of(files))

    def hook(self, tool, **tool_input):
        payload = {"tool_name": tool, "tool_input": tool_input}
        if "cwd" in tool_input:
            payload["cwd"] = str(tool_input.pop("cwd"))
        sys.stdin, old = io.StringIO(json.dumps(payload)), sys.stdin
        sys.stderr = err = io.StringIO()
        try:
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_hook([])
        finally:
            sys.stdin, sys.stderr = old, self.err
        return cm.exception.code or 0, err.getvalue()


class CookieCheckPins(Env):
    def respond(self, status):
        self.requests = []

        def get(session, url, **kw):
            self.requests.append((url, kw, session))
            r = requests.Response()
            r.status_code = status
            return r
        self.patch(requests.Session, "get", get)

    def test_redirects_are_not_followed_and_429_is_not_a_rejection(self):
        self.respond(302)
        self.assertEqual(cli._check_cookies(COOKIE)[0], "rejected")
        self.assertIs(self.requests[0][1]["allow_redirects"], False)
        self.assertTrue(self.requests[0][1]["timeout"])
        self.respond(429)
        self.assertEqual(cli._check_cookies(COOKIE)[0], "unreachable")

    def test_validation_is_reused_for_60_s_only_and_never_with_use_cache_false(self):
        self.respond(302)
        tag = cli._cookie_tag(COOKIE)
        cli._VALIDATION_FILE.write_text(f"{time.time() - 30} {tag}")
        self.assertEqual(cli._check_cookies(COOKIE)[0], "ok")
        self.assertEqual(self.requests, [])
        self.assertEqual(cli._check_cookies(COOKIE, use_cache=False)[0], "rejected")
        cli._VALIDATION_FILE.write_text(f"{time.time() - 90} {tag}")
        self.assertEqual(cli._check_cookies(COOKIE)[0], "rejected")

    def test_cookies_are_scoped_to_overleaf(self):
        self.respond(200)
        cli._save_cache(COOKIE)
        session = cli.get_session()
        self.assertEqual([(c.name, c.domain) for c in session.cookies], [(cli.SESSION_COOKIE, ".overleaf.com")])
        # requests builds the header anew for every redirect that it follows.
        for url, sent in ((cli.BASE, True), ("http://www.overleaf.com", False), ("https://overleaf.com.example", False)):
            headers = session.prepare_request(requests.Request("GET", f"{url}/project")).headers
            self.assertEqual("Cookie" in headers, sent, url)

    def test_unreachable_while_checking_a_browsers_cookie_is_not_auth_expired(self):
        self.patch(cli, "_browser_cookie_candidates", lambda: [("chrome", dict(COOKIE))])
        self.patch(cli, "_check_cookies", lambda c, use_cache=True: (
            ("unreachable", requests.exceptions.ConnectionError("x")) if c else ("missing", None)))
        with self.assertRaises(cli.NetworkUnavailable):
            cli.get_session()

    def test_a_session_found_in_a_browser_is_cached(self):
        self.respond(200)
        self.patch(cli, "_browser_cookie_candidates", lambda: [("chrome", dict(COOKIE))])
        cli.get_session()
        self.assertEqual(json.loads(cli.CACHE_FILE.read_text()), COOKIE)

    def test_a_dropped_connection_after_validation_is_network_unavailable(self):
        def get(url, **kw):
            self.assertTrue(kw.get("timeout"))
            raise requests.exceptions.ConnectionError("reset")
        self.patch(cli, "get_session", lambda **kw: mock.Mock(get=get))
        for fn in (cli.fetch_updates, cli.download_zip):
            with self.assertRaises(cli.NetworkUnavailable):
                fn(PID)


class RefreshPins(Env):
    def test_bootstrap_uses_each_files_own_change_time(self):
        # A real page has many entries. main.tex and new.tex changed on the
        # web an hour ago; the local copies are a day old, newer than the
        # page's oldest entry but older than the web edits: they are stale.
        folder = self.project(files=("main.tex", "new.tex"), minutes_ago=1440)
        self.serve([upd(11, 12, ["main.tex"], 60),
                    upd(10, 11, [], 60, ops=[{"add": {"pathname": "new.tex"}, "atV": 10}]),
                    upd(1, 2, ["old.tex"], 60 * 24 * 30)], {"main.tex": "WEB", "new.tex": "WEB"})
        report = {}
        cli.refresh_project(PID, folder, report=report)
        self.assertEqual(report["conflicts"], {})
        self.assertEqual(sorted(report["written"]), ["main.tex", "new.tex"])

    def test_page_without_timestamps_takes_overleafs_copy(self):
        folder = self.project()
        self.serve([{"toV": 5, "pathnames": ["main.tex"]}], {"main.tex": "WEB"})
        cli.refresh_project(PID, folder)
        self.assertEqual((folder / "main.tex").read_text(), "WEB")

    def test_only_dropbox_origin_is_an_echo(self):
        folder = self.project()
        for n, kind in enumerate(("github", "git-bridge", "file-restore", "history-resync")):
            cli.VERSIONS_FILE.write_text(json.dumps({PID: 10}))
            self.serve([upd(10, 11, ["main.tex"], 1, kind=kind), {"toV": 10}], {"main.tex": f"WEB {n}"})
            cli.refresh_project(PID, folder)
            self.assertEqual((folder / "main.tex").read_text(), f"WEB {n}", kind)

    def test_a_write_that_keeps_failing_is_an_error_not_a_success(self):
        folder = self.project()
        cli.VERSIONS_FILE.write_text(json.dumps({PID: 10}))
        self.serve([upd(10, 11, ["main.tex"], 1), {"toV": 10}], {"main.tex": "WEB"})
        self.patch(cli.time, "sleep", lambda s: None)
        real = os.replace

        def locked(src, dst):
            if pathlib.Path(dst).name == "main.tex" and "backups" not in str(dst):
                raise PermissionError(13, "in use by another process", str(dst))
            return real(src, dst)
        self.patch(cli.os, "replace", locked)
        try:
            cli.refresh_project(PID, folder)
        except PermissionError:
            pass
        self.assertEqual(cli._load_versions()[PID], 10)

    def test_replace_is_retried(self):
        self.patch(cli.time, "sleep", lambda s: None)
        real, fails = os.replace, [1, 1]

        def flaky(src, dst):
            if fails:
                fails.pop()
                raise PermissionError(13, "busy")
            return real(src, dst)
        self.patch(cli.os, "replace", flaky)
        cli._atomic_write_text(self.data / "x.json", "{}")
        self.assertEqual((self.data / "x.json").read_text(), "{}")

    def test_no_backup_means_no_overwrite(self):
        folder = self.project()
        self.patch(cli, "_save_aside", mock.Mock(side_effect=OSError("disk full")))
        try:
            cli._extract_files(zip_of({"main.tex": "WEB"}), folder, None, project_id=PID)
        except OSError:
            pass
        self.assertEqual((folder / "main.tex").read_text(), "LOCAL main.tex")

    def test_markers_below_the_root_are_not_extracted_either(self):
        folder = self.project()
        cli._extract_files(zip_of({f"sub/{cli.PROJECT_MARKER}": "{}", f"sub/{cli.IGNORE_MARKER}": "",
                                   "sub/a.tex": "x"}), folder, None, project_id=PID)
        self.assertEqual([p.name for p in (folder / "sub").iterdir()], ["a.tex"])

    def test_backups_are_private_and_kept_for_30_days(self):
        root = self.data / "backups" / PID
        for name, days in (("young", 29), ("old", 31)):
            (root / name).mkdir(parents=True)
            t = time.time() - days * 86400
            os.utime(root / name, (t, t))
        folder = self.project()
        cli._extract_files(zip_of({"main.tex": "WEB"}), folder, None, project_id=PID)
        self.assertTrue((root / "young").exists())
        self.assertFalse((root / "old").exists())
        copy, = root.rglob("main.tex")
        if os.name == "posix":
            self.assertEqual(copy.stat().st_mode & 0o777, 0o600)

    def test_corrupt_json_files_do_not_stop_a_refresh(self):
        folder = self.project()
        self.serve([upd(10, 11, ["main.tex"], 1)], {"main.tex": "WEB"})
        for f in (cli.VERSIONS_FILE, cli.STATE_FILE, self.data / "conflicts-pending.json",
                  self.data / "extracted.json", cli.WEB_REMOVED_FILE):
            f.write_text("{half")
        code, err = self.hook("Write", file_path=str(folder / "main.tex"))
        self.assertEqual(code, 2, err)
        self.assertIn("Re-read", err)
        cli.mark_synced(PID)
        self.assertTrue(cli.is_debounced(PID))  # a corrupt state file is replaced, not kept


class LockedStateFile(Env):
    """Another process has a state file open for a moment (Windows)."""

    def fail_to_open(self, name, error, times):
        real, left = open, [1] * times

        def flaky(path, *a, **kw):
            if left and str(path).endswith(name):
                left.pop()
                raise error
            return real(path, *a, **kw)
        patcher = mock.patch.object(cli, "open", flaky, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_it_is_read_a_moment_later(self):
        cli._update_pending_conflicts(PID, add={"main.tex": "copy"})
        path = cli._pending_conflicts_file()
        self.fail_to_open(path.name, PermissionError(13, "used by another process"), 3)
        with mock.patch.object(cli, "os", types.SimpleNamespace(**{**vars(os), "name": "nt"})):
            self.assertEqual(cli._load_json_map(path), {PID: {"main.tex": "copy"}})

    def test_a_project_file_too(self):
        folder, report, read = self.project(), {}, cli._read_bytes

        def on_windows(path):
            with mock.patch.object(cli, "os", types.SimpleNamespace(**{**vars(os), "name": "nt"})):
                return read(path)
        self.fail_to_open("main.tex", PermissionError(13, "used by another process"), 3)
        with mock.patch.object(cli, "_read_bytes", on_windows):
            cli._extract_files(zip_of({"main.tex": "WEB"}), folder, None, project_id=PID, report=report)
        self.assertEqual((report["written"], report["failed"]), (["main.tex"], {}))

    def test_an_update_does_not_replace_what_it_could_not_read(self):
        cli._update_pending_conflicts(PID, add={"main.tex": "copy"})
        self.fail_to_open("conflicts-pending.json", OSError(5, "Input/output error"), 1)
        cli._update_pending_conflicts("d" * 24, add={"b.tex": "copy"})
        self.assertEqual(cli.pending_conflicts(PID), {"main.tex": "copy"})

    @unittest.skipIf(os.name != "posix" or os.getuid() == 0, "POSIX file modes")
    def test_a_file_of_another_user_is_replaced(self):
        cli._update_pending_conflicts(PID, add={"main.tex": "copy"})
        os.chmod(cli._pending_conflicts_file(), 0)
        cli._update_pending_conflicts(PID, add={"b.tex": "copy"})
        self.assertEqual(cli.pending_conflicts(PID), {"b.tex": "copy"})


class DebouncePins(Env):
    def test_windows_are_3_s_for_writes_and_30_s_for_reads(self):
        folder = self.project()
        calls = []
        self.patch(cli, "refresh_project", lambda *a, **k: calls.append(1))
        for tool, age, probes in (("Write", 2, 0), ("Write", 5, 1), ("Read", 28, 0), ("Read", 32, 1)):
            calls.clear()
            cli.STATE_FILE.write_text(json.dumps({PID: time.time() - age}))
            self.hook(tool, file_path=str(folder / "main.tex"))
            self.assertEqual(len(calls), probes, (tool, age))


class SaveAsideRace(Env):
    def test_two_copies_saved_at_the_same_moment_are_both_kept(self):
        real, other = cli._replace_with_retry, []

        def other_process_first(src, dst):
            if not other:
                other.append(None)
                other[0] = cli._save_aside("backups", PID, "20260101-000000", "main.tex", b"theirs")
            real(src, dst)
        self.patch(cli, "_replace_with_retry", other_process_first)
        mine = cli._save_aside("backups", PID, "20260101-000000", "main.tex", b"mine")
        self.assertEqual((mine.read_bytes(), other[0].read_bytes()), (b"mine", b"theirs"))

    def test_a_copy_that_could_not_be_saved_leaves_nothing(self):
        self.patch(cli, "_replace_with_retry", mock.Mock(side_effect=OSError(28, "No space left on device")))
        with self.assertRaises(OSError):
            cli._save_aside("backups", PID, "20260101-000000", "main.tex", b"x")
        self.assertEqual([p for p in (self.data / "backups").rglob("*") if p.is_file()], [])


class ShellGuardPins(Env):
    """A shell write that names no path the hook can resolve (`$(git ls-files
    '*.tex')`, `xargs`) still meets every guard for the project at cwd."""
    CMD = "python fix.py --ext=.tex"

    def setUp(self):
        super().setUp()
        self.folder = self.project()
        kind, paths, cwd = cli._hook_plan(
            {"tool_name": "Bash", "cwd": str(self.folder), "tool_input": {"command": self.CMD}})[:3]
        self.assertEqual((kind, paths, cwd), ("write", [], self.folder))
        cli.VERSIONS_FILE.write_text(json.dumps({PID: 10}))

    def test_guard_1_refreshed(self):
        self.serve([upd(10, 11, ["main.tex"], 1), {"toV": 10}], {"main.tex": "WEB"})
        code, err = self.hook("Bash", command=self.CMD, cwd=self.folder)
        self.assertEqual(code, 2, err)
        self.assertIn("pulled into main.tex", err)

    def test_guard_1b_protected(self):
        self.local(self.folder / "main.tex", "JUST SAVED", 0.1)
        self.serve([upd(10, 11, ["main.tex"], 0.05), {"toV": 10}], {"main.tex": "WEB"})
        code, err = self.hook("Bash", command=self.CMD, cwd=self.folder)
        self.assertEqual(code, 2, err)
        self.assertIn("Conflict: main.tex changed on Overleaf", err)

    def test_guard_1c_kept(self):
        self.serve([{"toV": 10}], {})
        cli._update_pending_conflicts(PID, add={"main.tex": str(self.data / "copy")})
        code, err = self.hook("Bash", command=self.CMD, cwd=self.folder)
        self.assertEqual(code, 2, err)
        self.assertIn("Conflict: main.tex differs", err)

    def test_an_edit_clears_only_its_own_conflict(self):
        self.serve([{"toV": 10}], {})
        cli._update_pending_conflicts(PID, add={"main.tex": "x", "other.tex": "y"})
        self.assertEqual(self.hook("Edit", file_path=str(self.folder / "main.tex"))[0], 2)
        self.assertEqual(cli.pending_conflicts(PID), {"other.tex": "y"})


class TargetPins(Env):
    def test_uppercase_relative_escaped_and_heredoc_paths(self):
        cwd = self.base
        t = lambda tool, **ti: cli._hook_plan({"tool_name": tool, "cwd": str(cwd), "tool_input": ti})[:3]
        self.assertEqual(t("Write", file_path="Sub/MAIN.TEX")[1], [cwd / "Sub/MAIN.TEX"])
        self.assertIn(cwd / "My Paper/a.tex", t("Bash", command=r"sed -i s/a/b/ My\ Paper/a.tex")[1])
        patch = "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: My Paper/a b.tex\n*** End Patch\nEOF"
        self.assertIn(cwd / "My Paper/a b.tex", t("Bash", command=patch)[1])
        self.assertEqual(cli._hook_plan({"tool_name": "Edit", "tool_input": "x"})[:3], (None, [], None))

    def test_only_real_deletes_count_as_deletes(self):
        d = lambda cmd: cli._pure_delete_targets(
            {"tool_name": "Bash", "cwd": str(self.base), "tool_input": {"command": cmd}})
        self.assertTrue(d("rm old.tex"))
        for cmd in ("rm notes.txt > old.tex", "git add old.tex", "git checkout old.tex"):
            self.assertEqual(d(cmd), set(), cmd)

    def test_every_unresolved_folder_and_failure_is_reported(self):
        self.patch(cli, "get_session", mock.Mock(side_effect=cli.AuthExpired("no login")))
        for name in ("One", "Two"):
            (self.overleaf / name).mkdir()
            (self.overleaf / name / "a.tex").write_text("x")
        code, err = self.hook("Bash", cwd=self.overleaf, command="cp One/a.tex Two/a.tex")
        self.assertEqual(code, 2)
        self.assertIn(str(self.overleaf / "One"), err)
        self.assertIn(str(self.overleaf / "Two"), err)

    def test_pass_through_failures_leave_a_note(self):
        folder = self.project()
        for exc, note in ((cli.RateLimited(9), "rate-limited"), (OSError("locked"), "could not write local"),
                          (RuntimeError("boom"), "refresh failed: boom")):
            self.patch(cli, "refresh_project", mock.Mock(side_effect=exc))
            cli.STATE_FILE.write_text(json.dumps({}))
            code, err = self.hook("Write", file_path=str(folder / "main.tex"))
            self.assertEqual(code, 0)
            self.assertIn(note, err)


class ResolverPins(Env):
    REC = [{"id": PID, "name": "Paper"}, {"id": PID2, "name": "Paper"}]

    def index(self, records, age=0):
        cli.INDEX_FILE.write_text(json.dumps({"version": cli.INDEX_FORMAT_VERSION,
                                              "ts": time.time() - age, "projects": records}))

    def resolve(self, folder, **kw):
        return cli.resolve_project(folder, verbose=False, **kw)

    def test_a_valid_marker_at_the_shared_level_shadows_nothing(self):
        (self.overleaf / cli.PROJECT_MARKER).write_text(json.dumps({"project_id": PID2}))
        self.index([{"id": PID, "name": "Paper"}])
        folder = self.overleaf / "Paper"
        folder.mkdir()
        self.assertEqual(self.resolve(folder)["project_id"], PID)

    def test_fingerprint_needs_exactly_one_match(self):
        self.index(self.REC)
        folder = self.overleaf / "Paper"
        folder.mkdir()
        (folder / "mine.tex").write_text("x")
        dbx = lambda p: {"updates": [upd(1, 2, [p], 1, kind="dropbox")]}
        cases = [({PID: "mine.tex", PID2: "mine.tex"}, None),   # both match: refuse
                 ({PID: "no.tex", PID2: "nope.tex"}, None),     # none matches: refuse
                 ({PID: "no.tex", PID2: None}, None),           # a failed probe is not a match
                 ({PID: "no.tex", PID2: "mine.tex"}, PID2)]
        for pages, want in cases:
            def fetch(pid):
                if pages[pid] is None:
                    raise RuntimeError("probe failed")
                return dbx(pages[pid])
            self.patch(cli, "fetch_updates", fetch)
            res = self.resolve(folder, read_only=True)
            self.assertEqual(res["project_id"], want, pages)
            self.assertFalse((folder / cli.PROJECT_MARKER).exists(), "read_only")
        self.assertEqual(self.resolve(folder)["project_id"], PID2)
        self.assertEqual(json.loads((folder / cli.PROJECT_MARKER).read_text())["project_id"], PID2)

    def test_auto_link_writes_the_marker_and_status_does_not(self):
        self.index([{"id": PID, "name": "Paper"}])
        folder = self.overleaf / "Paper"
        folder.mkdir()
        self.assertEqual(self.resolve(folder, read_only=True)["project_id"], PID)
        self.assertFalse((folder / cli.PROJECT_MARKER).exists())
        self.resolve(folder)
        self.assertTrue((folder / cli.PROJECT_MARKER).exists())

    def test_only_apps_overleaf_is_managed(self):
        other = self.base / "Documents" / "Overleaf" / "Paper"
        other.mkdir(parents=True)
        self.assertEqual(self.resolve(other)["reason"], "unmanaged")

    def test_index_expires_after_a_day(self):
        self.index(self.REC, age=cli.INDEX_TTL + 60)
        fresh = [{"id": PID, "name": "Fresh"}]
        self.patch(cli, "_refresh_projects_records", lambda **kw: fresh)
        self.assertEqual(cli._load_projects_records(), fresh)

    def test_a_project_list_that_cannot_be_saved_is_still_used(self):
        page = mock.Mock(status_code=200, text=f'<a href="/project/{PID}">Paper</a>')
        self.patch(cli, "get_session", lambda **kw: mock.Mock(get=lambda *a, **k: page))
        real = cli._atomic_write_text

        def readonly(path, text, **kw):
            if pathlib.Path(path).parent == self.data:
                raise PermissionError(1, "Operation not permitted", str(path))
            real(path, text, **kw)
        self.patch(cli, "_atomic_write_text", readonly)
        self.assertEqual([r["id"] for r in cli._refresh_projects_records(require_fresh=True)], [PID])

    def test_a_failed_project_list_is_an_error_when_the_caller_needs_it(self):
        self.patch(cli, "get_session", lambda **kw: mock.Mock(get=lambda *a, **k: mock.Mock(status_code=500)))
        with self.assertRaises(RuntimeError):
            cli._refresh_projects_records()
        self.index(self.REC)
        self.patch(cli, "get_session", lambda **kw: mock.Mock(
            get=mock.Mock(side_effect=requests.exceptions.ConnectionError("x"))))
        with self.assertRaises(cli.NetworkUnavailable):
            cli._refresh_projects_records(require_fresh=True)


class SyncPins(Env):
    def test_wait_that_gives_up_exits_1(self):
        folder = self.project()
        self.patch(cli, "SYNC_WAIT_MAX_SECONDS", 0)

        def refresh(pid, f, force=False, report=None, only=None):
            report["protected"] = ["main.tex"]
            return "protected"
        self.patch(cli, "refresh_project", refresh)
        self.local(folder / "main.tex", "x", 0)
        with self.assertRaises(SystemExit) as cm:
            cli.cmd_sync(["--wait", str(folder)])
        self.assertEqual(cm.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
