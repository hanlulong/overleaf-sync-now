"""Sessions, `login`, `save-cookie`, `doctor` and the files they write.

Pins:
  * a "validated a minute ago" stamp counts only for the cookie that earned it;
  * the cookie check retries a 502/503/504 once and nothing else;
  * every installed browser's cookie is checked before the next browser is read,
    and doctor looks at the same browsers;
  * no browser is started to look for a session, only by `login`;
  * `login --force` waits for a new login, and another account drops the cached
    project list;
  * a pasted value that cannot be a cookie is refused without being repeated;
  * files in the data dir are never readable by others, not even for a moment.

Run with: python -m unittest discover tests
"""
import contextlib
import io
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _env  # noqa: E402,F401
import requests  # noqa: E402
import urllib3  # noqa: E402
from overleaf_sync_now import cli  # noqa: E402

PID = "a" * 24
GOOD, ANON, OTHER = "s%3Agood.sig", "s%3Aanonymous.sig", "s%3Aother.sig"
ACCOUNT_1, ACCOUNT_2 = "1" * 24, "2" * 24
REAL_GET = requests.Session.get


def session(value):
    return {cli.SESSION_COOKIE: value}


class Env(unittest.TestCase):
    """Every data-dir path in a temp dir, and a fake overleaf.com that accepts
    the session cookies in `self.valid` ({value: account id})."""
    FILES = {"CACHE_FILE": "cookies.json", "STATE_FILE": "state.json", "VERSIONS_FILE": "versions.json",
             "INDEX_FILE": "projects.json", "WEB_REMOVED_FILE": "web-removed.json",
             "_VALIDATION_FILE": ".validated-at"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = pathlib.Path(tmp.name).resolve()
        self.data = self.base / "data"
        self.patch(cli, "CACHE_DIR", self.data)
        for attr, name in self.FILES.items():
            self.patch(cli, attr, self.data / name)
        self.patch(cli, "_print_install_health", lambda indent="": None)
        self.valid = {GOOD: ACCOUNT_1}
        self.asked = []          # session values sent to overleaf.com/project
        self.net_error = None    # raised instead of an answer
        test = self

        def get(s, url, **kw):
            if test.net_error is not None:
                raise test.net_error
            value = s.cookies.get(cli.SESSION_COOKIE)
            test.asked.append(value)
            r = requests.Response()
            r.status_code = 200 if value in test.valid else 302
            r._content = f'<meta name="ol-user_id" content="{test.valid.get(value)}">'.encode()
            return r
        self.patch(requests.Session, "get", get)

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def run_cmd(self, fn, args=(), stdin=None, tty=False):
        """(exit code, everything printed)"""
        out = io.StringIO()
        stream = io.TextIOWrapper(io.BytesIO(stdin), encoding="utf-8") if isinstance(stdin, bytes) \
            else io.StringIO(stdin or "")
        stream.isatty = lambda: tty
        code = 0
        with mock.patch.object(sys, "stdin", stream), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                fn(list(args))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue()

    def browsers(self, holding):
        """Install a fake browser_cookie3 whose browsers hold `holding`
        ({browser: session value}); returns the list of browsers read."""
        read = []
        fake = types.ModuleType("browser_cookie3")

        def reader(name):
            def fn(domain_name="", cookie_file=None):
                read.append((name, cookie_file) if cookie_file else name)
                if name not in holding:
                    raise RuntimeError(f"no {name} here")
                return [types.SimpleNamespace(name=cli.SESSION_COOKIE, value=holding[name],
                                              domain=".overleaf.com")]
            return fn
        for name in cli.ALL_COOKIE_FNS:
            setattr(fake, name, reader(name))
        p = mock.patch.dict(sys.modules, {"browser_cookie3": fake})
        p.start()
        self.addCleanup(p.stop)
        return read


class ValidationStampTests(Env):
    def test_the_stamp_counts_only_for_the_cookie_that_earned_it(self):
        cli._save_cache(session(GOOD))
        self.assertEqual(cli._check_cookies(session(GOOD))[0], "ok")
        self.assertEqual(self.asked, [], "validated just now: no request")
        self.assertEqual(cli._check_cookies(session(ANON))[0], "rejected")
        self.assertEqual(self.asked, [ANON])

    def test_a_refused_cookie_loses_its_stamp(self):
        cli._save_cache(session(GOOD))
        self.valid.clear()  # the user ended all sessions
        self.assertEqual(cli._check_cookies(session(GOOD), use_cache=False)[0], "rejected")
        self.assertEqual(cli._check_cookies(session(GOOD))[0], "rejected")

    def test_a_refused_candidate_does_not_touch_another_cookies_stamp(self):
        cli._save_cache(session(GOOD))
        cli._check_cookies(session(ANON), use_cache=False)
        self.asked.clear()
        self.assertEqual(cli._check_cookies(session(GOOD))[0], "ok")
        self.assertEqual(self.asked, [])

    def test_a_stamp_without_a_cookie_or_from_the_future_is_not_trusted(self):
        self.data.mkdir()
        for stamp in (str(time.time()), f"{time.time() + 3600} {cli._cookie_tag(session(ANON))}", "x y", ""):
            cli._VALIDATION_FILE.write_text(stamp)
            self.assertEqual(cli._check_cookies(session(ANON))[0], "rejected", stamp)

    def test_the_stamp_does_not_hold_the_cookie(self):
        cli._save_cache(session(GOOD))
        self.assertNotIn(GOOD, cli._VALIDATION_FILE.read_text())

    def test_setup_does_not_take_a_logged_out_visit_for_a_login(self):
        cli._save_cache(session(GOOD))
        cli.CACHE_FILE.unlink()
        self.browsers({"chrome": ANON})
        _, out = self.run_cmd(lambda a: cli.cmd_setup(a, force_noninteractive=True))
        self.assertIn("AUTO-DETECT FAILED", out)
        self.assertFalse(cli.CACHE_FILE.exists())

    def test_a_browser_back_off_from_the_future_is_not_in_force(self):
        self.data.mkdir()
        cli._browser_cooldown_file().write_text(str(time.time() + 3600))
        self.assertFalse(cli._browser_extraction_in_cooldown())
        cli._mark_browser_extraction_failed()
        self.assertTrue(cli._browser_extraction_in_cooldown())


class CookieCheckRetryTests(Env):
    def retry_of(self, call):
        """The urllib3 Retry that `call` mounted on its session."""
        seen = []

        def get(s, url, **kw):
            seen.append(s.get_adapter(url).max_retries)
            r = requests.Response()
            r.status_code = 200
            return r
        self.patch(requests.Session, "get", get)
        call()
        return seen[0]

    def attempts(self, retry, **what):
        """How many requests `retry` allows when each one ends in `what`."""
        n = 1
        while True:
            try:
                retry = retry.increment("GET", "/project", **what)
            except urllib3.exceptions.HTTPError:
                return n
            n += 1

    def test_one_retry_for_a_momentary_5xx_and_none_when_nothing_answers(self):
        retry = self.retry_of(lambda: cli._check_cookies(session(GOOD)))
        for status in (502, 503, 504):
            self.assertTrue(retry.is_retry("GET", status))
            self.assertEqual(self.attempts(retry, response=urllib3.HTTPResponse(status=status)), 2)
        # Offline, each hook call would wait for these.
        refused = urllib3.exceptions.ConnectTimeoutError("no route")
        stalled = urllib3.exceptions.ReadTimeoutError(None, "/project", "stalled")
        self.assertEqual(self.attempts(retry, error=refused), 1)
        self.assertEqual(self.attempts(retry, error=stalled), 1)

    def test_a_retry_after_header_never_makes_urllib3_sleep(self):
        check = self.retry_of(lambda: cli._check_cookies(session(GOOD)))
        s = requests.Session()
        cli._mount_retries(s)
        for retry in (check, s.get_adapter("https://www.overleaf.com").max_retries):
            self.assertFalse(retry.respect_retry_after_header)
            self.assertFalse(retry.is_retry("GET", 429, has_retry_after=True))
            self.assertFalse(retry.raise_on_status)

    def test_the_other_requests_keep_their_retries(self):
        s = requests.Session()
        cli._mount_retries(s)
        retry = s.get_adapter("https://www.overleaf.com").max_retries
        self.assertEqual((retry.total, retry.connect, retry.read), (3, 3, 2))

    def test_old_urllib3_without_allowed_methods(self):
        class OldRetry(urllib3.util.retry.Retry):
            def __init__(self, method_whitelist=None, **kw):
                if "allowed_methods" in kw:
                    raise TypeError("unexpected keyword argument 'allowed_methods'")
                super().__init__(allowed_methods=method_whitelist, **kw)

        s = requests.Session()
        with mock.patch("urllib3.util.retry.Retry", OldRetry):
            cli._mount_retries(s, total=1, connect=0, read=0)
        retry = s.get_adapter("https://www.overleaf.com").max_retries
        self.assertIsInstance(retry, OldRetry)
        self.assertEqual((retry.total, retry.connect, retry.read), (1, 0, 0))
        self.assertFalse(retry.respect_retry_after_header)


class UnsendableCookieTests(Env):
    def test_only_a_network_failure_is_unreachable(self):
        for error in (requests.exceptions.ConnectionError("reset"),
                      OSError("Could not find a suitable TLS CA certificate bundle"),
                      urllib3.exceptions.LocationParseError("bad proxy")):
            self.net_error = error
            self.assertEqual(cli._check_cookies(session(GOOD))[0], "unreachable", error)
        # What http.client raises for a value with a line break; it quotes it.
        bad = GOOD + "\nmore"
        self.net_error = ValueError(f"Invalid header value {bad.encode()!r}")
        self.assertEqual(cli._check_cookies(session(bad)), ("rejected", None))

    def test_a_proxy_setting_that_cannot_be_sent_is_not_a_bad_login(self):
        # "Rejected" would block every write and send the user to a `login`
        # that cannot help. The real requests refuses this before connecting.
        self.patch(requests.Session, "get", REAL_GET)
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://\u7528\u6237:x@127.0.0.1:9", "NO_PROXY": ""}):
            state, exc = cli._check_cookies(session(GOOD))
        self.assertEqual(state, "unreachable")
        self.assertNotIn(GOOD, str(exc))

    def test_a_cookie_file_of_another_shape_is_no_session(self):
        # The hook would report a crash here as an internal error, not as a missing login.
        self.browsers({})
        self.data.mkdir()
        for content in (["overleaf_session2"], "overleaf_session2", 5, None, {cli.SESSION_COOKIE: 5},
                        {cli.SESSION_COOKIE: None}, {cli.SESSION_COOKIE: [GOOD]}):
            cli.CACHE_FILE.write_text(json.dumps(content))
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(cli.AuthExpired, msg=content):
                cli.get_session()
        cli.CACHE_FILE.write_text(json.dumps({**session(GOOD), "other": 5}))
        self.assertEqual(cli._load_cache(), session(GOOD))

    BAD = (f"{GOOD}\nsecond line", f"overleaf_session2\t{GOOD}\t.overleaf.com", f"{GOOD} trailing words",
           f"\u201c{GOOD}\u201d", f"{GOOD}\x01", f"overleaf_session2={GOOD}; other=1", "\u00e9" + GOOD)

    def refused(self, code, out, value):
        self.assertEqual(code, 1, repr(value))
        self.assertIn("Copy only the Value cell", out)
        self.assertNotIn("good.sig", out)
        self.assertNotIn("could not reach", out.lower())
        self.assertEqual(self.asked, [], "refused before any request")
        self.assertFalse(cli.CACHE_FILE.exists())

    def test_save_cookie_refuses_it_from_stdin_prompt_and_argument(self):
        for value in self.BAD:
            self.refused(*self.run_cmd(cli.cmd_save_cookie, ["-"], stdin=value + "\n"), value)
            self.refused(*self.run_cmd(cli.cmd_save_cookie, [value]), value)
            with mock.patch("getpass.getpass", lambda prompt, _v=value: _v):
                self.refused(*self.run_cmd(cli.cmd_save_cookie, tty=True), value)

    def test_save_cookie_refuses_bytes_that_are_not_text(self):
        # Curly quotes from a Windows-1252 clipboard, or UTF-16 from PowerShell.
        for piped in (b"\x93" + GOOD.encode() + b"\x94\n", (GOOD + "\r\n").encode("utf-16")):
            self.refused(*self.run_cmd(cli.cmd_save_cookie, ["-"], stdin=piped), piped)

    def test_the_setup_prompt_refuses_it_and_takes_a_good_one(self):
        with mock.patch.dict(sys.modules, {"browser_cookie3": None}):
            for value in self.BAD:
                with mock.patch("getpass.getpass", lambda prompt, _v=value: _v):
                    self.refused(*self.run_cmd(cli.cmd_setup, tty=True), value)
            with mock.patch("getpass.getpass", lambda prompt: f'  "{GOOD}"  '):
                code, out = self.run_cmd(cli.cmd_setup, tty=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(cli.CACHE_FILE.read_text()), session(GOOD))

    def test_a_clean_value_is_still_checked_and_saved(self):
        for pasted in (GOOD, f"  {GOOD}\n", f"'{GOOD}'", f"overleaf_session2={GOOD}"):
            self.asked.clear()
            code, out = self.run_cmd(cli.cmd_save_cookie, ["-"], stdin=pasted)
            self.assertEqual((code, self.asked), (0, [GOOD]), out)
            self.assertEqual(json.loads(cli.CACHE_FILE.read_text()), session(GOOD))


class BrowserChainTests(Env):
    def test_a_logged_out_browser_does_not_hide_a_login_in_the_next(self):
        read = self.browsers({"chrome": ANON, "firefox": GOOD, "safari": GOOD})
        found, source = cli._resolve_cookies_with_source(browsers=True)
        self.assertEqual(found, session(GOOD))
        self.assertIn("firefox", source)
        self.assertEqual(self.asked, [ANON, GOOD])
        self.assertEqual(json.loads(cli.CACHE_FILE.read_text()), session(GOOD))
        # Each read can ask for the keychain password: none after the hit.
        self.assertEqual(read[-1], "firefox")

    def test_unreachable_stops_the_walk(self):
        read = self.browsers({"chrome": GOOD, "firefox": GOOD})
        self.net_error = requests.exceptions.ConnectionError("offline")
        with self.assertRaises(cli.NetworkUnavailable):
            cli._resolve_cookies_with_source(browsers=True)
        self.assertEqual(read, ["chrome"])

    def test_a_dead_session_starts_no_browser(self):
        profile = self.data / "browser-profile" / "Default" / "Network"
        profile.mkdir(parents=True)
        (profile / "Cookies").write_text("")
        self.browsers({})
        starts = []
        self.patch(cli, "_import_sync_playwright", lambda: starts.append(1) or (None, None))
        cli.CACHE_FILE.write_text(json.dumps(session(ANON)))
        for _ in range(2):
            with self.assertRaises(cli.AuthExpired):
                cli.get_session()
        self.assertEqual(starts, [])
        self.assertEqual(self.asked, [ANON, ANON])  # one request for each call

    def test_status_reads_each_browser_once(self):
        folder = self.base / "Dropbox" / "Apps" / "Overleaf" / "Paper"
        folder.mkdir(parents=True)
        real = requests.Session.get

        def get(s, url, **kw):
            r = real(s, url, **kw)
            r._content += f'<a href="/project/{PID}">Paper</a>'.encode()
            return r
        self.patch(requests.Session, "get", get)
        read = self.browsers({})
        _, out = self.run_cmd(cli.cmd_status, [str(folder)])
        self.assertIn("Cookie auth: INVALID", out)
        self.assertIn("Project: unknown until the user logs in", out)
        self.assertEqual(sorted(read), sorted(cli.ALL_COOKIE_FNS))
        # A login in a browser still serves the project lookup.
        read = self.browsers({"edge": GOOD})
        _, out = self.run_cmd(cli.cmd_status, [str(folder)])
        self.assertIn("Cookie auth: OK", out)
        self.assertIn(f"Project:   {PID}", out)
        self.assertEqual(read, ["chrome", "edge"])

    def test_macos_cookie_files_in_the_new_place(self):
        support = self.base / "Library" / "Application Support"

        def cookie_file(*parts):
            path = support.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")
            return str(path)
        chrome = cookie_file("Google", "Chrome", "Default", "Network", "Cookies")
        cookie_file("Google", "Chrome", "Profile 1", "Cookies")          # not migrated yet
        cookie_file("Microsoft Edge", "Default", "Cookies")              # old place: the library finds it
        cookie_file("Microsoft Edge", "Profile 1", "Network", "Cookies")
        brave = cookie_file("BraveSoftware", "Brave-Browser", "Profile 2", "Network", "Cookies")
        read = self.browsers({})
        self.patch(sys, "platform", "darwin")
        with mock.patch.dict(os.environ, {"HOME": str(self.base), "USERPROFILE": str(self.base)}):
            list(cli._browser_cookie_candidates())
            self.assertEqual(read[:3], [("chrome", chrome), "edge", ("brave", brave)])
            self.assertEqual([r for r in read[3:] if isinstance(r, tuple)], [])
            read.clear()
            self.patch(sys, "platform", "linux")
            list(cli._browser_cookie_candidates())
            self.assertEqual([r for r in read if isinstance(r, tuple)], [])


class Context:
    """The part of a Playwright browser context that `login` uses. overleaf.com
    gives it an anonymous session at once and `later` after two polls."""

    def __init__(self, stored, later, clear_works=True):
        self.stored = dict(stored)  # {(domain, name): value}
        self.later, self.clear_works = later, clear_works
        self.polls = 0
        self.pages = [self]
        self.url = ""
        self.closed = False

    def clear_cookies(self, domain=None):
        if not self.clear_works:
            raise RuntimeError("cannot clear")
        self.stored = {k: v for k, v in self.stored.items() if not domain.search(k[0])}

    def goto(self, url):
        self.url = url
        self.stored.setdefault((".overleaf.com", cli.SESSION_COOKIE), ANON)

    def cookies(self, url):
        if self.url:
            self.polls += 1
            if self.polls > 2 and self.later:
                self.stored[(".overleaf.com", cli.SESSION_COOKIE)] = self.later
        return [{"domain": d, "name": n, "value": v} for (d, n), v in self.stored.items()]

    def close(self):
        self.closed = True


class LoginTests(Env):
    def login(self, ctx, *args):
        opened = []

        class Playwright:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
            chromium = types.SimpleNamespace(
                launch_persistent_context=lambda **kw: opened.append(kw) or ctx)

        now = [time.time()]
        clock = types.SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic, strftime=time.strftime,
                                      sleep=lambda s: now.__setitem__(0, now[0] + s))
        with mock.patch.object(cli, "time", clock), \
                mock.patch.object(cli, "_import_sync_playwright", lambda: (Playwright, "patchright")):
            code, out = self.run_cmd(cli.cmd_login, args, tty=True)
        self.assertTrue(all(kw["headless"] is False for kw in opened))
        return code, out, len(opened)

    def saved(self):
        return json.loads(cli.CACHE_FILE.read_text())[cli.SESSION_COOKIE]

    def test_a_logged_out_page_is_not_a_login(self):
        # Within a minute of a successful check, with cookies.json deleted.
        cli._save_cache(session(GOOD))
        cli.CACHE_FILE.unlink()
        self.valid[OTHER] = ACCOUNT_2
        ctx = Context({}, later=OTHER)
        code, out, _ = self.login(ctx)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.saved(), OTHER)
        self.assertTrue(ctx.closed)

    def test_a_browser_that_cannot_open_overleaf_is_explained(self):
        self.valid = {}
        ctx = Context({}, None)
        ctx.goto = mock.Mock(side_effect=RuntimeError("Page.goto: net::ERR_INTERNET_DISCONNECTED\nCall log:"))
        code, out, _ = self.login(ctx)
        self.assertEqual((code, ctx.closed), (1, True))
        self.assertIn("could not open overleaf.com (Page.goto: net::ERR_INTERNET_DISCONNECTED)", out)

    def test_already_logged_in_names_force(self):
        cli._save_cache(session(GOOD))
        code, out, opened = self.login(Context({}, None))
        self.assertEqual((code, opened), (0, 0))
        self.assertIn("overleaf-sync-now login --force", out)
        self.assertNotIn("delete", out)

    def test_a_session_ended_a_moment_ago_opens_the_browser(self):
        cli._save_cache(session(GOOD))
        self.valid = {OTHER: ACCOUNT_1}
        code, out, opened = self.login(Context({}, later=OTHER))
        self.assertEqual((code, opened, self.saved()), (0, 1, OTHER), out)

    def test_force_replaces_a_working_session(self):
        cli._save_cache(session(GOOD))
        self.valid[OTHER] = ACCOUNT_2
        ctx = Context({(".overleaf.com", cli.SESSION_COOKIE): GOOD, ("www.overleaf.com", "x"): "1",
                       (".google.com", "SID"): "keep"}, later=OTHER)
        code, out, opened = self.login(ctx, "--force")
        self.assertEqual((code, opened, self.saved()), (0, 1, OTHER), out)
        self.assertIn((".google.com", "SID"), ctx.stored)
        self.assertNotIn(("www.overleaf.com", "x"), ctx.stored)

    def test_force_never_reports_the_old_login_as_new(self):
        cli._save_cache(session(GOOD))
        self.valid["s%3Aprofile.sig"] = ACCOUNT_1  # an older login, still in the profile
        ctx = Context({(".overleaf.com", cli.SESSION_COOKIE): "s%3Aprofile.sig"}, later=None, clear_works=False)
        code, out, _ = self.login(ctx, "--force")
        self.assertEqual(code, 1)
        self.assertNotIn("Logged in", out)
        self.assertIn("earlier login is unchanged", out)
        self.assertEqual(self.saved(), GOOD)

    def test_force_is_an_accepted_option(self):
        self.assertEqual(cli.ALLOWED_FLAGS["login"], {"--force"})

    def test_texts_name_the_five_day_limit(self):
        _, no_tty = self.run_cmd(cli.cmd_login)
        _, out, _ = self.login(Context({}, later=GOOD))
        for text in (no_tty, out, cli.__doc__):
            text = " ".join(text.split())
            self.assertIn("5 days", text)
            self.assertNotIn("weeks", text)

    def test_another_account_drops_the_cached_project_list(self):
        cli._check_cookies(session(GOOD))
        cli.INDEX_FILE.write_text("{}")
        cli._check_cookies(session(GOOD), use_cache=False)
        self.assertTrue(cli.INDEX_FILE.exists(), "same account: keep the list")
        self.valid[OTHER] = ACCOUNT_2
        code, out, _ = self.login(Context({}, later=OTHER), "--force")
        self.assertEqual(code, 0, out)
        self.assertFalse(cli.INDEX_FILE.exists(), "it lists the old account's projects")
        self.assertEqual(cli._own_account_ids(), {ACCOUNT_2})

    def test_a_project_list_that_is_in_use_is_dropped_at_the_next_check(self):
        # Windows cannot delete a file that another hook has open.
        self.valid[OTHER] = ACCOUNT_2
        cli._check_cookies(session(GOOD))
        cli.INDEX_FILE.write_text("{}")
        with mock.patch.object(pathlib.Path, "unlink", side_effect=PermissionError("in use")):
            self.assertEqual(cli._check_cookies(session(OTHER))[0], "ok")
        cli._check_cookies(session(OTHER), use_cache=False)
        self.assertFalse(cli.INDEX_FILE.exists())
        self.assertEqual(cli._own_account_ids(), {ACCOUNT_2})


