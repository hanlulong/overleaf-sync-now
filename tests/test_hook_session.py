"""What an agent gets from the hook during a session: commands to copy, and one
command that touches several projects."""
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import unittest

import _env  # noqa: F401
import overleaf_sim
from overleaf_sim import PID, SimTest

from overleaf_sync_now import cli


class ManyProjectsTest(SimTest):
    """self.projects = {name: (id, its Overleaf, its folder)}; "Paper" is self.ol."""

    def setUp(self):
        super().setUp()
        self.shared = self.folder.parent
        self.projects = {"Paper": (PID, self.ol, self.folder)}
        self.records = [{"id": PID, "name": "Paper", "trashed": False, "archived": False}]
        self.patch("_load_projects_records", lambda **k: self.records)
        self.patch("_load_cached_projects_records", lambda: self.records)
        self.patch("fetch_updates", lambda pid: self.by_id(pid).updates())
        self.patch("download_zip", lambda pid: self.by_id(pid).zip())
        self.patch("fetch_doc_versions", lambda pid, *a: self.by_id(pid).doc_versions(*a))
        self.patch("fetch_doc_authors", lambda pid, *a: self.by_id(pid).doc_authors(*a))

    def by_id(self, pid):
        return next(ol for p, ol, _ in self.projects.values() if p == pid)

    def add(self, name, marker=True):
        pid, ol, folder = f"{len(self.projects):024x}", overleaf_sim.Overleaf(self.clock), self.shared / name
        folder.mkdir()
        if marker:
            (folder / cli.PROJECT_MARKER).write_text(json.dumps({"project_id": pid}))
        self.records.append({"id": pid, "name": name, "trashed": False, "archived": False})
        self.projects[name] = (pid, ol, folder)
        for path, text in self.FILES.items():
            ol.web(path, text)
        return pid, ol, folder

    def all_synced(self):
        for path, text in self.FILES.items():
            self.ol.web(path, text)
        self.later(3600)
        for pid, _, folder in self.projects.values():
            with overleaf_sim._quiet():
                cli.refresh_project(pid, folder)
        self.later(7 * 3600)

    def over_all(self, command):
        """`command` once for main.tex of every project."""
        return "; ".join(command.format(f"'{folder}/main.tex'") for _, _, folder in self.projects.values())


@unittest.skipIf(os.name == "nt", "needs a POSIX shell")
class PrintedCommandTests(ManyProjectsTest):
    """Whoever shares a project chooses its file names. A command that the agent
    copies from a block must not run what is in them."""

    def words(self, command):
        """The arguments a shell makes of the command; the program is not run."""
        self.assertTrue(command.startswith(("diff ", "overleaf-sync-now ")), command)
        script = "f() { printf '%s\\0' \"$@\"; }; f " + command.split(" ", 1)[1]
        out = subprocess.run(["/bin/sh", "-c", script], cwd=self.data, capture_output=True, text=True).stdout
        self.assertEqual([p.name for p in self.data.iterdir() if "PWNED" in p.name], [])
        return out.split("\0")[:-1]

    def test_diff_with_the_replaced_local_text(self):
        name = "$(touch PWNED) `touch PWNED2` it's \"$5\".tex"
        self.ol.web(name, "a\n")
        self.all_synced()
        self.append(name, "LOCAL")
        self.later(600)
        self.ol.web_append(name, "WEB")
        self.later(100)
        self.hook("Read", name)
        self.later(10)
        code, text = self.hook("Edit", name)
        self.assertEqual(code, 2)
        backup, here = self.words(re.search(r"\(`(diff .*?)`\) and put back", text).group(1))
        self.assertEqual(here, str(self.folder / name))
        with open(backup) as f:
            self.assertEqual(f.read(), "a\nLOCAL\n")

    def test_sync_of_a_project_with_such_a_name(self):
        _, ol, folder = self.add("Joint `touch PWNED` paper, $5")
        self.all_synced()
        ol.web_append("main.tex", "WEB")
        self.later(100)
        ol.zip_error = RuntimeError("HTTP 500")
        code, text = self.hook("Edit", str(folder / "main.tex"))
        self.assertEqual(code, 2)
        command = re.search(r"Run `(overleaf-sync-now .*?)`, read", text).group(1)
        self.assertEqual(self.words(command), ["sync", str(folder)])

    def test_link(self):
        folder = self.shared / "$(touch PWNED)"
        folder.mkdir()
        (folder / "main.tex").write_text("x\n")
        code, text = self.hook("Edit", str(folder / "main.tex"))
        self.assertEqual(code, 2)
        command = re.search(r"(overleaf-sync-now link .*)", text).group(1).replace("<project_id>", PID)
        self.assertEqual(self.words(command), ["link", PID, str(folder)])

    def test_link_of_a_folder_whose_marker_names_another_project(self):
        pid, _, folder = self.add("Joint $(touch PWNED) paper, it's $5")
        (folder / cli.PROJECT_MARKER).write_text(json.dumps({"project_id": PID}))
        code, text = self.hook("Edit", str(folder / "main.tex"))
        self.assertEqual(code, 2)
        command = re.search(r"`(overleaf-sync-now link .*?)`", text).group(1).replace("<project_id>", pid)
        self.assertEqual(self.words(command), ["link", pid, str(folder)])


