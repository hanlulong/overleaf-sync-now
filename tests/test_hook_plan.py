"""What the payload parser makes of a tool call: which LaTeX files it touches,
and how. The write guards in cli.py act on nothing else.

Each row is (command, kind, paths, marks). The marks are "whole" (the targets
are not all known, so every LaTeX file of the project is guarded) and "in
place" (the call cannot replace text the agent never saw).
"""
import pathlib
import shlex
import tempfile
import unittest
from unittest import mock

import _env  # noqa: F401

from overleaf_sync_now import hook_targets


class _Plans(unittest.TestCase):
    FILES = ("main.tex", "b.tex", "notes.txt", "sub/main.tex", "sub/x.tex")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = pathlib.Path(tmp.name).resolve() / "Paper"
        for name in self.FILES:
            (self.folder / name).parent.mkdir(parents=True, exist_ok=True)
            (self.folder / name).write_text("x")

    def payload(self, tool, command=None, **tool_input):
        if command is not None:
            tool_input["command"] = command
        return {"tool_name": tool, "cwd": str(self.folder), "tool_input": tool_input}

    def plan(self, command, tool="Bash"):
        return hook_targets._hook_plan(self.payload(tool, command))

    def names(self, paths):
        return " ".join(sorted(p.relative_to(self.folder).as_posix() for p in paths))

    def deleted(self, command, tool="Bash"):
        keys = hook_targets._pure_delete_targets(self.payload(tool, command))
        return [name for name in self.FILES if hook_targets._path_key(self.folder / name) in keys]

    def check(self, rows, tool="Bash"):
        for command, *expected in rows:
            with self.subTest(command=command):
                plan = self.plan(command, tool)
                marks = [mark for mark, on in (("whole", plan.whole), ("in place", plan.in_place)) if on]
                self.assertEqual([plan.kind, self.names(plan.paths), ", ".join(marks)], expected)