class DoctorTests(Env):
    def folder(self, name="Paper"):
        folder = self.base / "Dropbox" / "Apps" / "Overleaf" / name
        folder.mkdir(parents=True)
        return folder

    def index(self, *names):
        cli._atomic_write_text(cli.INDEX_FILE, json.dumps({
            "version": cli.INDEX_FORMAT_VERSION, "ts": time.time(),
            "projects": [{"id": f"{i:024x}", "name": n, "trashed": False, "archived": False}
                         for i, n in enumerate(names)]}))

    def test_doctor_reads_the_browsers_that_setup_reads(self):
        read = self.browsers({"chrome": ANON, "arc": GOOD})
        _, out = self.run_cmd(cli.cmd_doctor, [str(self.base)])
        self.assertEqual(read, list(cli.ALL_COOKIE_FNS))
        self.assertIn("WOULD SUCCEED via your arc login", out)
        self.assertEqual(json.loads(cli.CACHE_FILE.read_text()), session(GOOD), "it says 'now saved'")
        self.assertIn("not under any Overleaf project", out)

    def test_doctor_without_a_browser_reader_points_to_login(self):
        with mock.patch.dict(sys.modules, {"browser_cookie3": None}):
            for version, why in (((3, 15, 0), "Python 3.15"), ((3, 12, 1), "reinstall the tool")):
                with mock.patch.object(sys, "version_info", version):
                    _, out = self.run_cmd(cli.cmd_doctor, [str(self.base)])
                self.assertIn(why, out)
                self.assertIn("`overleaf-sync-now login` does not need it", out)
                self.assertNotIn("pip install", out)

    def test_doctor_says_why_a_folder_has_no_project(self):
        self.browsers({})
        cli._save_cache(session(GOOD))
        self.patch(cli, "_refresh_projects_records", lambda **kw: cli._load_cached_projects_records())
        self.patch(cli, "fetch_updates", mock.Mock(side_effect=AssertionError("no project to probe")))
        folder = self.folder()
        self.index("Something else")
        _, out = self.run_cmd(cli.cmd_doctor, [str(folder)])
        self.assertIn("no active Overleaf project is named", out)
        self.index("Paper", "Paper")
        _, out = self.run_cmd(cli.cmd_doctor, [str(folder)])
        self.assertIn("2 Overleaf projects are named", out)
        self.assertNotIn("not under any Overleaf project", out)
        (folder / cli.IGNORE_MARKER).write_text("")
        _, out = self.run_cmd(cli.cmd_doctor, [str(folder)])
        self.assertIn("opted out", out)

    def test_doctor_shows_the_error_of_a_failed_lookup(self):
        self.browsers({})
        cli._save_cache(session(GOOD))
        self.patch(cli, "resolve_project", mock.Mock(side_effect=OSError("stale file handle")))
        _, out = self.run_cmd(cli.cmd_doctor, [str(self.base)])
        self.assertIn("the lookup failed (OSError: stale file handle)", out)
        self.assertNotIn("link <project_id>", out)

    def test_doctor_probes_without_writing_a_marker(self):
        self.browsers({})
        cli._save_cache(session(GOOD))
        self.index("Paper")
        self.patch(cli, "fetch_updates", lambda pid: {"updates": [{"toV": 7, "pathnames": []}]})
        folder = self.folder()
        _, out = self.run_cmd(cli.cmd_doctor, [str(folder)])
        self.assertIn("Latest Overleaf toV: 7", out)
        self.assertEqual(list(folder.iterdir()), [])

    def test_the_recovery_text_uses_the_quick_status(self):
        # A full `status` reads the installed browsers (keychain dialogs).
        self.assertIn("overleaf-sync-now status --quick`", cli._AUTH_RECOVERY)

    def test_setup_announces_no_keychain_dialog_when_it_cannot_read_browsers(self):
        self.patch(sys, "platform", "darwin")
        with mock.patch.dict(sys.modules, {"browser_cookie3": None}):
            _, out = self.run_cmd(lambda a: cli.cmd_setup(a, force_noninteractive=True))
        self.assertNotIn("keychain", out)
        self.browsers({})
        _, out = self.run_cmd(lambda a: cli.cmd_setup(a, force_noninteractive=True))
        self.assertIn("keychain", out)