class ReadInACommandTests(ManyProjectsTest):
    """main.tex of "Paper" was pulled for another agent."""

    def setUp(self):
        super().setUp()
        self.other = self.add("Other")
        self.all_synced()
        self.ol.web_append("main.tex", "WEB")
        self.later(100)
        self.hook("Read", "b.tex", session="another")
        self.later(10)

    def test_a_command_that_prints_a_file_and_writes_another_counts_as_read(self):
        self.assertEqual(self.hook("Bash", command="cat main.tex; echo x >> b.tex")[0], 0)
        self.later(10)
        self.assertEqual(self.hook("Write", "main.tex"), (0, ""))

    def test_a_blocked_command_has_shown_nothing(self):
        self.other[1].web_append("b.tex", "WEB")
        self.later(100)
        command = f"cat '{self.folder}/main.tex'; echo x >> '{self.other[2]}/b.tex'"
        self.assertEqual(self.hook("Bash", command=command, cwd=self.data)[0], 2)
        self.later(10)
        code, text = self.hook("Write", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("you have not read them yet", text)


class BulkEditTests(ManyProjectsTest):
    """A search and replace below Apps/Overleaf, or below a folder above it."""
    FIND = "find '{}' -name '*.tex' -exec sed -i s/a/b/ {{}} +"

    def setUp(self):
        super().setUp()
        for name in "AB":
            self.add(name, marker=False)
        self.all_synced()
        self.asked = []

        def updates(pid):
            self.asked.append(pid)
            return self.by_id(pid).updates()
        self.patch("fetch_updates", updates)

    def test_folders_that_no_agent_has_opened_yet(self):
        for name in "AB":
            self.projects[name][1].web_append("main.tex", "WEB")
        self.later(100)
        code, text = self.hook("Bash", command=self.FIND.format(self.shared), cwd=self.data)
        self.assertEqual(code, 2)
        self.assertIn("just pulled into main.tex", text)
        for name in "AB":
            self.assertIn("WEB", (self.projects[name][2] / "main.tex").read_text())
        self.later(10)
        self.assertEqual(self.hook("Bash", command=self.FIND.format(self.shared), cwd=self.data), (0, ""))

    def test_a_folder_above(self):
        apps = self.shared.parent
        for i, root in enumerate((apps, apps.parent)):
            for command, cwd in ((self.FIND.format(root), self.data), (self.FIND.format("."), root),
                                 (f"cd '{root}' && grep -rl a --include='*.tex' . | xargs sed -i s/a/b/", self.data)):
                with self.subTest(command=command):
                    self.projects["A"][1].web_append("main.tex", f"WEB{i}")
                    self.later(100)
                    self.assertEqual(self.hook("Bash", command=command, cwd=cwd)[0], 2)

    def test_a_folder_elsewhere_that_was_linked_by_hand(self):
        pid, ol, folder = self.add("Elsewhere")
        papers = self.data.parent / "papers"
        papers.mkdir()
        folder.rename(papers / "Elsewhere")
        self.projects["Elsewhere"] = (pid, ol, papers / "Elsewhere")
        cli._claim_sync_key(pid, papers / "Elsewhere")
        ol.web_append("main.tex", "WEB")
        self.later(100)
        self.assertEqual(self.hook("Bash", command=self.FIND.format(papers), cwd=self.data)[0], 2)
        self.assertEqual(self.asked, [pid])

    def test_folders_without_a_project_are_named_and_can_be_left_out(self):
        for name in ("Old", "Notes", "Figures"):
            (self.shared / name).mkdir()
            (self.shared / name / ("x.tex" if name != "Figures" else "x.png")).write_text("x\n")
        (self.shared / "Notes" / cli.IGNORE_MARKER).write_text("")
        code, text = self.hook("Bash", command=self.FIND.format("."), cwd=self.shared)
        self.assertEqual(code, 2)
        self.assertIn(f"these folders belong to: Old in {self.shared}.", text)
        self.later(10)
        for command in ("find Paper A B -name '*.tex' -exec sed -i s/a/b/ {} +",
                        "cd Paper && grep -rl a --include='*.tex' . | xargs sed -i s/a/b/",
                        "python3 count.py --ext .tex"):
            self.assertEqual(self.hook("Bash", command=command, cwd=self.shared), (0, ""), command)
        self.assertEqual(self.hook("Bash", command=self.FIND.format(".")), (0, ""))

    def test_a_bulk_edit_in_one_project_does_not_ask_for_the_others(self):
        for command, cwd in ((self.FIND.format("."), self.folder), (self.FIND.format(self.folder), self.data)):
            self.asked.clear()
            self.assertEqual(self.hook("Bash", command=command, cwd=cwd)[0], 0)
            self.assertEqual(self.asked, [PID])
            self.later(10)

    def test_offline_the_project_list_is_asked_for_once(self):
        tries = []

        def offline(**k):
            if not k.get("force_refresh"):   # that is the daily look at the link of Paper
                tries.append(1)
            raise cli.NetworkUnavailable("no route")
        self.patch("_load_projects_records", offline)
        code, text = self.hook("Bash", command=self.FIND.format(self.shared), cwd=self.data)
        self.assertEqual((code, len(tries)), (0, 1), text)
        self.assertIn(f"resolve A, B in {self.shared} (no route)", text)

    def test_not_logged_in(self):
        def expired(**k):
            raise cli.AuthExpired("no cookies")
        self.patch("_load_projects_records", expired)
        code, text = self.hook("Bash", command=self.FIND.format(self.shared), cwd=self.data)
        self.assertEqual(code, 2)
        self.assertEqual(text.count("Not logged in"), 1)
        self.assertIn("overleaf-sync-now login", text)

    def test_a_crash_blocks_it(self):
        def crash(*a, **k):
            raise KeyError("bug")
        self.patch("_hook_resolve", crash)
        self.assertEqual(self.hook("Bash", command=self.FIND.format(self.shared), cwd=self.data)[0], 2)


class UnnamedFilesTests(ManyProjectsTest):
    """A command that changes LaTeX files without naming them."""
    SED = "-exec sed -i s/a/b/ {} +"

    def setUp(self):
        super().setUp()
        self.all_synced()

    def test_outdated_copies_are_guarded(self):
        self.ol.web_rename("b.tex", "new.tex")
        self.ol.web_remove("refs.bib")
        self.later(100)
        self.hook("Read", "new.tex")
        for command in (f"find . -name '*.tex' {self.SED}",
                        f"find . -name '*.tex' {self.SED} && grep -n b main.tex",
                        "grep -rl b --include='*.tex' . | xargs sed -i s/a/b/",
                        "python3 - <<'E'\nimport glob\nfor f in glob.glob('*.tex'): open(f, 'a')\nE"):
            with self.subTest(command=command):
                for _ in range(3):
                    self.later(10)
                    code, text = self.hook("Bash", command=command)
                    self.assertEqual(code, 2)
                    self.assertIn("b.tex (renamed on Overleaf to new.tex), refs.bib (deleted on Overleaf)", text)
        self.assertEqual(self.hook("Bash", command="make figures && cat main.tex")[0], 0)
        # Both ways out that the text names.
        self.assertEqual(self.hook("Bash", command="sed -i s/a/b/ main.tex new.tex")[0], 0)
        self.assertEqual(self.hook("Bash", command="rm b.tex refs.bib")[0], 0)
        (self.folder / "b.tex").unlink()
        (self.folder / "refs.bib").unlink()
        self.assertEqual(self.hook("Bash", command=f"find . -name '*.tex' {self.SED}"), (0, ""))

    def test_a_deleted_figure_is_no_reason(self):
        self.ol.web("fig.png", "x")
        self.later(60)
        self.sync()
        self.ol.web_remove("fig.png")
        self.later(60)
        self.assertEqual(self.hook("Bash", command=f"find . -name '*.tex' {self.SED}")[0], 0)


class WhichProjectTests(ManyProjectsTest):
    """With several projects in one command, "main.tex" alone says nothing."""

    def setUp(self):
        super().setUp()
        for name in ("A", "B c"):
            self.add(name)
        self.all_synced()
        self.command = self.over_all("cp /tmp/template.tex {}")

    def test_the_block_names_the_project_and_its_advice_works(self):
        _, ol, folder = self.projects["B c"]
        ol.web_append("main.tex", "WEB")
        self.later(200)
        self.hook("Read", str(folder / "b.tex"), session="another")
        self.later(20)
        code, text = self.hook("Bash", command=self.command, cwd=self.data)
        self.assertEqual(code, 2)
        self.assertIn('[overleaf-sync-now] "B c": Newer web edits were pulled into main.tex earlier', text)
        self.hook("Read", str(folder / "main.tex"))
        self.later(10)
        self.assertEqual(self.hook("Bash", command=self.command, cwd=self.data), (0, ""))

    def test_one_text_for_all_when_it_is_the_same(self):
        for _, ol, _ in self.projects.values():
            ol.web_append("main.tex", "WEB")
        self.later(200)
        code, text = self.hook("Bash", command=self.command, cwd=self.data)
        self.assertEqual((code, text.count("were just pulled into main.tex")), (2, 1), text)
        self.assertIn('[overleaf-sync-now] A, "B c", Paper: Refreshed from Overleaf', text)
        self.assertIn("[overleaf-sync-now] Paper: pulled newer Overleaf content into main.tex.", text)

    def test_two_folders_of_one_name(self):
        copy = self.data.parent / "copy" / "Paper"
        copy.mkdir(parents=True)
        (copy / cli.PROJECT_MARKER).write_text(json.dumps({"project_id": PID}))
        (copy / "main.tex").write_text("intro\n")
        self.ol.web_append("main.tex", "WEB")
        self.later(200)
        code, text = self.hook("Bash", command=f"sed -i s/a/b/ '{self.folder}/main.tex'; cat '{copy}/main.tex'")
        self.assertEqual(code, 2)
        self.assertIn(f"] {cli._show_name(self.folder)}: Refreshed", text)

    def test_one_project_needs_no_name(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(200)
        self.assertIn("[overleaf-sync-now] Refreshed from Overleaf", self.hook("Edit", "main.tex")[1])


class OverwrittenEditNoteTests(ManyProjectsTest):
    """A lost web edit is reported only once, so the note must reach the agent."""

    def setUp(self):
        super().setUp()
        for name in "ABCDEFG":
            self.add(name)
        self.all_synced()
        for name, (_, ol, folder) in self.projects.items():
            for rel in ("main.tex", "b.tex"):
                ol.web_append(rel, " ".join(
                    f"In {name} the co-author explains point {i} at some length, with the coefficient of {i}.37 "
                    f"and a reference to Table {i} in the appendix." for i in range(3)))
        self.later(400)
        for _, ol, folder in self.projects.values():
            for rel in ("main.tex", "b.tex"):
                (folder / rel).write_text("saved here\n")
                os.utime(folder / rel, (self.clock.now, self.clock.now))
                ol.upload(rel, "saved here\n")
        self.later(100)
        self.cat = "cat " + " ".join(f"'{folder}/main.tex'" for _, _, folder in self.projects.values())

    def assert_all_reported(self, text, names):
        for name in names:
            self.assertRegex(text, rf"{name}: Web edits to b\.tex, main\.tex seem to have been undone")

    def test_every_project_is_in_the_note(self):
        code, text = self.hook("Bash", command=self.cat, cwd=self.data)
        self.assertEqual(code, 0)
        self.assertLess(len(text), 10000)
        self.assert_all_reported(text, self.projects)

    def test_also_when_the_command_is_blocked(self):
        text = self.hook("Bash", command=self.cat + f"; cp x.tex '{self.folder}/main.tex'", cwd=self.data)[1]
        self.assert_all_reported(text, self.projects)

    def test_also_when_the_check_of_another_project_crashes(self):
        real = cli._claim_sync_key

        def crash(pid, folder):
            if folder == self.projects["C"][2]:
                raise KeyError("bug")
            return real(pid, folder)
        self.patch("_claim_sync_key", crash)
        code, text = self.hook("Bash", command=self.cat, cwd=self.data)
        self.assertEqual(code, 0)
        self.assertIn("internal error", text)
        self.assert_all_reported(text, ["Paper", "A", "B"])

    def test_also_when_a_later_step_fails(self):
        def crash(*a, **k):
            raise KeyError("bug")
        self.patch("_learn_dropbox_ids", crash)
        code, text = self.hook("Read", "main.tex")
        self.assertEqual(code, 0)
        self.assertIn("internal error", text)
        self.assertIn("seem to have been undone", text)


class LongTextTests(SimTest):
    """An agent reads the reason of a block first, and not pages about files."""

    def many(self, name, n):
        for i in range(n):
            self.ol.web(name.format(i), "a\n")
        self.synced()
        self.later(7 * 3600)

    def test_a_renamed_folder_of_figures(self):
        self.many("figures/plots/robustness_{}.png", 80)
        for i in range(80):
            self.ol.web_rename(f"figures/plots/robustness_{i}.png", f"fig/robustness_{i}.png")
        self.ol.web_append("main.tex", "WEB")
        self.later(100)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertTrue(text.startswith("[overleaf-sync-now] Refreshed from Overleaf"), text)
        self.assertIn("figures/plots/robustness_0.png (renamed on Overleaf to fig/robustness_0.png)", text)
        self.assertIn("and 75 more", text)
        self.assertLess(len(text), 3000)

    def test_many_files_changed_on_both_sides(self):
        self.many("sections/s{:02d}.tex", 30)
        for i in range(30):
            self.append(f"sections/s{i:02d}.tex", "LOCAL")
        self.later(600)
        for i in range(30):
            self.ol.web_append(f"sections/s{i:02d}.tex", "WEB")
        self.later(100)
        self.hook("Read", "main.tex")
        self.later(10)
        code, text = self.hook("Bash", command="sed -i s/a/b/ sections/*.tex")
        self.assertEqual(code, 2)
        self.assertLess(len(text), 6000)
        for i in range(30):
            self.assertIn(f"sections/s{i:02d}.tex", text)
        self.assertIn(f"saved under {next((self.data / 'backups' / PID).iterdir()) / 'sections'}.", text)

    def test_many_files_that_are_gone_on_overleaf(self):
        self.many("sections/s{:02d}.tex", 30)
        for i in range(30):
            self.ol.web_remove(f"sections/s{i:02d}.tex")
        self.later(100)
        code, text = self.hook("Bash", command="sed -i s/a/b/ sections/*.tex")
        self.assertEqual(code, 2)
        self.assertLess(len(text), 4000)
        self.assertIn("sections/s29.tex (deleted on Overleaf)", text)
        self.assertEqual(self.hook("Bash", command="rm sections/*.tex")[0], 0)

    def test_what_the_refresh_prints_does_not_hide_the_reason(self):
        self.many("sections/s{:02d}.tex", 30)
        cli._atomic_write_text(cli.VERSIONS_FILE, "{}")   # a first sync, with local files that are newer
        cli._extracted_file().unlink()
        for i in range(30):
            self.save(f"sections/s{i:02d}.tex", "LOCAL\n")
        self.later(600)
        code, text = self.hook("Bash", command="sed -i s/a/b/ sections/*.tex")
        self.assertEqual(code, 2)
        self.assertTrue(text.startswith("[overleaf-sync-now] Conflict: sections/s00.tex differs"), text)
        self.assertLess(len(text), 10000)


class SaidOnceInABlockTests(ManyProjectsTest):
    def test_a_replaced_save_is_named_once_with_its_backup(self):
        for name in "AB":
            self.add(name)
        self.all_synced()
        for _, _, folder in self.projects.values():
            for rel in ("main.tex", "b.tex"):
                self.append(str(folder / rel), "LOCAL")
        self.later(3000)
        for _, ol, _ in self.projects.values():
            for rel in ("main.tex", "b.tex"):
                ol.web_append(rel, "WEB")
        self.later(200)
        code, text = self.hook("Bash", command=self.over_all("cp /tmp/template.tex {}"), cwd=self.data)
        self.assertEqual(code, 2)
        saved = [str(p) for p in (self.data / "backups").rglob("*.tex")]
        self.assertEqual(len(saved), 6)
        for path in saved:
            self.assertEqual(text.count(f"is saved at {path}"), 1, text)


class NoLoginTests(ManyProjectsTest):
    def test_the_full_instructions_come_once_in_ten_minutes(self):
        def no_login(*a, **kw):
            raise cli.AuthExpired(f"Overleaf rejected it (HTTP 403).\n\n{cli._AUTH_RECOVERY}")
        _, _, new = self.add("New Paper", marker=False)
        self.all_synced()
        (new / cli.PROJECT_MARKER).unlink(missing_ok=True)
        self.patch("fetch_updates", no_login)
        self.patch("_load_projects_records", no_login)
        both = f"grep x '{self.folder}/main.tex' '{new}/main.tex'"
        self.assertEqual(self.hook("Read", "main.tex")[1].count("HOW TO FIX"), 1)
        for call in (lambda: self.hook("Read", "b.tex"), lambda: self.hook("Read", new / "main.tex"),
                     lambda: self.hook("Bash", command=both)):
            self.later(5)
            code, text = call()
            self.assertEqual(code, 0)
            self.assertNotIn("HOW TO FIX", text)
            self.assertIn("run `overleaf-sync-now login` in their own terminal", text)
            self.assertIn("may be stale; edits", text)
        self.later(5)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("HOW TO FIX", text)
        self.later(600)
        self.assertIn("HOW TO FIX", self.hook("Read", "main.tex")[1])


class FitTests(unittest.TestCase):
    def test_the_start_of_each_text_stays(self):
        self.assertEqual(cli._fit(["a", "b"], 10), "a\nb")
        text = cli._fit(["short", "x" * 500, "y" * 90], 200)
        self.assertLessEqual(len(text), 200)
        short, long, last = text.split("\n")
        self.assertEqual((short, last), ("short", "y" * 90))
        self.assertRegex(long, r"^x{90,} \[\.\.\.\]$")


class TimeLimitTests(ManyProjectsTest):
    """The first project of a command takes all the time that the hook has."""

    def setUp(self):
        super().setUp()
        for name in "BCD":
            self.add(name)
        self.all_synced()
        for name in "BC":
            self.projects[name][1].web_append("main.tex", "WEB")
        self.command = self.over_all("cp /tmp/template.tex {}")
        self.asked = []

    def test_projects_that_were_not_asked_are_blocked(self):
        self.ol.web_append("b.tex", "WEB")
        self.later(100)

        def updates(pid):
            self.asked.append(pid)
            return self.by_id(pid).updates()

        def stall(pid):
            cli._DEADLINE["at"] = time.monotonic()
            raise cli.DownloadTooSlow("too slow")
        self.patch("fetch_updates", updates)
        self.patch("download_zip", stall)
        code, text = self.hook("Bash", command=self.command, cwd=self.data)
        self.assertEqual((code, self.asked), (2, [PID]), text)
        self.assertIn("[overleaf-sync-now] B, C, D: not checked", text)
        # The advice works: one project at a time.
        self.patch("download_zip", lambda pid: self.by_id(pid).zip())
        for name in "BCD":
            command = f"cp /tmp/template.tex '{self.projects[name][2]}/main.tex'"
            code, text = self.hook("Bash", command=command, cwd=self.data)
            self.assertEqual(code, 0 if name == "D" else 2, text)
            self.assertNotIn("not checked", text)

    def test_a_project_that_is_only_read_does_not_take_the_time_of_the_other(self):
        b = self.projects["B"][2]
        self.ol.web_append("b.tex", "WEB")
        self.later(100)

        def stall(pid):
            cli._DEADLINE["at"] = time.monotonic()
            raise cli.DownloadTooSlow("too slow")
        self.patch("download_zip", lambda pid: stall(pid) if pid == PID else self.by_id(pid).zip())
        command = f"cp '{self.folder}/main.tex' '{b}/main.tex'"
        code, text = self.hook("Bash", command=command, cwd=self.data)
        self.assertEqual(code, 2)
        self.assertIn("just pulled into main.tex", text)
        self.hook("Read", str(b / "main.tex"))
        self.later(10)
        self.assertEqual(self.hook("Bash", command=command, cwd=self.data)[0], 0)

    def test_a_project_with_too_little_time_is_blocked(self):
        def updates(pid):
            if pid != PID:
                cli._DEADLINE["at"] = time.monotonic()
                raise cli.NetworkUnavailable("timed out")
            return self.ol.updates()
        self.patch("fetch_updates", updates)
        code, text = self.hook("Bash", command=self.command, cwd=self.data)
        self.assertEqual(code, 2)
        self.assertIn("B, C, D: not checked", text)
        self.assertNotIn("timed out", text)

    def test_no_answer_at_all_is_offline(self):
        def updates(pid):
            cli._DEADLINE["at"] = time.monotonic()
            raise cli.NetworkUnavailable("timed out")
        self.patch("fetch_updates", updates)
        code, text = self.hook("Bash", command=self.command, cwd=self.data)
        self.assertEqual(code, 0, text)
        self.assertEqual(text.count("timed out"), 1)   # one note for all of them

    def run_hook(self, refresh, limit=1):
        """A real hook process with this body of refresh_project."""
        code = f"""
import sys, time
from overleaf_sync_now import cli
def refresh(pid, folder, report, **kw):
    {refresh}
cli.refresh_project = refresh
cli.HOOK_TIMEOUT_SECONDS = {limit}
cli.cmd_hook([])
"""
        payload = {"tool_name": "Bash", "tool_input": {"command": self.command}, "cwd": str(self.data)}
        r = subprocess.run([sys.executable, "-c", code], input=json.dumps(payload), text=True,
                           capture_output=True, timeout=20,
                           env={**os.environ, "OVERLEAF_SYNC_DATA_DIR": str(self.data),
                                "PYTHONPATH": str(pathlib.Path(cli.__file__).parents[1])})
        return r.returncode, r.stderr

    def test_the_rest_is_blocked_when_the_first_one_hangs(self):
        code, text = self.run_hook('report["answered"] = True; time.sleep(30)')
        self.assertEqual(code, 2, text)
        self.assertIn("B, C, D: not checked", text)

    def test_the_one_that_hangs_is_blocked_when_another_was_answered(self):
        code, text = self.run_hook(
            f'time.sleep(0 if pid in ("{PID}", "{1:024x}") else 30); report["answered"] = True', limit=3)
        self.assertEqual(code, 2, text)
        self.assertIn("] C, D: not checked", text)


class QuotedTests(unittest.TestCase):
    def test_plain_paths_keep_double_quotes(self):
        self.assertEqual(cli._quoted("/a b/it's.tex", windows=False), '"/a b/it\'s.tex"')
        self.assertEqual(cli._quoted("C:\\a b\\x.tex", windows=True), '"C:\\a b\\x.tex"')

    def test_powershell(self):
        self.assertEqual(cli._quoted("C:\\$(x) it's.tex", windows=True), "'C:\\$(x) it''s.tex'")
        self.assertEqual(cli._quoted("C:\\\u201d; x; \u2019.tex", windows=True), "'C:\\\u201d; x; \u2019\u2019.tex'")


if __name__ == "__main__":
    unittest.main()