class ShellCommandTests(_Plans):
    def test_reads(self):
        self.check([
            ("cat main.tex", "read", "main.tex", ""),
            ("grep -rn x sub/x.tex", "read", "sub/x.tex", ""),
            ("cp main.tex ../copy.txt", "read", "main.tex", ""),
            ("latexmk -pdf main.tex", "read", "main.tex", ""),
            ("latexmk -pdf", "read", "", ""),
            ("rg x", "read", "", ""),
            ("diff main.tex <(cat b.tex)", "read", "b.tex main.tex", ""),
            ("cat main.tex 2>/dev/null", "read", "main.tex", ""),
            ("find . -name '*.tex' -exec grep x {} \\;", "read", "", ""),
            ("bash -lc 'cat main.tex'", "read", "main.tex", ""),
            ("git reset HEAD main.tex", "read", "main.tex", ""),
            ("git stash list main.tex", "read", "main.tex", ""),
            ("git checkout -- fig.pdf notes.tex.bak", "read", "", ""),
            ("ls", None, "", ""),
            ("make", None, "", ""),
        ])

    def test_edits_in_place(self):
        self.check([
            ("sed -i s/a/b/ main.tex", "write", "main.tex", "in place"),
            ("sed -i '' s/a/b/ *.tex", "write", "b.tex main.tex", "in place"),
            ("perl -pi -e s/a/b/ main.tex", "write", "main.tex", "in place"),
            ("echo x >> main.tex", "write", "main.tex", "in place"),
            ("echo x | tee -a main.tex", "write", "main.tex", "in place"),
            ("sudo env A=b sed -i s/a/b/ main.tex", "write", "main.tex", "in place"),
            ("bash -c 'sed -i s/a/b/ main.tex'", "write", "main.tex", "in place"),
            ("if [ -f main.tex ]; then sed -i s/a/b/ main.tex; fi", "write", "main.tex", "in place"),
            ("case $x in *.tex) sed -i s/a/b/ main.tex;; esac", "write", "main.tex", "in place"),
            ("rm b.tex", "write", "b.tex", "in place"),
        ])

    def test_writes_of_a_whole_file(self):
        self.check([
            ("echo x > main.tex", "write", "main.tex", ""),
            ("echo x >> main.tex; echo y > b.tex", "write", "b.tex main.tex", ""),
            ("cat > main.tex <<'EOF'\n\\input{b.tex}\nEOF", "write", "main.tex", ""),
            ("cat <<< x > main.tex", "write", "main.tex", ""),
            ("echo x | tee main.tex", "write", "main.tex", ""),
            ("cp b.tex main.tex", "write", "b.tex main.tex", ""),
            ("cp main.tex sub", "write", "main.tex sub/main.tex", ""),
            ("mv main.tex ../old.txt", "write", "main.tex", "in place"),
            ("mkdir new && cp main.tex new/", "write", "main.tex new/main.tex", ""),
            ("sort -o main.tex b.tex", "write", "b.tex main.tex", ""),
            ("sed 's/a/b/w b.tex' main.tex", "write", "b.tex main.tex", ""),
            ("git checkout -- main.tex", "write", "main.tex", ""),
            ("git -C sub checkout x.tex", "write", "sub/x.tex", ""),
            ("python fix.py main.tex", "write", "main.tex", ""),
            ("python - <<'EOF'\nopen('main.tex', 'w').write('x')\nEOF", "write", "main.tex", ""),
        ])

    def test_targets_that_are_not_all_known(self):
        self.check([
            ("python fix.py --ext=.tex", "write", "", "whole"),
            ("cat b.tex && python fix.py --ext=.tex", "write", "b.tex", "whole"),
            ("python fix.py missing.tex", "write", "", "whole"),
            ("python fix.py main.tex missing.tex", "write", "main.tex", "whole"),
            ("python -c \"open(name + '.tex', 'w')\" main.tex", "write", "main.tex", "whole"),
            ("sed -i s/a/b/ $(ls *.tex)", "write", "b.tex main.tex", "whole, in place"),
            ("sed -i s/a/b/ `ls *.tex`", "write", "b.tex main.tex", "whole, in place"),
            ("sed -i s/a/b/ $NOT_SET_HERE.tex", "write", "", "whole, in place"),
            ("find . -name '*.tex' -exec sed -i s/a/b/ {} +", "write", "", "whole, in place"),
            ("find . -name '*.tex' -delete", "write", "", "whole, in place"),
            ("find . -name '*.tex' | xargs sed -i s/a/b/", "write", "", "whole, in place"),
            ("git reset --hard && cat main.tex", "write", "main.tex", "whole"),
            ("sed -i s/a/b/ 'No Folder/a.tex'", "write", "No Folder/a.tex", "whole, in place"),
            ("cat main.tex 'not closed", "write", "main.tex", "whole"),
        ])

    def test_variables_loops_and_braces(self):
        self.check([
            ("F=main; sed -i s/a/b/ \"$F.tex\"", "write", "main.tex", "in place"),
            ("F=main; sed -i s/a/b/ ${F}.tex", "write", "main.tex", "in place"),
            ("F=main.txt; sed -i s/a/b/ ${F%.txt}.tex", "write", "", "whole, in place"),
            ("sed -i s/a/b/ {main,b}.tex", "write", "b.tex main.tex", "in place"),
            ("sed -i s/a/b/ ch{1..3}.tex", "write", "ch1.tex ch2.tex ch3.tex", "in place"),
            ("sed -i s/a/b/ {a..z}.tex", "write", "", "whole, in place"),
            ("for f in main b; do sed -i s/a/b/ $f.tex; done", "write", "b.tex main.tex", "in place"),
            ("for f in *.tex; do sed -i s/a/b/ \"$f\"; done", "write", "b.tex main.tex", "in place"),
            # The second round uses what the first one set.
            ("F=b.tex; for f in *.tex; do sed -i s/a/b/ $F; F=$f; done", "write", "b.tex main.tex",
             "whole, in place"),
        ])

    def test_too_many_files_count_as_unknown(self):
        with mock.patch.object(hook_targets, "_MAX_MATCHES", 1):
            self.assertTrue(self.plan("sed -i s/a/b/ *.tex").whole)
            self.assertTrue(self.plan("cat 1.tex 2.tex 3.tex > main.tex").whole)
            self.assertFalse(self.plan("cat 1.tex 2.tex > main.tex").whole)

    def test_deeply_nested_shells_count_as_unknown(self):
        command = "cat main.tex"
        for depth in range(1, hook_targets._MAX_NESTING + 2):
            command = "bash -c " + shlex.quote(command)
            self.assertEqual(self.plan(command).whole, depth > hook_targets._MAX_NESTING, depth)

    def test_the_folder_a_command_changes_to(self):
        for command, paths, whole, folders in (
                ("cd sub && sed -i s/a/b/ main.tex", "sub/main.tex", False, {"sub": True}),
                ("cd sub && python fix.py --ext=.tex", "", True, {"sub": True}),
                ("(cd sub && ls); sed -i s/a/b/ main.tex", "main.tex", False, {"sub": False}),
                ("cd $NOT_SET_HERE && sed -i s/a/b/ main.tex", "main.tex", True, {}),
                # It may not have gone there: both files are possible.
                ("test -d x && cd sub; sed -i s/a/b/ main.tex", "main.tex sub/main.tex", False, {"sub": True})):
            with self.subTest(command=command):
                plan = self.plan(command)
                self.assertEqual((plan.kind, self.names(plan.paths), plan.whole), ("write", paths, whole))
                self.assertEqual({self.names([p]): writes for p, writes in plan.folders}, folders)


