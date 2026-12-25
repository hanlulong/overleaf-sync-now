"""Installed-browser cookie extraction stays out of the hook (0.5.0).

On macOS, browser_cookie3 asks the Keychain for every Chromium browser's
"Safe Storage" key, which can open a password dialog per browser.
Pins:
  * the PreToolUse hook never reads the installed browsers (only the cached
    cookie);
  * other automatic callers (sync) try them, then back off for an hour;
  * setup / status / doctor always try them;
  * each browser is read once (no second all-browsers `load()`).

Run with: python -m unittest discover tests
"""
import io
import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _env  # noqa: E402,F401

from overleaf_sync_now import cli  # noqa: E402

PID = "b" * 24


class _Env(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = pathlib.Path(self._tmp.name).resolve()
        self.data = self.base / "data"
        self.data.mkdir()
        self._orig = {name: getattr(cli, name) for name in (
            "CACHE_DIR", "CACHE_FILE", "STATE_FILE", "VERSIONS_FILE", "INDEX_FILE",
            "WEB_REMOVED_FILE", "_VALIDATION_FILE", "_browser_cookie_candidates",
        )}
        cli.CACHE_DIR = self.data
        cli.CACHE_FILE = self.data / "cookies.json"
        cli.STATE_FILE = self.data / "state.json"
        cli.VERSIONS_FILE = self.data / "versions.json"
        cli.INDEX_FILE = self.data / "projects.json"
        cli.WEB_REMOVED_FILE = self.data / "web-removed.json"
        cli._VALIDATION_FILE = self.data / ".validated-at"
        self.calls = []
        cli._browser_cookie_candidates = lambda: self.calls.append("browsers") or []
        self._streams = (sys.stdin, sys.stdout, sys.stderr)
        sys.stdout = io.StringIO()
        sys.stderr = io.StringIO()

    def tearDown(self):
        sys.stdin, sys.stdout, sys.stderr = self._streams
        for k, v in self._orig.items():
            setattr(cli, k, v)
        self._tmp.cleanup()


class HookPathTests(_Env):
    def test_hook_never_runs_browser_extractors(self):
        folder = self.base / "Dropbox" / "Apps" / "Overleaf" / "Paper"
        folder.mkdir(parents=True)
        (folder / cli.PROJECT_MARKER).write_text(json.dumps({"project_id": PID}))
        (folder / "main.tex").write_text("x")
        for tool in ("Read", "Edit"):
            cli.STATE_FILE.write_text(json.dumps({}))
            sys.stdin = io.StringIO(json.dumps(
                {"tool_name": tool, "tool_input": {"file_path": str(folder / "main.tex")}}))
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_hook([])
            self.assertEqual(cm.exception.code or 0, 2 if tool == "Edit" else 0)
        self.assertEqual(self.calls, [])
        self.assertTrue(cli._BROWSER_EXTRACTION["allowed"], "flag restored after the hook")

    def test_sync_path_tries_browsers_then_backs_off(self):
        with self.assertRaises(cli.AuthExpired):
            cli.get_session()
        self.assertEqual(self.calls, ["browsers"])
        self.calls.clear()
        with self.assertRaises(cli.AuthExpired):
            cli.get_session()
        self.assertEqual(self.calls, [], "cooldown after a failed chain")

    def test_setup_always_tries_browsers(self):
        cli._mark_browser_extraction_failed()
        cli.cmd_setup([], force_noninteractive=True)
        self.assertEqual(self.calls, ["browsers"])


class OnePassPerBrowserTests(unittest.TestCase):
    def test_browser_cookie3_is_not_asked_twice(self):
        calls = []

        def make(name):
            def fn(domain_name=""):
                calls.append(name)
                raise RuntimeError("no cookies")
            return fn

        fake = types.ModuleType("browser_cookie3")
        for name in (*cli.ALL_COOKIE_FNS, "load"):
            setattr(fake, name, make(name))
        with mock.patch.dict(sys.modules, {"browser_cookie3": fake}):
            self.assertEqual(list(cli._browser_cookie_candidates()), [])
        self.assertNotIn("load", calls)
        self.assertEqual(len(calls), len(set(calls)))
        self.assertIn("safari", calls)

    def test_only_cookies_of_overleaf_itself_are_taken(self):
        def cookie(domain, value):
            return types.SimpleNamespace(name=cli.SESSION_COOKIE, value=value, domain=domain)
        jar = [cookie(".overleaf.com", "mine")] + [
            cookie(d, "other") for d in ("overleaf.com.example.org", ".overleaf.com.example.org", "notoverleaf.com")]
        reader = types.SimpleNamespace(firefox=lambda domain_name: jar)
        for domain in (".overleaf.com", "overleaf.com", "www.overleaf.com"):
            jar[0].domain = domain
            self.assertEqual(cli._read_browser_cookies(reader, "firefox"), {cli.SESSION_COOKIE: "mine"})
        self.assertEqual(cli._read_browser_cookies(types.SimpleNamespace(firefox=lambda domain_name: jar[1:]),
                                                   "firefox"), {})

    def test_the_tests_cannot_reach_the_installed_browsers(self):
        self.assertIsNone(cli._import_browser_cookie3())


class LoginBrowserChoiceTests(unittest.TestCase):
    """`login` uses the installed Chrome or Edge and downloads Playwright's
    Chromium (about 300 MB) only when neither starts."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = pathlib.Path(self._tmp.name) / "data"
        self.launched, self.downloads, self.fail = [], [], set()
        test = self

        class Page:
            url = "https://www.overleaf.com/project"

            def goto(self, url):
                pass

        class Ctx:
            pages = [Page()]

            def clear_cookies(self, **kw):
                pass

            def cookies(self, url):
                return [{"name": cli.SESSION_COOKIE, "value": "v", "domain": ".overleaf.com"}]

            def close(self):
                pass

        class Chromium:
            def launch_persistent_context(self, **kw):
                test.launched.append(kw.get("channel"))
                if kw.get("channel") in test.fail:
                    raise RuntimeError("not installed")
                return Ctx()

        class PW:
            chromium = Chromium()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        self._orig = {name: getattr(cli, name) for name in (
            "CACHE_DIR", "CACHE_FILE", "_import_sync_playwright", "_ensure_playwright_browser",
            "_check_cookies", "_save_cache",
        )}
        cli.CACHE_DIR = self.data
        cli.CACHE_FILE = self.data / "cookies.json"
        cli._import_sync_playwright = lambda: (PW, "patchright")
        cli._ensure_playwright_browser = lambda kind: self.downloads.append(1)
        cli._check_cookies = lambda c, use_cache=True: (("ok", None) if c else ("missing", None))
        cli._save_cache = lambda c: None
        self._streams = (sys.stdin, sys.stdout, sys.stderr)
        tty = io.StringIO()
        tty.isatty = lambda: True
        sys.stdin, sys.stdout, sys.stderr = tty, io.StringIO(), io.StringIO()

    def tearDown(self):
        sys.stdin, sys.stdout, sys.stderr = self._streams
        for k, v in self._orig.items():
            setattr(cli, k, v)
        self._tmp.cleanup()

    def test_installed_chrome_means_no_download(self):
        cli.cmd_login([])
        self.assertEqual(self.launched, ["chrome"])
        self.assertEqual(self.downloads, [])

    def test_download_only_when_chrome_and_edge_fail(self):
        self.fail = {"chrome", "msedge"}
        cli.cmd_login([])
        self.assertEqual(self.launched, ["chrome", "msedge", None])
        self.assertEqual(self.downloads, [1])


if __name__ == "__main__":
    unittest.main()
