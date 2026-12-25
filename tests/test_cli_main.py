"""Argument handling in main(): per-subcommand -h/--help and unknown options.

Before 0.5.1 only argv[1] was checked for help and the subcommands dropped
every '--' token, so `uninstall --help` removed the hooks and
`sync --dry-run` did a real pull.

Run with: python -m unittest discover tests
"""
import contextlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _env  # noqa: E402,F401

from overleaf_sync_now import cli  # noqa: E402


class MainArgTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def sentinel(name):
            def run(args):
                self.calls.append((name, list(args)))
            return run

        self.sentinels = {name: sentinel(name) for name in cli.COMMANDS}

    def _main(self, *argv):
        """Run main() with argv; return (exit code or None, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        code = None
        with mock.patch.dict(cli.COMMANDS, self.sentinels), \
                mock.patch.object(sys, "argv", ["overleaf-sync-now", *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_help_flags_print_usage_and_run_nothing(self):
        for name in cli.COMMANDS:
            if name == "hook":
                continue
            for flag in ("--help", "-h"):
                with self.subTest(cmd=name, flag=flag):
                    self.calls.clear()
                    code, out, _ = self._main(name, flag)
                    self.assertEqual(code, 0)
                    self.assertEqual(self.calls, [])
                    self.assertIn(name, out)
                    self.assertIn("usage: overleaf-sync-now " + name, out)

    def test_help_after_other_args_still_wins(self):
        code, out, _ = self._main("uninstall", "--remove-markers", "some/dir", "--help")
        self.assertEqual(code, 0)
        self.assertEqual(self.calls, [])
        self.assertIn("--remove-markers", out)

    def test_unknown_options_exit_2_and_run_nothing(self):
        cases = [
            ("sync", "--dry-run"),
            ("sync", "--forse"),
            ("uninstall", "--remove-marker"),
            ("status", "--verbose"),
            ("sync", "--no-wait"),
            ("sync", "--legacy"),
            ("link", "abc", "-x"),
            ("sync", "-"),
            ("doctor", "--"),
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.calls.clear()
                code, out, err = self._main(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(self.calls, [])
                bad = [a for a in argv[1:] if a.startswith("-")][0]
                self.assertIn(f"unknown option {bad!r}", err)
                self.assertIn("usage: overleaf-sync-now " + argv[0], err)

    def test_known_options_dispatch_unchanged(self):
        cases = [
            ("status", "--quick"),
            ("sync", "--force", "--wait"),
            ("projects", "--refresh"),
            ("uninstall", "--remove-markers", "some/dir"),
            ("save-cookie", "-"),
            ("sync", "./-odd-name"),
            ("link", "a" * 24, "some/dir"),
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.calls.clear()
                code, _, _ = self._main(*argv)
                self.assertIsNone(code)
                self.assertEqual(self.calls, [(argv[0], list(argv[1:]))])

    def test_an_unquoted_path_with_a_space_runs_nothing(self):
        for argv in (("sync", "--force", "/x/Paper", "2/main.tex"), ("diff", "main.tex", "refs.bib"),
                     ("status", "--quick", "My", "Paper"), ("doctor", "My", "Paper"),
                     ("link", "a" * 24, "My", "Paper"), ("sync", "--force", "")):
            with self.subTest(argv=argv):
                self.calls.clear()
                code, _, err = self._main(*argv)
                self.assertEqual((code, self.calls), (2, []))
                self.assertIn("quotes", err)

    def test_text_that_the_console_lacks_is_printed_escaped(self):
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="cp1252")
        self.sentinels["diff"] = lambda args: print("x \u2264 y in \u8bba\u6587, caf\u00e9")
        with mock.patch.dict(cli.COMMANDS, self.sentinels), mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "argv", ["overleaf-sync-now", "diff"]):
            cli.main()
        out.flush()
        self.assertEqual(raw.getvalue().strip(), rb"x \u2264 y in \u8bba\u6587, caf" + b"\xe9")

    def test_the_hook_answers_in_utf_8_whatever_the_code_page_is(self):
        raw = io.BytesIO()
        err = io.TextIOWrapper(raw, encoding="cp1252")
        text = "caf\u00e9.tex in \u8bba\u6587"
        self.sentinels["hook"] = lambda args: print(text + " \udcff", file=sys.stderr)
        with mock.patch.dict(cli.COMMANDS, self.sentinels), mock.patch.object(sys, "stderr", err), \
                mock.patch.object(sys, "argv", ["overleaf-sync-now", "hook"]):
            cli.main()
        err.flush()
        self.assertEqual(raw.getvalue().decode("utf-8").strip(), text + r" \udcff")

    def test_failures_outside_a_command_end_without_a_traceback(self):
        for error, name, expected, text in (
                (KeyboardInterrupt(), "sync", 130, "Cancelled"),
                (PermissionError(1, "Operation not permitted"), "link", 1, "outside the sandbox"),
                (PermissionError(1, "Operation not permitted"), "diff", 2, "outside the sandbox")):
            with self.subTest(error=error, name=name):
                self.sentinels[name] = mock.Mock(side_effect=error)
                code, _, err = self._main(name)
                self.assertEqual(code, expected)
                self.assertIn(text, err)

    @unittest.skipUnless(os.name == "posix", "closed pipes look different on Windows")
    def test_a_reader_that_stops_early_is_no_error(self):
        code = ("import sys; from overleaf_sync_now import cli\n"
                "cli.COMMANDS['diff'] = lambda args: [print('x' * 99) for _ in range({})]\n"
                "sys.argv = ['overleaf-sync-now', 'diff']; cli.main()")
        for lines in (20000, 1):  # fails in the command, and at the last flush
            with self.subTest(lines=lines):
                read, write = os.pipe()
                os.close(read)
                proc = subprocess.run([sys.executable, "-c", code.format(lines)], stdout=write,
                                      stderr=subprocess.PIPE, text=True, timeout=120,
                                      env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
                os.close(write)
                self.assertEqual((proc.returncode, proc.stderr), (141, ""))

    def test_hook_ignores_its_arguments(self):
        for extra in ([], ["--help"], ["--anything"], ["--quiet"], ["-h"]):
            with self.subTest(extra=extra):
                self.calls.clear()
                code, _, _ = self._main("hook", *extra)
                self.assertIsNone(code)
                self.assertEqual(self.calls, [("hook", extra)])

    def test_bare_help_is_a_positional_for_subcommands(self):
        # A folder can be named `help`; only -h/--help ask for help.
        code, _, _ = self._main("sync", "help")
        self.assertIsNone(code)
        self.assertEqual(self.calls, [("sync", ["help"])])

    def test_top_level_help_unchanged(self):
        for flag in ("-h", "--help", "help"):
            with self.subTest(flag=flag):
                code, out, _ = self._main(flag)
                self.assertEqual(code, 0)
                self.assertIn("Subcommands:", out)
                self.assertEqual(self.calls, [])

    def test_unknown_subcommand_still_exits_2(self):
        code, _, err = self._main("frobnicate")
        self.assertEqual(code, 2)
        self.assertIn("Unknown subcommand", err)


class UsageDocDriftTests(unittest.TestCase):
    def test_every_subcommand_has_a_usage_block(self):
        for name in cli.COMMANDS:
            with self.subTest(cmd=name):
                block = cli._subcommand_usage(name)
                self.assertNotEqual(block, cli.__doc__)
                self.assertEqual(block.splitlines()[0].split()[0], name)

    def test_usage_block_includes_continuation_lines_only(self):
        block = cli._subcommand_usage("sync")
        self.assertIn("--wait waits", block)
        self.assertNotIn("status [folder]", block)
        self.assertEqual(cli._subcommand_usage("no-such-command"), cli.__doc__)

    def test_allowed_flags_match_the_docstring(self):
        self.assertEqual(set(cli.ALLOWED_FLAGS), set(cli.COMMANDS) - {"hook"})
        for name in cli.COMMANDS:
            if name == "hook":
                continue
            with self.subTest(cmd=name):
                first = cli._subcommand_usage(name).splitlines()[0]
                documented = set(re.findall(r"\[(--[a-z][a-z-]*)\]", first))
                self.assertEqual(documented, cli.ALLOWED_FLAGS[name])


class StatusQuickTests(unittest.TestCase):
    """`status --quick` is what the agent runs after `login` (SKILL.md). It
    checks only the saved session: no installed-browser reader may run, not
    even through the project lookup of a folder that still needs auto-link."""

    NAMES = ("CACHE_DIR", "CACHE_FILE", "STATE_FILE", "VERSIONS_FILE", "INDEX_FILE",
             "WEB_REMOVED_FILE", "_VALIDATION_FILE", "_browser_cookie_candidates",
             "_print_install_health")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self._tmp.name).resolve()
        self._orig = {n: getattr(cli, n) for n in self.NAMES}
        data = base / "data"
        cli.CACHE_DIR = data
        cli.CACHE_FILE = data / "cookies.json"
        cli.STATE_FILE = data / "state.json"
        cli.VERSIONS_FILE = data / "versions.json"
        cli.INDEX_FILE = data / "projects.json"
        cli.WEB_REMOVED_FILE = data / "web-removed.json"
        cli._VALIDATION_FILE = data / ".validated-at"
        self.calls = []
        cli._browser_cookie_candidates = lambda: self.calls.append("browsers") or []
        cli._print_install_health = lambda: None
        self.folder = base / "Dropbox" / "Apps" / "Overleaf" / "Not Linked Yet"
        self.folder.mkdir(parents=True)

    def tearDown(self):
        for n, v in self._orig.items():
            setattr(cli, n, v)
        self._tmp.cleanup()

    def _status(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cli.cmd_status([*args, str(self.folder)])
        return out.getvalue()

    def test_quick_reads_no_browser_store(self):
        out = self._status("--quick")
        self.assertEqual(self.calls, [])
        self.assertIn("Cookie auth: cache INVALID (browsers not checked)", out)
        self.assertIn("overleaf-sync-now login", out)
        self.assertTrue(cli._BROWSER_EXTRACTION["allowed"])  # restored

    def test_full_status_still_walks_the_browsers(self):
        out = self._status()
        self.assertIn("browsers", self.calls)
        self.assertIn("Cookie auth: INVALID", out)


class UninstallHelpEndToEndTests(unittest.TestCase):
    """`uninstall --help` in a real process must leave the hook configs alone."""

    def test_uninstall_help_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            claude = home / ".claude"
            codex = home / ".codex"
            (claude / "skills" / "overleaf").mkdir(parents=True)
            (codex).mkdir()
            (claude / "skills" / "overleaf" / "SKILL.md").write_text("skill copy\n")
            settings = claude / "settings.json"
            hooks = codex / "hooks.json"
            settings.write_text(json.dumps({"hooks": {"PreToolUse": [{
                "matcher": cli.CLAUDE_HOOK_MATCHER,
                "hooks": [{"type": "command", "command": "/opt/bin/overleaf-sync-now",
                           "args": ["hook"], "timeout": 180}],
            }]}}, indent=2))
            hooks.write_text(json.dumps({"hooks": {"PreToolUse": [{
                "matcher": cli.CODEX_HOOK_MATCHER,
                "hooks": [{"type": "command", "command": "/opt/bin/overleaf-sync-now hook"}],
            }]}}, indent=2))
            before = (settings.read_bytes(), hooks.read_bytes())
            env = dict(os.environ)
            env.update({
                "HOME": str(home), "USERPROFILE": str(home),
                "CLAUDE_CONFIG_DIR": str(claude), "CODEX_HOME": str(codex),
                "OVERLEAF_SYNC_DATA_DIR": str(home / "data"),
                "PYTHONPATH": str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
            })
            code = ("import sys; from overleaf_sync_now import cli; "
                    "sys.argv = ['overleaf-sync-now', 'uninstall', '--help']; cli.main()")
            proc = subprocess.run([sys.executable, "-c", code], env=env, cwd=tmp,
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("usage: overleaf-sync-now uninstall", proc.stdout)
            self.assertNotIn("removed", proc.stdout)
            self.assertEqual((settings.read_bytes(), hooks.read_bytes()), before)
            self.assertTrue((claude / "skills" / "overleaf" / "SKILL.md").exists())


if __name__ == "__main__":
    unittest.main()