class ShownTextTests(_Plans):
    """Only text that the agent has seen counts as read."""

    def test_shell(self):
        for command, shown in (
                ("cat main.tex", "main.tex"), ("cat main.tex | head -5", ""),
                ("sed -n 1,5p main.tex", "main.tex"), ("grep -n x main.tex", ""),
                ("for f in *.tex; do cat $f; done", "b.tex main.tex"), ("cd sub && cat x.tex", "sub/x.tex"),
                ("cat main.tex > ../copy.txt", ""), ("cat main.tex | wc -l", ""), ("wc -l main.tex", ""),
                ("{ cat main.tex; } | wc -l", ""), ("x=$(cat main.tex)", ""), ("grep -c x main.tex", ""),
                ("grep -l x main.tex", ""), ("bash -c 'cat main.tex' > ../copy.txt", ""),
                ("test -d x && cd sub; cat main.tex", "")):
            with self.subTest(command=command):
                self.assertEqual(self.names(self.plan(command).shown), shown)

    def test_file_tools(self):
        path = str(self.folder / "main.tex")
        for tool, tool_input, kind, shown, in_place in (
                ("Read", {"file_path": path}, "read", "main.tex", False),
                ("Grep", {"path": path, "output_mode": "content"}, "read", "", False),
                ("Grep", {"path": path, "output_mode": "count"}, "read", "", False),
                ("Grep", {"path": path}, "read", "", False),
                ("Edit", {"file_path": path}, "write", "", True),
                ("Write", {"file_path": path}, "write", "", False)):
            with self.subTest(tool=tool, **tool_input):
                plan = hook_targets._hook_plan(self.payload(tool, **tool_input))
                self.assertEqual((plan.kind, self.names(plan.paths)), (kind, "main.tex"))
                self.assertEqual((self.names(plan.shown), plan.in_place), (shown, in_place))


class DeleteTests(_Plans):
    """A file that was deleted on Overleaf may be deleted here, not edited."""

    def test_only_a_plain_delete_counts(self):
        for command, deleted in (
                ("rm b.tex", ["b.tex"]), ("git rm b.tex", ["b.tex"]), ("unlink b.tex", ["b.tex"]),
                ("rm -r sub b.tex", ["b.tex", "sub/main.tex", "sub/x.tex"]),
                ("rm b.tex && echo x > b.tex", []), ("rm b.tex; cp ../old/* .", []),
                ("rm b.tex; git checkout -- .", []), ("rm b.tex; python fix.py", [])):
            with self.subTest(command=command):
                self.assertEqual(self.deleted(command), deleted)

    def test_recursive_delete_names_the_files_inside(self):
        self.check([("rm -r sub b.tex", "write", "b.tex sub/main.tex sub/x.tex", "in place")])