class DataDirTests(Env):
    def test_tilde_and_relative_values_do_not_depend_on_the_current_folder(self):
        home, absolute = self.base / "home", self.base / "elsewhere"
        for value, expected in (("~/.acct2", home / ".acct2"), ("sub/acct2", home / "sub" / "acct2"),
                                (str(absolute), absolute)):
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home),
                                              "OVERLEAF_SYNC_DATA_DIR": value}):
                self.assertEqual(cli._data_dir(), expected)

    @unittest.skipIf(os.name != "posix", "POSIX file modes")
    def test_files_are_private_before_anything_is_written(self):
        # chmod fails, so only the mode at creation counts: another local user
        # could read the file in the moment before a later chmod.
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        with mock.patch.object(os, "chmod", mock.Mock(side_effect=OSError("not permitted"))):
            cli._atomic_write_text(cli.CACHE_FILE, "{}")
            copy = cli._save_aside("conflicts", PID, "20260101-000000", "ch/main.tex", b"x")
        self.assertEqual(self.data.stat().st_mode & 0o777, 0o700)
        for path in (cli.CACHE_FILE, copy):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)

    def test_every_file_in_the_data_dir_is_documented(self):
        source = pathlib.Path(cli.__file__).read_text(encoding="utf-8")
        names = set(re.findall(r'CACHE_DIR\)? / "([^"]+)"', source))
        self.assertLessEqual({"state.json", "held.json", "locks", "backups", ".validated-at"}, names)
        text = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
        self.assertEqual([n for n in sorted(names) if not re.search(f"[`/]{re.escape(n)}[`/]", text)], [])

    @unittest.skipIf(os.name != "posix", "POSIX file modes")
    def test_a_lock_is_private_too_and_may_be_the_first_file(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        with cli._file_lock("json", 1) as state:
            self.assertEqual(state, "held")
        lock = self.data / "locks" / "json.lock"
        self.assertEqual([p.stat().st_mode & 0o777 for p in (self.data, lock)], [0o700, 0o600])

    def test_windows_keeps_the_acl_of_the_parent_folder(self):
        # Python on Windows turns 0o700 into "administrators and the owner". A
        # folder made in an administrator terminal is owned by the
        # Administrators group, so the hook could not read cookies.json there.
        real, modes = pathlib.Path.mkdir, []

        def mkdir(path, mode=0o777, **kw):
            modes.append(mode)
            return real(path, mode, **kw)
        windows = types.SimpleNamespace(**{**vars(os), "name": "nt"})
        with mock.patch.object(pathlib.Path, "mkdir", mkdir), mock.patch.object(cli, "os", windows):
            cli._make_data_dir()
        self.assertTrue(self.data.is_dir())
        self.assertNotIn(0o700, modes)

    @unittest.skipIf(os.name != "posix", "POSIX file modes")
    def test_the_data_dir_is_closed_before_a_subfolder_is_made(self):
        self.data.mkdir(mode=0o755)
        os.chmod(self.data, 0o755)
        real, modes = cli._unique_tmp_path, []

        def spy(target):
            modes.append(self.data.stat().st_mode & 0o777)
            return real(target)
        with mock.patch.object(cli, "_unique_tmp_path", spy):
            cli._atomic_write_text(cli.CACHE_FILE, "{}")
            os.chmod(self.data, 0o755)
            cli._save_aside("backups", PID, "20260101-000000", "main.tex", b"x")
        self.assertEqual(modes, [0o700, 0o700])

    def test_a_planted_temp_file_is_not_written_through(self):
        self.data.mkdir()
        victim = self.base / "victim"
        victim.write_text("theirs")
        planted = self.data / "planted.tmp"

        def plant(target):
            planted.unlink(missing_ok=True)
            os.link(victim, planted)
            return planted
        with mock.patch.object(cli, "_unique_tmp_path", plant):
            with self.assertRaises(FileExistsError):
                cli._atomic_write_text(cli.CACHE_FILE, "secret")
            with self.assertRaises(FileExistsError):
                cli._save_aside("backups", PID, "20260101-000000", "main.tex", b"secret")
        self.assertEqual(victim.read_text(), "theirs")


class DependencyTests(unittest.TestCase):
    PYPROJECT = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

    def test_dependencies_install_without_a_compiler_on_python_3_15(self):
        required = self.PYPROJECT.split("\ndependencies = [", 1)[1].split("\n]", 1)[0]
        names = re.findall(r'^\s+"([a-z0-9-]+)', required, re.M)
        self.assertEqual(names, ["requests", "browser-cookie3", "patchright"])
        self.assertIn("\"browser-cookie3>=0.19; python_version < '3.15'\"", required)
        self.assertRegex(self.PYPROJECT, r'(?m)^playwright = \["playwright>=')

    @unittest.skipUnless((ROOT / ".github").is_dir(), "not in a source checkout")
    def test_ci_runs_every_python_the_package_names(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        named = re.findall(r'"Programming Language :: Python :: (3\.\d+)"', self.PYPROJECT)
        matrix = re.search(r"python-version: \[(.*)\]", ci).group(1)
        self.assertEqual(re.findall(r"'(3\.\d+)'", matrix), named)
        self.assertIn("--only-binary=:all:", ci)


if __name__ == "__main__":
    unittest.main()