class PatchTests(_Plans):
    def test_patch_headers(self):
        for body, paths, in_place, deleted in (
                ("*** Update File: main.tex\n@@\n-a\n+b", "main.tex", True, []),
                ("*** Add File: new/c.tex\n+b", "new/c.tex", False, []),
                ("*** Update File: b.tex\n*** Move to: c.tex", "b.tex c.tex", False, []),
                ("*** Delete File: b.tex", "b.tex", True, ["b.tex"]),
                # A context line that quotes a header is no delete.
                ("*** Update File: main.tex\n@@\n *** Delete File: b.tex", "b.tex main.tex", True, [])):
            patch = f"*** Begin Patch\n{body}\n*** End Patch"
            for tool, command in (("apply_patch", patch), ("Bash", f"apply_patch <<'EOF'\n{patch}\nEOF")):
                with self.subTest(tool=tool, body=body):
                    plan = self.plan(command, tool)
                    self.assertEqual((plan.kind, self.names(plan.paths), plan.in_place),
                                     ("write", paths, in_place))
                    self.assertEqual(self.deleted(command, tool), deleted)


class PowerShellTests(_Plans):
    def test_commands(self):
        self.check([
            ("Get-Content main.tex", "read", "main.tex", ""),
            ("if (Test-Path main.tex) { Get-Content main.tex }", "read", "main.tex", ""),
            ("Set-Content main.tex x", "write", "main.tex", ""),
            ("Add-Content main.tex x", "write", "main.tex", "in place"),
            ("'x' | Out-File main.tex -Append", "write", "main.tex", "in place"),
            ("$f = 'main.tex'; Set-Content $f x", "write", "main.tex", ""),
            ("Set-Content -Path $unknown -Value '.tex'", "write", "", "whole"),
            ("(Get-Content main.tex) -replace 'a','b' | Set-Content main.tex", "write", "main.tex", ""),
            ("Get-ChildItem *.tex | ForEach-Object { Set-Content $_ x }", "write", "b.tex main.tex", "whole"),
            ("Copy-Item main.tex sub", "write", "main.tex sub/main.tex", ""),
            ("Copy-Item main.tex -Destination b.tex", "write", "b.tex main.tex", ""),
            ("Move-Item main.tex ../old.txt", "write", "main.tex", "in place"),
            ("Set-Location sub; Set-Content x.tex y", "write", "sub/x.tex", ""),
            ("[IO.File]::WriteAllText('main.tex', 'x')", "write", "main.tex", ""),
            ("@'\n\\input{b.tex}\n'@ | Set-Content main.tex", "write", "main.tex", ""),
        ], tool="PowerShell")
        self.assertEqual(self.deleted("Remove-Item b.tex", "PowerShell"), ["b.tex"])

    def test_codex_on_windows_reports_powershell_as_bash(self):
        for command, on_windows in (("Set-Content main.tex x", True), ("$env:TEX = 'main.tex'", True),
                                    ("type C:\\paper\\main.tex", True), ("sed -i s/a/b/ main.tex", False)):
            with self.subTest(command=command):
                self.assertEqual(hook_targets._runs_powershell("Bash", command, windows=True), on_windows)
                self.assertFalse(hook_targets._runs_powershell("Bash", command, windows=False))
                self.assertTrue(hook_targets._runs_powershell("PowerShell", command, windows=False))

    def test_git_bash_drive_paths(self):
        for text, native in (("/c/Users/me/a.tex", "C:/Users/me/a.tex"), ("/cygdrive/d/a.tex", "D:/a.tex"),
                             ("/tmp/a.tex", "/tmp/a.tex"), ("c/a.tex", "c/a.tex")):
            self.assertEqual(hook_targets._native_path(text, windows=True), native)
            self.assertEqual(hook_targets._native_path(text, windows=False), text)


if __name__ == "__main__":
    unittest.main()
