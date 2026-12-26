"""The refresh and the write guards against a simulated Overleaf."""
import contextlib
import errno
import io
import itertools
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import unittest
import zipfile
from unittest import mock

import _env  # noqa: F401
from overleaf_sim import COAUTHOR, ME, PID, SimTest

from overleaf_sync_now import cli


def case_insensitive_disk(folder):
    probe = folder / "CaseProbe"
    probe.write_text("")
    try:
        return (folder / "caseprobe").exists()
    finally:
        probe.unlink()


def damaged_zip(docs, name, compression):
    """Overleaf's download with a transmission error in one of the files."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as z:
        for path, text in docs.items():
            z.writestr(path, text)
        at = z.getinfo(name).header_offset + 30 + len(name)
    data = bytearray(buf.getvalue())
    data[at] = 7  # when compressed: a block of no valid type
    return bytes(data)


class KnownWebChangeTests(SimTest):
    """/updates names a changed file, but its new text did not arrive."""

    def setUp(self):
        super().setUp()
        self.synced()
        self.ol.web_append("main.tex", "WEB")
        self.later(5)

    def test_failed_download_blocks_a_write_to_that_file_only(self):
        for error in (cli.RateLimited(60), RuntimeError("HTTP 500"), cli.NetworkUnavailable("offline")):
            with self.subTest(error=error):
                self.ol.zip_error = error
                code, text = self.hook("Edit", "main.tex")
                self.assertEqual(code, 2, text)
                self.assertIn("main.tex changed on Overleaf, and that version is not here yet", text)
                self.later(5)
                self.assertEqual(self.hook("Edit", "b.tex")[0], 0)
                self.later(5)
                self.assertEqual(self.hook("Read", "main.tex")[0], 0)
                self.later(40)
        self.ol.zip_error = None
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)  # pulled now: read it again
        self.assertIn("WEB", self.read("main.tex"))
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))

    def test_an_empty_history_does_not_clear_the_block(self):
        self.ol.zip_error = RuntimeError("HTTP 500")
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.later(5)
        self.patch("fetch_updates", lambda pid: {"updates": []})
        for _ in range(2):
            code, text = self.hook("Edit", "main.tex")
            self.assertEqual(code, 2, text)
            self.assertIn("reports no history", text)
            self.assertIn("main.tex changed on Overleaf, and that version is not here yet", text)
            self.later(1)
        code, text = self.hook("Edit", "b.tex")
        self.assertEqual(code, 0)
        self.assertIn("nothing was compared", text)

    def test_the_block_holds_when_the_next_try_gets_no_history(self):
        def fail(pid):
            raise error
        for error in (cli.RateLimited(60), RuntimeError("HTTP 502"), cli.NetworkUnavailable("offline")):
            with self.subTest(error=error):
                self.patch("fetch_updates", lambda pid: self.ol.updates())
                self.ol.zip_error = cli.RateLimited(60)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
                self.patch("fetch_updates", fail)
                for _ in range(2):
                    self.later(5)
                    code, text = self.hook("Edit", "main.tex")
                    self.assertEqual(code, 2)
                    self.assertIn("main.tex changed on Overleaf, and that version is not here yet", text)
                    self.assertNotIn("allowed", text)
                    self.later(5)
                    self.assertEqual(self.hook("Edit", "b.tex")[0], 0)
                self.later(40)
        self.patch("fetch_updates", lambda pid: self.ol.updates())
        self.ol.zip_error = None
        self.sync()
        self.patch("fetch_updates", fail)
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)  # it is here now

    def test_an_answer_without_history_is_mentioned_and_keeps_the_block(self):
        self.ol.zip_error = cli.RateLimited(60)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        for answer, note in (({"updates": []}, "no history for this project"),
                             ({"changes": self.ol.updates()["updates"]}, "no list of updates"),
                             ({"updates": None}, "no list of updates")):
            with self.subTest(answer=answer):
                self.patch("fetch_updates", lambda pid, answer=answer: answer)
                self.later(5)
                code, text = self.hook("Edit", "main.tex")
                self.assertEqual(code, 2)
                self.assertIn("main.tex changed on Overleaf, and that version is not here yet", text)
                self.later(5)
                code, text = self.hook("Edit", "b.tex")
                self.assertEqual(code, 0)
                self.assertIn(note, text)

    def test_a_remembered_change_that_dropbox_delivered_does_not_block(self):
        self.ol.zip_error = cli.RateLimited(60)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

        def offline(pid):
            raise cli.NetworkUnavailable("offline")
        self.patch("fetch_updates", offline)
        self.later(900)
        self.append("main.tex", "WEB")
        self.later(3600)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_the_block_ends_once_dropbox_has_delivered_the_web_edit(self):
        self.ol.zip_error = RuntimeError("HTTP 500")
        self.later(900)
        self.append("main.tex", "WEB")
        self.later(3600)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_an_old_web_edit_that_never_arrived_still_blocks(self):
        self.ol.zip_error = RuntimeError("HTTP 500")
        self.later(3600)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

    def test_a_local_save_soon_after_the_web_edit_does_not_end_the_block(self):
        self.ol.zip_error = RuntimeError("HTTP 500")
        self.later(100)
        self.append("main.tex", "LOCAL")
        self.later(100)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

    def test_a_call_that_waited_for_a_failed_one_checks_for_itself(self):
        real = cli._file_lock
        self.patch("_file_lock", lambda name, timeout: contextlib.nullcontext("waited")
                   if name.startswith("sync-") else real(name, timeout))

        def expired(pid):
            raise cli.AuthExpired("log in again")
        self.patch("fetch_updates", expired)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

    def test_file_missing_from_the_download_holds_the_version(self):
        before = self.version()
        self.ol.missing_in_zip = {"main.tex"}
        self.assertIn("not landed: main.tex", self.sync())
        self.assertEqual(self.version(), before)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.later(60)
        self.ol.missing_in_zip = set()
        self.sync()
        self.assertIn("WEB", self.read("main.tex"))
        self.assertEqual(self.version(), self.ol.version)

    def test_who_reads_the_outdated_file_is_told(self):
        outdated = "main.tex changed on Overleaf, and that version is not here yet: it "
        self.ol.missing_in_zip = {"main.tex"}
        self.assertIn(outdated + "was missing from Overleaf's download", self.hook("Read", "main.tex")[1])
        self.later(cli.BEING_EDITED_SECONDS)
        self.assertEqual(self.hook("Read", "b.tex"), (0, ""))
        self.later(40)
        self.assertIn(outdated, self.hook("Bash", command="grep -rn intro .")[1])
        self.later(40)
        self.ol.zip_error = cli.RateLimited(60)
        self.assertIn(outdated + "could not be downloaded", self.hook("Read", "main.tex")[1])
        self.later(900)
        self.append("main.tex", "WEB")  # by Dropbox
        self.later(1800)
        self.assertNotIn(outdated, self.hook("Read", "main.tex")[1])

    def test_who_reads_it_a_moment_after_another_file_is_told_too(self):
        self.later(cli.BEING_EDITED_SECONDS)
        self.ol.zip_error = cli.NetworkUnavailable("timed out")
        self.assertIn("timed out", self.hook("Read", "b.tex")[1])
        self.later(8)
        self.assertIn("main.tex changed on Overleaf, and that version is not here yet: it could not be downloaded",
                      self.hook("Read", "main.tex")[1])
        self.assertEqual(self.hook("Read", "b.tex"), (0, ""))

    def test_file_missing_from_every_download_is_reported_and_given_up(self):
        self.ol.missing_in_zip = {"main.tex"}
        for _ in range(4):  # an agent that tries again at once
            self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
            self.later(4)
        self.assertNotEqual(self.version(), self.ol.version)
        self.later(cli.MISSING_GIVE_UP_SECONDS)
        self.sync()
        self.assertEqual(self.version(), self.ol.version)
        self.assertIn("5 downloads in a row", "".join(self.report["warnings"]))

    def test_file_missing_from_the_download_that_dropbox_brought_is_not_blocked(self):
        self.ol.missing_in_zip = {"main.tex"}
        self.later(900)
        self.append("main.tex", "WEB")
        self.later(3600)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_every_file_that_cannot_be_written_is_named(self):
        for i in range(8):   # new files: not tried again
            self.ol.web(f"tables/t{i}.tex", "x\n")
        self.later(cli.BEING_EDITED_SECONDS)
        self.patch("_write_file", mock.Mock(side_effect=PermissionError(13, "Permission denied")))
        note = self.hook("Read", "b.tex")[1]
        for i in range(8):
            self.assertIn(f"tables/t{i}.tex", note)

    def test_one_unwritable_file_does_not_stop_the_others(self):
        self.ol.web_append("b.tex", "WEB-B")
        self.ol.docs = {p: self.ol.docs[p] for p in ("b.tex", "main.tex", "refs.bib")}
        real = cli._replace_with_retry

        def replace(src, dst):
            if pathlib.Path(dst) == self.folder / "b.tex":
                raise PermissionError(errno.EACCES, "Access is denied", str(dst))
            real(src, dst)
        self.patch("_replace_with_retry", replace)
        status = self.sync()
        self.assertIn("WEB", self.read("main.tex"))
        self.assertIn("could not be written here", self.report["failed"]["b.tex"][0])
        self.assertIn("not landed: b.tex", status)
        self.assertNotEqual(self.version(), self.ol.version)
        code, text = self.hook("Edit", "b.tex")
        self.assertEqual(code, 2)
        self.assertIn("could not be written here", text)
        cli._replace_with_retry = real
        self.later(60)
        self.sync()
        self.assertIn("WEB-B", self.read("b.tex"))
        self.assertEqual(self.version(), self.ol.version)

    def test_a_file_that_stays_unwritable_is_not_backed_up_again_and_again(self):
        real = cli._replace_with_retry

        def replace(src, dst):
            if pathlib.Path(dst).parent == self.folder:
                raise PermissionError(errno.EACCES, "Access is denied", str(dst))
            real(src, dst)
        self.patch("_replace_with_retry", replace)
        for _ in range(3):
            code, text = self.hook("Edit", "main.tex")
            self.assertEqual(code, 2)
            self.assertNotIn("Previous local versions", text)
            self.later(10)
        self.assertEqual(self.aside("backups"), [])
        self.patch("_replace_with_retry", real)
        self.sync()
        self.assertEqual(self.aside("backups"), ["intro\n"])

    def test_a_figure_that_cannot_be_written_does_not_hold_the_version(self):
        self.ol.web("fig.pdf", "v1")
        self.sync()
        self.later(600)
        self.ol.web("fig.pdf", "v2")
        real = cli._replace_with_retry

        def replace(src, dst):
            if pathlib.Path(dst) == self.folder / "fig.pdf":
                raise PermissionError(errno.EACCES, "Access is denied", str(dst))
            real(src, dst)
        self.patch("_replace_with_retry", replace)
        self.sync()
        self.assertEqual(self.version(), self.ol.version)
        self.assertIn("fig.pdf could not be written", "\n".join(cli._refresh_texts(self.folder, self.report)))

    def test_a_failed_backup_is_not_called_a_failed_write_of_the_file(self):
        def refuse(*a):
            raise PermissionError(errno.EPERM, "Operation not permitted")
        self.patch("_save_aside", refuse)
        self.sync()
        text = "\n".join(cli._refresh_texts(self.folder, self.report))
        self.assertIn("main.tex was not pulled, because the backup of the local file could not be saved in "
                      f"{self.data}", text)
        self.assertNotIn("WEB", self.read("main.tex"))

    def test_a_damaged_file_in_the_download_does_not_stop_the_others(self):
        self.append("b.tex", "UNSENT")
        self.later(1200)
        self.ol.web_append("b.tex", "WEB-B")
        self.ol.web_append("refs.bib", "WEB-R")
        self.later(cli.BEING_EDITED_SECONDS)
        whole = self.ol.zip

        def damaged(pid):
            data = bytearray(whole())
            data[data.index(b"r\nWEB-R")] ^= 1
            return bytes(data)
        self.patch("download_zip", damaged)
        self.assertIn("refs.bib was damaged", self.hook("Read", "main.tex")[1])
        self.assertIn("WEB-B", self.read("b.tex"))
        self.assertNotEqual(self.version(), self.ol.version)
        self.later(5)
        code, text = self.hook("Edit", "refs.bib")
        self.assertEqual(code, 2)
        self.assertIn("it was damaged in Overleaf's download", text)
        self.later(5)
        code, text = self.hook("Edit", "b.tex")  # its unsent text was replaced
        self.assertEqual(code, 2)
        self.assertIn("backups", text)
        self.patch("download_zip", lambda pid: whole())
        self.later(5)
        self.sync()
        self.assertIn("WEB-R", self.read("refs.bib"))
        self.assertEqual(self.version(), self.ol.version)

    def test_full_disk_stops_the_pull_and_keeps_the_version(self):
        def replace(src, dst):
            raise OSError(errno.ENOSPC, "No space left on device", str(dst))
        before = self.version()
        self.patch("_replace_with_retry", replace)
        with self.assertRaises(OSError):
            self.sync()
        self.assertEqual(self.version(), before)


class FirstSyncWithoutDownloadTests(SimTest):
    """The folder was never synced, and the zip does not arrive."""

    def setUp(self):
        super().setUp()
        for path, text in self.FILES.items():
            self.ol.web(path, text)
            self.later(600)
            self.save(path, text)  # delivered by Dropbox
        self.later(3600)

    def test_a_fresh_web_edit_stops_a_write_to_that_file_only(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(300)
        for error in (cli.DownloadTooSlow("too slow"), cli.RateLimited(60), RuntimeError("HTTP 500")):
            with self.subTest(error=error):
                self.ol.zip_error = error
                code, text = self.hook("Edit", "main.tex")
                self.assertEqual(code, 2, text)
                self.assertIn("main.tex changed on Overleaf, and that version is not here yet", text)
                self.assertEqual(self.hook("Edit", "b.tex")[0], 0)
                self.later(5)

    def test_our_own_last_save_is_no_web_edit(self):
        self.append("main.tex", "LOCAL")
        self.later(10)
        self.dropbox("main.tex")
        self.later(60)
        self.ol.zip_error = RuntimeError("HTTP 500")
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)


class InterruptedPullTests(SimTest):
    def setUp(self):
        super().setUp()
        self.synced()
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        self.names = {p.name for p in self.folder.iterdir()}

    def interrupt(self, error):
        def replace(src, dst):
            if pathlib.Path(dst).parent == self.folder:
                raise error
            real(src, dst)
        real = cli._replace_with_retry
        self.patch("_replace_with_retry", replace)
        with self.assertRaises(type(error)):
            self.sync()
        self.patch("_replace_with_retry", real)

    def test_a_pull_killed_after_a_file_was_replaced_is_not_silent(self):
        self.append("main.tex", "UNSENT")
        self.later(1200)
        self.ol.web_append("main.tex", "WEB-2")
        self.later(20)
        real = cli._write_file

        def killed_after(*args):
            real(*args)
            raise KeyboardInterrupt
        self.patch("_write_file", killed_after)
        with self.assertRaises(KeyboardInterrupt):
            self.sync()
        self.patch("_write_file", real)
        self.assertNotIn("UNSENT", self.read("main.tex"))
        self.later(60)
        command = f"cat > '{self.folder / 'main.tex'}' <<'X'\nold text\nX"
        code, text = self.hook("Bash", command=command)
        self.assertEqual(code, 2)
        self.assertIn("it held a local save that Overleaf had not received", text)
        self.assertIn("web edits were pulled into main.tex earlier", text)

    def test_a_file_that_was_not_replaced_is_not_said_to_be(self):
        self.append("main.tex", "UNSENT")
        self.later(1200)
        self.ol.web_append("main.tex", "WEB-2")
        self.later(20)
        real = cli._write_file
        self.patch("_write_file", mock.Mock(side_effect=PermissionError(errno.EACCES, "denied")))
        command = f"cat > '{self.folder / 'main.tex'}' <<'X'\nold text\nX"
        code, text = self.hook("Bash", command=command)
        self.assertEqual(code, 2)
        self.assertIn("could not be written here", text)
        self.assertNotIn("just pulled into", text)
        self.assertNotIn("had not received", text)
        self.assertEqual(cli._pending(cli._replaced_file(), PID), {})
        self.patch("_write_file", real)

    def test_ctrl_c_leaves_no_temp_file_in_the_project(self):
        self.interrupt(KeyboardInterrupt())
        self.assertEqual({p.name for p in self.folder.iterdir()}, self.names)

    def test_what_a_killed_pull_leaves_is_hidden_and_removed_by_the_next(self):
        with mock.patch.object(pathlib.Path, "unlink", lambda *a, **k: None):  # killed: no clean-up
            self.interrupt(KeyboardInterrupt())
        left, = {p.name for p in self.folder.iterdir()} - self.names
        self.assertTrue(left.startswith(".main.tex.tmp-"), left)
        os.utime(self.folder / left, (self.clock.now, self.clock.now))
        self.sync()   # that pull could still be running
        self.assertIn("WEB", self.read("main.tex"))
        self.assertIn(left, {p.name for p in self.folder.iterdir()})
        self.later(700)
        self.ol.web_append("main.tex", "MORE")
        self.later(60)
        self.sync()
        self.assertIn("MORE", self.read("main.tex"))
        self.assertEqual({p.name for p in self.folder.iterdir()}, self.names)


class FailedFullComparisonTests(SimTest):
    """All files have to be compared, and the download fails."""

    def after_a_long_gap(self):
        self.synced()
        self.ol.web_append("main.tex", "WEB")
        for i in range(30):
            self.later(400)
            self.ol.web("refs.bib", f"r{i}\n")
        self.later(5)

    def before_the_first_sync(self):
        for path, text in self.FILES.items():
            self.ol.web(path, text)
        self.later(600)
        for path, text in self.FILES.items():
            self.save(path, text)
        self.later(3600)
        self.ol.web_append("main.tex", "WEB")
        self.later(60)

    def test_after_a_long_gap_any_file_may_be_outdated(self):
        self.after_a_long_gap()
        for error in (cli.RateLimited(60), cli._too_slow(PID)):
            self.ol.zip_error = error
            code, text = self.hook("Edit", "main.tex")
            self.assertEqual(code, 2)
            self.assertIn("It is not known whether main.tex is up to date", text)
            self.assertIn("refs.bib changed on Overleaf", self.hook("Edit", "refs.bib")[1])
            self.assertEqual(self.hook("Read", "main.tex")[0], 0)
            self.later(40)
        self.ol.zip_error = None
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)  # pulled now: read it again
        self.assertIn("WEB", self.read("main.tex"))
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))

    def test_after_a_long_gap_a_file_saved_since_is_not_blocked(self):
        self.after_a_long_gap()
        self.append("main.tex", "LOCAL")
        self.ol.zip_error = cli.RateLimited(60)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_a_history_that_reaches_back_far_enough_names_the_files(self):
        self.synced()
        self.ol.web_append("b.tex", "WEB")
        self.sync()
        self.later(60)
        self.ol.web_append("main.tex", "WEB")  # one entry with the edit before
        page = {"updates": self.ol.updates()["updates"][:1]}
        self.patch("fetch_updates", lambda pid: page)
        self.ol.zip_error = cli.RateLimited(60)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.save("new.tex", "x\n", ago=9000)
        self.assertEqual(self.hook("Edit", "new.tex")[0], 0)

    def test_first_sync_blocks_the_file_the_history_names(self):
        self.before_the_first_sync()
        self.ol.zip_error = cli.RateLimited(60)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("main.tex changed on Overleaf, and that version is not here yet", text)
        self.later(5)
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0)

    def test_first_sync_that_is_too_slow_for_the_hook_blocks(self):
        self.before_the_first_sync()
        self.save("old.tex", "x\n", ago=90000)
        self.ol.zip_error = cli._too_slow(PID)
        code, text = self.hook("Edit", "old.tex")
        self.assertEqual(code, 2)
        self.assertIn("by hand; it has no time limit", text)
        self.assertNotIn("allowed without a refresh", text)
        self.ol.zip_error = None
        self.sync()
        self.assertEqual(self.hook("Edit", "old.tex")[0], 0)


class UnsentLocalEditTests(SimTest):
    def setUp(self):
        super().setUp()
        self.synced()

    def test_file_unchanged_on_overleaf_is_not_pulled_over_a_local_edit(self):
        # Overleaf shows web changes less than five minutes apart as one
        # update, so an already pulled file is listed again with the next.
        self.ol.web_append("main.tex", "web1")
        self.later(20)
        self.hook("Read", "main.tex")
        self.later(10)
        self.append("main.tex", "LOCAL")
        self.later(60)
        self.ol.web_append("b.tex", "web2")
        self.later(5)
        self.assertIn("main.tex", self.ol.updates()["updates"][0]["pathnames"])
        self.hook("Read", "b.tex")
        self.assertIn("LOCAL", self.read("main.tex"))
        self.assertIn("web2", self.read("b.tex"))

    def test_a_later_comment_does_not_pull_over_a_local_edit(self):
        self.ol.web_append("main.tex", "web1")
        self.later(20)
        self.hook("Read", "main.tex")
        self.later(10)
        self.append("main.tex", "LOCAL")
        self.later(3000)
        self.ol.web_comment()
        self.hook("Read", "b.tex")
        self.assertIn("LOCAL", self.read("main.tex"))

    def test_replaced_unsent_edit_is_named_and_stops_the_next_write_once(self):
        self.append("main.tex", "UNSENT")
        self.later(1200)
        self.ol.web_append("main.tex", "WEB")
        self.later(20)
        code, text = self.hook("Read", "main.tex")
        self.assertEqual(code, 0)
        self.assertIn("it held a local save that Overleaf had not received", text)
        self.assertEqual([t for t in self.aside("backups") if "UNSENT" in t], ["intro\nUNSENT\n"])
        self.later(10)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("backups", text)
        self.later(10)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_a_block_names_a_replaced_edit_once(self):
        for rel in ("main.tex", "b.tex"):
            self.append(rel, "UNSENT")
        self.later(1200)
        for rel in ("main.tex", "b.tex"):
            self.ol.web_append(rel, "WEB")
        self.later(120)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertEqual(text.count("main.tex was changed on both sides"), 1, text)
        self.assertIn("blocked once so that this is not missed", text)
        self.assertEqual(text.count("b.tex was changed on both sides"), 1, text)

    def test_a_second_pull_does_not_cancel_the_block(self):
        for force in (False, True):
            with self.subTest(force=force):
                self.append("main.tex", "UNSENT")
                self.later(2400)
                self.ol.web_append("main.tex", "WEB")
                self.later(5)
                self.hook("Read", "main.tex", session="s1")
                self.later(400)
                self.ol.web_append("main.tex", "WEB again")
                self.later(5)
                if force:
                    self.sync(force=True)
                else:
                    self.assertIn("pulled newer", self.hook("Read", "main.tex", session="s2")[1])
                self.later(5)
                code, text = self.hook("Edit", "main.tex", session="s2")
                self.assertEqual(code, 0 if force else 2)
                if not force:
                    copy = pathlib.Path(text.split("local text is saved at ")[1].split(". Compare")[0])
                    self.assertIn("UNSENT", copy.read_text())
                self.later(5)
                self.assertEqual(self.hook("Edit", "main.tex", session="s2")[0], 0)
                self.later(2400)

    def test_an_edit_that_did_arrive_is_not_called_unsent(self):
        self.append("main.tex", "SENT")
        self.later(60)
        self.dropbox("main.tex")
        self.later(1200)
        self.ol.web_append("main.tex", "WEB")
        self.later(20)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("pulled newer Overleaf content into main.tex", text)
        self.assertNotIn("had not received", text)
        self.later(10)
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))

    def test_a_latin_1_file_that_did_arrive_is_not_called_unsent(self):
        def save(text):
            (self.folder / "refs.bib").write_bytes(text.encode("latin-1"))
            os.utime(self.folder / "refs.bib", (self.clock.now, self.clock.now))
        for second in (None, "M\xfcller\nG\xf3mez\n"):
            with self.subTest(second=second):
                save("M\xfcller\n")
                self.later(5)
                if second:
                    save(second)
                self.ol.upload("refs.bib", "M\xfcller\n")
                self.later(60)
                self.assertEqual(self.hook("Read", "refs.bib"), (0, ""))
                self.later(300)
                self.ol.web_append("refs.bib", "WEB")
                self.later(60)
                text = self.hook("Read", "refs.bib")[1]
                self.assertIn("pulled newer Overleaf content into refs.bib", text)
                self.assertEqual("refs.bib was changed on both sides" in text, bool(second))
                self.assertEqual(self.hook("Edit", "refs.bib")[0], 2 if second else 0)
                self.later(3600)

    def test_the_first_of_two_quick_saves_does_not_prove_that_the_second_arrived(self):
        """The first reaches Overleaf after the second was written here, and
        the second is still on its way when somebody edits the file there."""
        for how in ("Dropbox is slow", "Dropbox is off", "Dropbox is off, seen before",
                    "Dropbox is off, left the history page", "Dropbox is off, one entry with an earlier save"):
            with self.subTest(how):
                off = "off" in how
                if "one entry" in how:
                    self.append("b.tex", "OURS")
                    self.dropbox("b.tex")
                self.append("main.tex", "FIRST")
                first = self.read("main.tex")
                self.later(4)
                self.append("main.tex", "SECOND")
                self.later(2)
                self.ol.upload("main.tex", first)
                if "seen" in how or "left" in how:
                    self.later(60)
                    self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
                for n in range(26 if "left" in how else 0):
                    self.later(400)
                    self.ol.web_append("b.tex", f"w{n}")
                    if n == 15:
                        self.sync()
                self.later(7200 if off else 14)
                self.ol.web_append("main.tex", "WEB")
                self.later(120 if off else 16)
                text = self.hook("Read", "main.tex")[1]
                self.assertIn("main.tex was changed on both sides: it held a local save", text)
                self.assertIn(first + "SECOND\n", self.aside("backups"))
                self.later(5)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
                self.later(5)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
                self.later(3600)
                self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_a_web_edit_that_our_other_computer_has_and_this_one_not_is_pulled(self):
        """Overleaf holds the text of a save of ours, but not of one made here."""
        for seen in (False, True):
            with self.subTest(seen=seen):
                self.append("main.tex", "FIRST")
                first = self.read("main.tex")
                self.later(4)
                self.append("main.tex", "SECOND")
                self.later(2)
                self.ol.upload("main.tex", first)
                if seen:
                    self.later(60)
                    self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
                self.ol.web_append("main.tex", "WEB")
                self.later(200)
                self.ol.upload("main.tex", self.ol.docs["main.tex"] + "LAPTOP\n")
                self.later(20)
                text = self.hook("Read", "main.tex")[1]
                self.assertIn("main.tex was changed on both sides: it held a local save", text)
                self.assertEqual(self.read("main.tex"), first + "WEB\nLAPTOP\n")
                self.later(5)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
                self.later(3600)

    def test_a_save_of_ours_may_have_arrived_when_the_history_does_not_show_its_text(self):
        self.append("main.tex", "SENT")
        self.later(10)
        self.dropbox("main.tex")
        self.later(1200)
        self.ol.web_append("main.tex", "WEB")
        self.later(20)
        self.ol.has_diff = False
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("the one of main.tex may hold edits", text)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_text_that_was_there_before_a_save_from_our_other_computer_is_not_called_unsent(self):
        for delivered in (True, False):  # by Dropbox, or written here
            with self.subTest(delivered=delivered):
                if delivered:
                    self.ol.web_append("main.tex", "WEB-1")
                    self.later(900)
                    self.save("main.tex", self.ol.docs["main.tex"])
                else:
                    self.append("main.tex", "HERE")
                    self.later(5)
                    self.dropbox("main.tex")
                for line in ("LAPTOP-1", "LAPTOP-2"):  # Dropbox lags here
                    self.later(200)
                    self.ol.upload("main.tex", self.ol.docs["main.tex"] + line + "\n")
                self.later(60)
                self.ol.web_append("main.tex", "WEB-2")
                self.later(20)
                text = self.hook("Read", "main.tex")[1]
                self.assertIn("pulled newer Overleaf content into main.tex", text)
                self.assertNotIn("had not received", text)
                self.later(3600)

    def test_an_edit_that_arrived_before_the_history_page_is_not_called_unsent(self):
        self.append("main.tex", "LOCAL")
        self.later(10)
        self.dropbox("main.tex")
        self.later(60)
        self.sync()
        for i in range(30):
            self.later(400)
            self.ol.web_append("b.tex", f"w{i}")
            if i % 10 == 9:
                self.sync()
        self.ol.web_append("main.tex", "WEB")
        self.later(60)
        self.assertNotIn("had not received when", self.hook("Read", "main.tex")[1])
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_saves_that_overleaf_stored_as_one_are_not_called_unsent(self):
        # Overleaf may keep only the time of the first of several quick saves.
        self.append("main.tex", "SENT-1")
        self.later(3)
        self.dropbox("main.tex")
        first = self.ol.log[-1]["ts"]
        self.later(40)
        self.append("main.tex", "SENT-2")
        self.later(3)
        self.dropbox("main.tex")
        self.ol.log[-1]["ts"] = first
        self.later(300)
        self.ol.web_append("main.tex", "WEB")
        self.later(20)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("pulled newer Overleaf content into main.tex", text)
        self.assertNotIn("it held a local save", text)
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))

    def test_a_copy_that_dropbox_delivered_is_not_called_unsent(self):
        self.ol.web_append("main.tex", "WEB-1")
        self.later(900)
        self.save("main.tex", self.ol.docs["main.tex"])  # by Dropbox, no probe yet
        self.later(1200)
        self.ol.web_append("main.tex", "WEB-2")
        self.later(20)
        self.assertNotIn("it held a local save", self.hook("Read", "main.tex")[1])

    def test_a_file_that_arrived_by_a_file_operation_is_not_called_unsent(self):
        """A new, renamed or restored file is not listed among the edited ones."""
        def ours(path):
            self.save(path, "one\n")
            self.later(5)
            self.dropbox(path)

        def added(path):
            self.ol.web(path, "one\n")

        def renamed(path):
            self.ol.web("old.tex", "one\n")
            self.ol.web_rename("old.tex", path)

        def restored(path):
            self.ol.web(path, "zero\n")
            self.ol.web_restore(path, "one\n")
        for how in (ours, added, renamed, restored):
            with self.subTest(how=how.__name__):
                path = f"{how.__name__}.tex"
                how(path)
                self.later(900)
                self.save(path, "one\n", ago=0 if how is not ours else 900)  # by Dropbox
                self.later(900)
                self.ol.web_append(path, "two")
                self.later(100)
                text = self.hook("Read", path)[1]
                self.assertIn(f"pulled newer Overleaf content into {path}", text)
                self.assertNotIn("changed on both sides", text)
                self.later(5)
                self.assertEqual(self.hook("Edit", path), (0, ""))
                self.later(900)

    def test_a_project_that_came_here_as_a_whole_holds_no_unsent_edits(self):
        """An invitation was accepted, or Dropbox linked later: every file has
        the time of that delivery, and nobody ever saved one here."""
        for old_version in (False, True):
            with self.subTest(old_version=old_version):
                for path in self.FILES:
                    self.ol.web(path, "One. Two.\n")
                self.later(7 * 86400)
                for path in self.FILES:
                    self.save(path, "One. Two.\n")
                cli._extracted_file().unlink(missing_ok=True)
                cli._probed_file().unlink(missing_ok=True)
                cli.VERSIONS_FILE.write_text(json.dumps({PID: self.ol.version} if old_version else {}))
                self.later(3600)
                self.append("b.tex", "UNSENT")  # Dropbox is off by now
                self.later(86400)
                self.ol.web("main.tex", "One.\n")
                self.ol.web_append("b.tex", "WEB")
                self.later(600)
                self.ol.web("main.tex", "One. Three.\n")
                self.later(300)
                text = self.hook("Read", "main.tex")[1]
                self.assertIn("pulled newer Overleaf content into b.tex, main.tex", text)
                self.assertIn("b.tex was changed on both sides: it held a local save", text)
                self.assertNotIn("main.tex was changed on both sides", text)
                self.later(5)
                self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))
                self.assertEqual(self.hook("Edit", "b.tex")[0], 2)
                self.later(3600)

    def test_without_an_answer_of_the_history_the_first_sync_warns(self):
        self.save("main.tex", "intro\nMAYBE UNSENT\n")
        cli._extracted_file().unlink()
        cli.VERSIONS_FILE.write_text(json.dumps({}))
        self.later(3600)
        self.ol.web_append("main.tex", "WEB")
        self.later(300)
        self.ol.has_diff = False
        self.assertIn("main.tex was changed on both sides", self.hook("Read", "main.tex")[1])

    def test_an_edit_on_top_of_our_own_pull_is_known_to_be_unsent(self):
        # The web edits are less than five minutes apart, so Overleaf shows
        # them as one update that began before the local save.
        self.ol.web_append("main.tex", "WEB-1")
        self.later(20)
        self.hook("Read", "main.tex")
        self.later(45)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.later(2)
        self.append("main.tex", "UNSENT")
        self.later(45)
        self.ol.web_append("main.tex", "WEB-2")
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("it held a local save that Overleaf had not received", text)

    def test_an_edit_long_after_our_pull_is_known_to_be_unsent(self):
        self.ol.web_append("main.tex", "WEB-1")
        self.later(20)
        self.hook("Read", "main.tex")
        self.later(60)
        self.append("main.tex", "UNSENT")
        self.later(500)
        self.ol.web_append("main.tex", "WEB-2")
        self.later(5)
        self.assertIn("it held a local save that Overleaf had not received", self.hook("Read", "main.tex")[1])

    def test_when_in_doubt_the_note_says_so(self):
        self.ol.web_append("main.tex", "WEB-1")
        self.later(300)
        self.save("main.tex", "neither\n")  # delivered by Dropbox, or edited here?
        self.later(400)
        self.ol.web_append("main.tex", "WEB-2")
        self.later(5)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("the one of main.tex may hold edits", text)
        self.assertNotIn("changed on both sides", text)

    def test_a_save_from_our_other_computer_does_not_prove_that_this_one_arrived(self):
        self.append("main.tex", "UNSENT")  # Dropbox is off here
        self.later(1200)
        self.ol.upload("main.tex", "intro\nLAPTOP\n")
        self.later(60)
        self.assertIn("the one of main.tex may hold edits", self.hook("Read", "main.tex")[1])
        self.assertIn("intro\nUNSENT\n", self.aside("backups"))

    def test_every_replaced_file_that_may_have_held_edits_is_named(self):
        names = [f"section{i}.tex" for i in range(8)]
        for name in names:
            self.ol.web(name, "x\n")
        self.later(600)
        self.sync()
        self.later(600)
        for name in names:
            self.ol.web_append(name, "WEB")
        self.later(60)
        for name in names:
            self.append(name, "UNSENT")
        self.later(120)
        text = self.hook("Read", "main.tex")[1]
        for name in names:
            self.assertIn(name, text)

    def test_a_kept_file_is_kept_again_when_the_web_changes_it(self):
        self.append("main.tex", "UNSENT")
        self.later(60)
        cli.VERSIONS_FILE.write_text(json.dumps({}))  # first sync on this machine
        cli._extracted_file().unlink()
        self.assertIn("kept 1 newer local", self.sync())
        self.later(60)
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        self.hook("Read", "main.tex")
        self.assertIn("UNSENT", self.read("main.tex"))
        self.assertTrue(any("WEB" in t for t in self.aside("conflicts")))
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("Conflict: main.tex differs", text)

    def test_a_conflict_whose_copy_cannot_be_saved_still_stops_a_write(self):
        self.append("main.tex", "UNSENT")
        self.later(7200)
        cli.VERSIONS_FILE.write_text(json.dumps({}))
        cli._extracted_file().unlink()
        real = cli._save_aside

        def full(*a):
            raise OSError(errno.ENOSPC, "No space left on device")
        self.patch("_save_aside", full)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("Overleaf's version could not be saved in", text)
        self.assertIn("UNSENT", self.read("main.tex"))
        cli._save_aside = real
        self.later(5)
        self.assertIn("Conflict: main.tex differs", self.hook("Edit", "main.tex")[1])

    def test_the_same_conflict_is_not_raised_twice(self):
        self.append("main.tex", "UNSENT")
        self.later(60)
        cli.VERSIONS_FILE.write_text(json.dumps({}))
        cli._extracted_file().unlink()
        self.sync()
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.later(60)
        cli.VERSIONS_FILE.write_text(json.dumps({}))  # any later full comparison
        self.sync()
        self.assertEqual(self.report["conflicts"], {})
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.assertEqual(len(self.aside("conflicts")), 1)

    def test_local_delete_is_not_undone_by_a_full_pull(self):
        (self.folder / "b.tex").unlink()
        cli.VERSIONS_FILE.write_text(json.dumps({}))
        self.sync()
        self.assertIsNone(self.read("b.tex"))
        self.sync(force=True)
        self.assertEqual(self.read("b.tex"), "b\n")

    def test_local_delete_is_not_undone_after_other_files_were_pulled(self):
        self.ol.web_append("main.tex", "WEB")
        self.sync()
        self.later(60)
        (self.folder / "b.tex").unlink()
        cli.VERSIONS_FILE.write_text(json.dumps({}))
        self.sync()
        self.assertIsNone(self.read("b.tex"))

    def test_a_save_during_the_pull_is_not_lost(self):
        self.ol.web_append("main.tex", "WEB")
        real = cli._save_aside

        def slow_backup(*args):
            out = real(*args)
            self.append("main.tex", "SAVED MEANWHILE")
            return out
        self.patch("_save_aside", slow_backup)
        before = self.version()
        self.sync()
        self.assertIn("SAVED MEANWHILE", self.read("main.tex"))
        self.assertEqual(self.report["protected"], ["main.tex"])
        self.assertEqual(self.version(), before)


class OneFileCannotBeSavedTests(SimTest):
    """The others are pulled and checked all the same, also on a first sync."""
    FILES = {"a.tex": "a\n", "fig.pdf": "v1\n", "main.tex": "intro\n", "z.tex": "z\n"}

    def setUp(self):
        super().setUp()
        self.synced()

    def first_sync(self):
        cli.VERSIONS_FILE.write_text(json.dumps({}))
        cli._extracted_file().unlink()

    def fail_for(self, code, *names):
        def replace(src, dst):
            if any(n in pathlib.Path(dst).as_posix() for n in names):
                raise OSError(code, os.strerror(code), str(dst))
            real(src, dst)
        real = cli._replace_with_retry
        self.patch("_replace_with_retry", replace)

    def test_a_conflict_copy(self):
        for first in (True, False):
            with self.subTest(first=first):
                if first:
                    self.first_sync()
                self.later(3600)
                for name in ("a.tex", "main.tex", "z.tex"):
                    self.ol.web_append(name, f"WEB-{first}")
                self.later(600 if first else 60)
                self.append("a.tex", "LOCAL")  # kept on a first sync, else just saved
                self.later(120 if first else 5)
                self.fail_for(errno.EACCES, "/conflicts/")
                code, text = self.hook("Edit", "a.tex")
                self.assertEqual(code, 2)
                self.assertIn(f"could not be saved in {self.data / 'conflicts'}", text)
                self.assertIn("LOCAL", self.read("a.tex"))
                self.assertIn(f"WEB-{first}", self.read("main.tex"))
                self.assertIn(f"WEB-{first}", self.read("z.tex"))
                self.hook("Edit", "main.tex")  # names what was replaced, once
                self.later(10)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
                self.assertEqual(self.hook("Edit", "a.tex")[0], 2)  # until it can be saved

    def test_full_disk_with_room_for_the_text_files(self):
        for first in (True, False):
            with self.subTest(first=first):
                if first:
                    self.first_sync()
                before = self.version()
                self.ol.web("fig.pdf", f"v2-{first}\n")
                self.ol.web_append("main.tex", f"WEB-{first}")
                self.later(600)
                self.fail_for(errno.ENOSPC, "fig.pdf")
                self.assertEqual(self.hook("Edit", "main.tex")[0], 2)  # pulled just now
                self.assertIn(f"WEB-{first}", self.read("main.tex"))
                self.assertEqual(self.version(), before)
                self.later(5)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_full_disk_blocks_what_did_not_land(self):
        self.first_sync()
        self.ol.web_append("main.tex", "WEB")
        self.later(600)
        self.fail_for(errno.ENOSPC, "main.tex")
        for _ in range(3):
            code, text = self.hook("Edit", "main.tex")
            self.assertEqual(code, 2)
            self.assertIn("that version is not here yet", text)
            self.assertEqual(self.hook("Edit", "z.tex")[0], 0)
            self.later(10)


class HeldVersionTests(SimTest):
    """main.tex is up to date here, but the version is held back for another
    file. A save of main.tex that Dropbox has not uploaded yet stays."""

    def setUp(self):
        super().setUp()
        self.synced()

    def hold(self):
        """refs.bib does not arrive."""
        self.ol.web_append("refs.bib", "WEB-R")
        self.ol.missing_in_zip = {"refs.bib"}
        self.later(cli.BEING_EDITED_SECONDS)

    def assert_unsent_edit_stays(self):
        self.append("main.tex", "UNSENT")
        text = self.read("main.tex")
        for _ in range(2):
            self.later(40)
            self.assertNotIn("main.tex", self.hook("Read", "b.tex")[1])
            self.assertEqual(self.read("main.tex"), text)
        self.assertNotEqual(self.version(), self.ol.version)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_after_a_pull(self):
        self.ol.web_append("main.tex", "WEB")
        self.hold()
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertIn("WEB", self.read("main.tex"))
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.assert_unsent_edit_stays()

    def test_after_a_pull_over_a_save_of_ours(self):
        self.append("main.tex", "OURS")
        self.later(5)
        self.dropbox("main.tex")
        self.later(400)
        self.ol.web_append("main.tex", "WEB")
        self.hold()
        self.hook("Read", "main.tex")
        self.later(5)
        self.assert_unsent_edit_stays()

    def test_after_a_save_of_ours_arrived(self):
        self.ol.web_append("main.tex", "WEB")
        self.hold()
        self.hook("Read", "main.tex")
        self.later(5)
        self.append("main.tex", "OURS")
        self.later(5)
        self.dropbox("main.tex")
        self.later(40)
        self.hook("Read", "b.tex")
        self.later(400)
        self.assert_unsent_edit_stays()

    def test_after_the_first_of_two_quick_saves_arrived(self):
        self.ol.web_append("main.tex", "WEB")
        self.hold()
        self.hook("Read", "main.tex")
        self.later(400)
        self.append("main.tex", "FIRST")
        first = self.read("main.tex")
        self.later(4)
        self.append("main.tex", "SECOND")
        self.later(2)
        self.ol.upload("main.tex", first)
        for _ in range(3):
            self.later(40)
            self.assertNotIn("main.tex", self.hook("Read", "b.tex")[1])
            self.assertEqual(self.read("main.tex"), first + "SECOND\n")
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_a_web_edit_after_the_pull_is_still_noticed(self):
        self.ol.web_append("main.tex", "WEB")
        self.hold()
        self.hook("Read", "main.tex")
        self.later(5)
        self.append("main.tex", "OURS")
        self.later(5)
        self.dropbox("main.tex")
        self.later(400)
        self.ol.web("main.tex", "intro\nWEB\n")  # taken back there
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertEqual(self.read("main.tex"), "intro\nWEB\n")

    def test_an_unsent_edit_that_is_replaced_is_named(self):
        self.ol.web_append("main.tex", "WEB")
        self.hold()
        self.hook("Read", "main.tex")
        self.later(5)
        self.append("main.tex", "UNSENT")
        self.later(400)
        self.ol.web_append("main.tex", "WEB2")
        self.later(5)
        self.assertIn("it held a local save that Overleaf had not received", self.hook("Read", "main.tex")[1])

    def test_while_the_history_page_no_longer_reaches_the_held_version(self):
        real = cli._write_file

        def refuse(target, *a):
            if target.name == "refs.bib":
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(target, *a)
        self.patch("_write_file", refuse)
        self.ol.web_append("refs.bib", "WEB-R")
        for i in range(30):
            self.ol.web("b.tex", f"b{i}\n")
            self.later(400)
            self.hook("Read", "b.tex")
        self.append("main.tex", "OURS")
        self.later(5)
        self.dropbox("main.tex")
        self.later(35)
        self.hook("Read", "b.tex")
        self.assert_unsent_edit_stays()
        self.assertEqual(self.aside("conflicts"), [])

    def test_after_force_on_one_file(self):
        self.ol.web_append("main.tex", "WEB")
        self.hold()
        self.sync(force=True, only={"main.tex"})
        self.later(60)
        self.assert_unsent_edit_stays()


class WebRestoresEarlierTextTests(SimTest):
    """Overleaf's text is again the one of the last comparison, but it was
    another one in between."""
    FILES = {"main.tex": "intro\nparagraph\n", "b.tex": "b\n"}

    def setUp(self):
        super().setUp()
        self.synced()

    def our_save(self, text):
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.save("main.tex", text)
        self.later(5)
        self.dropbox("main.tex")

    def assert_web_text_arrives(self):
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertEqual(self.read("main.tex"), self.ol.docs["main.tex"])

    def test_paragraph_we_deleted_is_restored(self):
        for wait in (2, 20, 60):  # seconds until the hook sees our save come back
            with self.subTest(wait=wait):
                self.our_save("intro\n")
                self.later(wait)
                self.hook("Read", "main.tex")
                self.later(600)
                self.ol.web("main.tex", self.FILES["main.tex"])
                self.assert_web_text_arrives()
                self.later(600)

    def test_sentence_we_added_is_deleted(self):
        self.our_save("intro\nparagraph\nadded\n")
        self.later(400)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.assert_web_text_arrives()

    def test_only_the_second_of_two_saves_is_undone(self):
        self.our_save("intro\nparagraph\none\n")
        self.later(40)
        self.our_save("intro\nparagraph\none\ntwo\n")
        self.later(40)
        self.hook("Read", "main.tex")
        self.later(400)
        self.ol.web("main.tex", "intro\nparagraph\none\n")
        self.assert_web_text_arrives()

    def test_history_restore(self):
        self.our_save("intro\n")
        self.later(400)
        self.ol.docs["main.tex"] = self.FILES["main.tex"]
        self.ol._push(None, COAUTHOR, ops=[{"remove": {"pathname": "main.tex"}}, {"add": {"pathname": "main.tex"}}])
        self.assert_web_text_arrives()

    def test_web_edit_that_dropbox_delivered_is_undone_there(self):
        self.ol.web("main.tex", "intro\n")
        self.later(900)
        self.save("main.tex", "intro\n")  # by Dropbox, no probe yet
        self.later(400)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.assert_web_text_arrives()

    def test_restore_that_dropbox_delivered_is_undone_there(self):
        self.ol.web_restore("main.tex", "intro\nolder\n")
        self.later(900)
        self.save("main.tex", "intro\nolder\n")  # by Dropbox, no probe yet
        self.later(400)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.assert_web_text_arrives()

    def test_our_save_that_arrived_as_delete_and_new_file_is_undone(self):
        self.save("main.tex", "intro\n")
        self.later(5)
        del self.ol.docs["main.tex"]
        self.ol._push("dropbox", ME, ops=[{"remove": {"pathname": "main.tex"}}])
        self.dropbox("main.tex")
        self.later(400)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.assert_web_text_arrives()

    def a_page_of_other_edits(self):
        for i in range(30):
            self.later(400)
            self.ol.web("b.tex", f"b{i}\n")

    def test_our_sentence_is_deleted_at_the_end_of_a_long_gap(self):
        self.our_save("intro\nparagraph\nadded\n")
        self.a_page_of_other_edits()
        self.later(400)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.assert_web_text_arrives()

    def test_our_sentence_was_deleted_before_the_history_page_begins(self):
        # It may as well be a save that never left this computer.
        self.our_save("intro\nparagraph\nadded\n")
        self.later(400)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.a_page_of_other_edits()
        self.later(5)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("Conflict: main.tex differs from Overleaf's copy", text)
        self.assertEqual(self.read("main.tex"), "intro\nparagraph\nadded\n")
        self.assertEqual(self.aside("conflicts"), [self.FILES["main.tex"]])
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_a_save_made_after_a_long_gap_is_no_conflict(self):
        self.a_page_of_other_edits()
        self.append("main.tex", "LOCAL")
        self.later(60)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.assertIn("LOCAL", self.read("main.tex"))
        self.assertEqual(cli.pending_conflicts(PID), {})

    def test_unsent_edit_after_our_save_is_named_when_the_web_undoes_that_save(self):
        self.our_save("intro\n")
        self.later(90)
        self.append("main.tex", "UNSENT")
        self.later(60)
        self.hook("Read", "main.tex")
        self.later(400)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.later(5)
        self.assertIn("it held a local save that Overleaf had not received", self.hook("Read", "main.tex")[1])
        self.assertIn("intro\nUNSENT\n", self.aside("backups"))

    def test_web_edit_that_was_taken_back_leaves_a_local_edit_alone(self):
        self.append("main.tex", "LOCAL")
        self.later(60)
        self.ol.web_append("main.tex", "typed by mistake")
        self.later(5)
        self.ol.web("main.tex", self.FILES["main.tex"])
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.assertIn("LOCAL", self.read("main.tex"))

    def test_our_save_that_left_the_history_page_is_not_called_unsent(self):
        self.our_save("intro\nparagraph\nadded\n")
        self.later(400)
        for i in range(30):
            self.ol.web("b.tex", f"b{i}\n")
            self.later(200)
            self.hook("Read", "main.tex")
            self.later(200)
        self.ol.web("main.tex", "intro\nadded\n")
        self.later(5)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("pulled newer Overleaf content into main.tex", text)
        self.assertNotIn("had not received", text)
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))


class ProtectWindowTests(SimTest):
    def setUp(self):
        super().setUp()
        self.synced()
        self.append("main.tex", "JUST SAVED")
        self.later(5)
        self.ol.web_append("main.tex", "WEB")

    def test_web_version_is_saved_once_however_often_the_write_is_tried(self):
        for _ in range(4):
            code, text = self.hook("Edit", "main.tex")
            self.assertEqual(code, 2)
            self.assertIn("changed on Overleaf, and was also saved locally", text)
            self.later(4)
        self.assertEqual(self.aside("conflicts"), ["intro\nWEB\n"])

    def test_the_block_does_not_suggest_to_overwrite_the_local_files(self):
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("sync --wait", text)
        self.assertNotIn("--force", text)

    def test_a_read_that_skipped_the_file_does_not_let_the_next_write_through(self):
        self.assertIn("skipped main.tex", self.hook("Read", "main.tex")[1])
        self.later(1)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

    def test_the_next_write_is_stopped_even_if_the_history_cannot_be_read(self):
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

        def fail(pid):
            raise RuntimeError("HTTP 502")
        self.patch("fetch_updates", fail)
        self.later(5)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("had just been saved here", text)

    def test_an_edit_of_another_file_does_not_hide_the_conflict(self):
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0)
        self.later(1)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

    def test_our_own_pull_does_not_start_the_window(self):
        self.later(60)
        self.sync()
        self.assertIn("WEB", self.read("main.tex"))
        self.later(5)
        self.ol.web_append("main.tex", "WEB-2")
        self.sync()
        self.assertIn("WEB-2", self.read("main.tex"))

    def test_a_time_stamp_in_the_future_does_not_protect_forever(self):
        self.save("main.tex", "intro\nJUST SAVED\n", ago=-6 * 3600)
        self.sync()
        self.assertIn("WEB", self.read("main.tex"))


class SlowPullTests(SimTest):
    def setUp(self):
        super().setUp()
        self.synced()

    def slow_download(self):
        """The next download takes 12 s; b.tex is edited on the web meanwhile."""
        def download(pid):
            content = self.ol.zip()
            self.patch("download_zip", lambda pid: self.ol.zip())
            self.later(12)
            self.ol.web_append("b.tex", "WEB-B")
            return content
        self.patch("download_zip", download)
        self.ol.web_append("main.tex", "WEB")
        self.later(5)

    def test_a_web_edit_made_during_a_slow_pull_is_found_by_the_next_write(self):
        self.slow_download()
        self.hook("Read", "main.tex")
        self.assertEqual(self.hook("Edit", "b.tex")[0], 2)
        self.assertIn("WEB-B", self.read("b.tex"))

    def test_the_same_after_a_slow_sync_by_hand(self):
        self.slow_download()
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_sync([str(self.folder)])
        self.assertEqual(self.hook("Edit", "b.tex")[0], 2)


class OtherPeoplesDropboxTests(SimTest):
    def setUp(self):
        super().setUp()
        self.synced()

    def test_a_coauthors_dropbox_save_is_pulled(self):
        self.ol.upload("main.tex", "intro\nCOAUTHOR\n", user=COAUTHOR)
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertIn("COAUTHOR", self.read("main.tex"))

    def test_our_own_save_is_not_downloaded(self):
        self.append("main.tex", "MINE")
        self.later(30)
        self.dropbox("main.tex")
        n = self.ol.downloads
        self.assertIn("dropbox_echo", self.sync())
        self.assertEqual(self.ol.downloads, n)

    def test_an_entry_shared_with_a_coauthor_is_pulled(self):
        # Overleaf shows Dropbox saves less than five minutes apart as one.
        self.append("main.tex", "MINE")
        self.later(40)
        self.dropbox("main.tex")
        self.later(60)
        self.ol.upload("main.tex", self.read("main.tex") + "COAUTHOR\n", user=COAUTHOR)
        self.later(30)
        self.assertEqual({u["id"] for u in self.ol.updates()["updates"][0]["meta"]["users"]}, {ME, COAUTHOR})
        self.sync()
        self.assertEqual(self.read("main.tex"), "intro\nMINE\nCOAUTHOR\n")

    def test_a_dropbox_save_without_a_user_counts_as_ours(self):
        self.append("main.tex", "MINE")
        self.later(40)
        self.dropbox("main.tex")
        page = self.ol.updates()
        page["updates"][0]["meta"]["users"] = []
        self.patch("fetch_updates", lambda pid: page)
        self.assertIn("dropbox_echo", self.sync())

    def test_a_save_that_an_older_version_recorded_but_never_pulled_arrives_after_install(self):
        self.ol.upload("main.tex", "intro\nCOAUTHOR\n", user=COAUTHOR)
        cli.VERSIONS_FILE.write_text(json.dumps({PID: self.ol.version, "d" * 24: 5}))  # by 0.5: no probed.json
        cli._probed_file().write_text(json.dumps({"d" * 24: self.clock.now}))
        self.assertEqual(cli._forget_old_versions(), 1)
        self.assertEqual(cli._load_versions(), {"d" * 24: 5})
        self.later(60)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertEqual(self.read("main.tex"), "intro\nCOAUTHOR\n")
        self.assertEqual(cli._forget_old_versions(), 0)

    def test_unknown_account_counts_every_dropbox_save_as_ours(self):
        cli._account_file().write_text("{}")
        asked = []
        self.patch("_check_cookies", lambda *a, **k: asked.append(1) or ("ok", None))
        self.ol.upload("main.tex", "intro\nX\n", user=COAUTHOR)
        self.save("main.tex", "intro\nX\n")
        self.assertIn("dropbox_echo", self.sync())
        self.ol.upload("main.tex", "intro\nY\n", user=COAUTHOR)
        self.save("main.tex", "intro\nY\n")
        self.sync()
        self.assertEqual(asked, [1])  # at most once a day

    def test_our_dropbox_under_another_account_is_learned(self):
        other = "d" * 24
        self.append("main.tex", "MINE")
        self.later(60)
        self.ol.upload("main.tex", self.read("main.tex"), user=other)
        self.later(10)
        self.sync()
        self.assertEqual(cli._own_account_ids(), {ME, other})
        self.append("main.tex", "MINE TOO")
        self.later(60)
        self.ol.upload("main.tex", self.read("main.tex"), user=other)
        self.assertIn("dropbox_echo", self.sync())

    def test_our_new_file_under_another_account(self):
        other = "d" * 24
        for name, newer in (("a.tex", "NEWER\n"), ("c.tex", "")):
            self.save(name, "MINE\n")
            self.later(5)
            self.ol.upload(name, "MINE\n", user=other)
            self.later(60)
            if newer:
                self.append(name, "NEWER")
            self.later(60)
            self.sync()
            self.assertEqual(self.read(name), "MINE\n" + newer)
            self.later(600)
        self.assertEqual(cli._own_account_ids(), {ME, other})

    def test_a_coauthors_id_is_not_learned(self):
        self.ol.upload("main.tex", "intro\nCOAUTHOR\n", user=COAUTHOR)
        self.later(900)
        self.save("main.tex", "intro\nCOAUTHOR\n")  # delivered by Dropbox
        self.later(10)
        self.sync()
        self.assertEqual(cli._own_account_ids(), {ME})

    def test_a_coauthors_id_is_not_learned_when_our_save_arrives_after_theirs(self):
        self.append("main.tex", "MINE")
        self.later(400)  # Dropbox is paused here
        self.ol.upload("main.tex", "intro\nCOAUTHOR\n", user=COAUTHOR)
        self.later(400)
        self.dropbox("main.tex")
        self.later(60)
        self.sync()
        self.assertEqual(cli._own_account_ids(), {ME})

    def test_a_coauthors_id_is_not_learned_when_they_take_their_edit_back(self):
        for probed_between in (False, True):
            with self.subTest(probed_between=probed_between):
                self.append("main.tex", "MINE")
                self.later(5)
                self.dropbox("main.tex")
                if probed_between:
                    self.later(10)
                    self.sync()
                self.later(400)
                self.ol.upload("main.tex", self.read("main.tex") + "tmp\n", user=COAUTHOR)
                self.later(60)
                self.ol.upload("main.tex", self.read("main.tex"), user=COAUTHOR)
                self.later(60)
                self.sync()
                self.assertEqual(cli._own_account_ids(), {ME})
                self.later(3600)

    def test_a_coauthors_save_does_not_replace_our_newer_one(self):
        self.ol.upload("main.tex", "intro\nCOAUTHOR\n", user=COAUTHOR)
        self.later(60)
        self.append("main.tex", "MINE, NEWER")
        self.later(60)
        self.sync()
        self.assertIn("MINE, NEWER", self.read("main.tex"))
        self.assertIn("main.tex", self.report["conflicts"])

    def test_save_from_our_other_computer_is_pulled_when_dropbox_lags(self):
        self.ol.upload("main.tex", "intro\nLAPTOP\n")
        self.later(600)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertIn("LAPTOP", self.read("main.tex"))

    def test_the_next_save_there_is_pulled_too_however_soon_it_comes(self):
        text = "intro\n"
        for i, gap in enumerate((700, 360, 120, 120)):  # Overleaf shows the last three as one entry
            text += f"LAPTOP-{i}\n"
            self.later(gap)
            self.ol.upload("main.tex", text)
            self.later(40)
            self.assertIn("pulled newer Overleaf content into main.tex", self.hook("Read", "main.tex")[1])
            self.assertEqual(self.read("main.tex"), text)
        n = self.ol.downloads
        self.append("b.tex", "HERE")  # becomes part of that entry
        self.dropbox("b.tex")
        self.later(40)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
        self.assertEqual(self.ol.downloads, n)

    def test_an_edit_that_was_undone_here_does_not_come_back(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(100)
        self.hook("Read", "main.tex")
        text = self.read("main.tex")
        self.later(60)
        self.append("main.tex", "HERE")
        self.later(5)
        self.dropbox("main.tex")
        self.save("main.tex", text)  # undone at once; Dropbox needs longer for that
        for _ in range(3):
            self.later(40)
            self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
            self.assertEqual(self.read("main.tex"), text)

    def try_and_undo(self, before=0):
        """sed -i.bak s/intro/EXPERIMENT/ main.tex; pdflatex main; mv main.tex.bak main.tex
        Only the ctime tells of the `mv`, so the clock has to be right at that moment.
        `before`: so long ago the tool had pulled the file; 0: not lately."""
        self.later(time.time() - self.clock.now - before - 120)
        if before:
            self.ol.web_append("main.tex", "WEB")
        self.later(100)
        self.hook("Read", "main.tex")
        self.later(before)
        path, backup = self.folder / "main.tex", self.folder / "main.tex.bak"
        text = self.read("main.tex")
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))
        shutil.copy2(path, backup)
        self.save("main.tex", text.replace("intro", "EXPERIMENT"))
        self.later(5)
        self.dropbox("main.tex")
        self.later(15)
        os.replace(backup, path)
        self.later(6)
        return text

    @unittest.skipIf(os.name == "nt", "the ctime is the time of creation there")
    def test_a_text_that_mv_put_back_is_not_replaced_by_what_it_undid(self, before=0):
        text = self.try_and_undo(before)
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))
        self.later(5)
        self.dropbox("main.tex")
        for _ in range(5):
            self.later(40)
            self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
            self.assertEqual((self.read("main.tex"), self.ol.docs["main.tex"]), (text, text))
        self.assertEqual(self.version(), self.ol.version)

    @unittest.skipIf(os.name == "nt", "the ctime is the time of creation there")
    def test_a_text_that_was_pulled_lately_and_that_mv_put_back(self):
        self.test_a_text_that_mv_put_back_is_not_replaced_by_what_it_undid(before=300)

    @unittest.skipIf(os.name == "nt", "the ctime is the time of creation there")
    def test_a_save_from_our_other_computer_is_only_put_off_by_that(self):
        self.try_and_undo()  # and the undo never arrives
        self.ol.upload("main.tex", "intro\nLAPTOP\n")
        with mock.patch.object(sys, "stdout", io.StringIO()) as out, self.assertRaises(SystemExit) as end:
            cli.cmd_sync([str(self.folder)])
        self.assertIn("waiting (main.tex was put here a moment ago", out.getvalue())
        self.assertEqual(end.exception.code, 1)
        self.ol.web_append("b.tex", "WEB")
        self.later(30)
        self.assertIn("pulled newer Overleaf content into b.tex", self.hook("Read", "b.tex")[1])
        self.assertEqual(self.read("main.tex"), "intro\n")
        self.later(cli.PUT_HERE_SECONDS)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertEqual(self.read("main.tex"), "intro\nLAPTOP\n")

    def test_new_file_from_our_other_computer_is_pulled(self):
        self.ol.upload("new.tex", "LAPTOP\n")
        self.ol.upload("new.tex", "LAPTOP 2\n")
        self.later(600)
        self.sync()
        self.assertEqual(self.read("new.tex"), "LAPTOP 2\n")

    def test_new_file_from_our_other_computer_that_is_gone_again(self):
        self.ol.upload("new.tex", "LAPTOP\n")
        self.ol.upload("new.tex", "LAPTOP 2\n")
        self.later(400)
        self.ol.web_remove("new.tex")
        self.later(600)
        self.assertNotIn("not landed", self.sync())
        self.assertEqual(self.version(), self.ol.version)

    def test_a_file_we_deleted_does_not_come_back(self):
        self.append("b.tex", "x")
        self.later(60)
        self.dropbox("b.tex")
        (self.folder / "b.tex").unlink()
        self.later(300)
        self.sync()
        self.assertIsNone(self.read("b.tex"))


class OverwrittenWebEditTests(SimTest):
    """A web edit made after our last probe, then our own upload over it."""

    def setUp(self):
        super().setUp()
        self.ol.docs = {}
        self.FILES = {"main.tex": "First sentence. Second sentence.\n", "b.tex": "b\n"}
        self.synced()
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def race(self, web, local, base=None):
        if base:
            self.ol.web("main.tex", base)
            self.later(600)
            self.assertEqual(self.hook("Edit", "main.tex")[0], 2)  # pulled
            self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.later(1)
        self.ol.web("main.tex", web)
        self.save("main.tex", local)
        self.later(8)
        self.dropbox("main.tex")
        self.later(60)

    def test_lost_sentence_is_quoted_and_saved(self):
        self.race("First sentence. Second sentence. A web sentence.\n",
                  "First sentence. Second sentence. An agent sentence!\n")
        code, text = self.hook("Read", "main.tex")
        self.assertEqual(code, 0)
        self.assertIn("seems to have been undone on Overleaf", text)
        self.assertIn('"A web sentence."', text)
        self.assertEqual(self.aside("conflicts"), ["First sentence. Second sentence. A web sentence.\n"])
        self.assertIn("agent sentence", self.read("main.tex"))
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))  # said once

    def test_it_is_quoted_and_the_pull_goes_on_when_it_cannot_be_saved(self):
        self.race("First sentence. Second sentence. A web sentence.\n",
                  "First sentence. Second sentence. An agent sentence!\n")
        self.ol.web_append("b.tex", "WEB")
        (self.data / "conflicts").write_text("not a folder")
        text = self.hook("Read", "b.tex")[1]
        self.assertIn('"A web sentence."', text)
        self.assertIn("The web version is in the project's History", text)
        self.assertIn("WEB", self.read("b.tex"))

    WEB = "First sentence. Second sentence. A web sentence.\n"
    MINE = "First sentence. Second sentence. An agent sentence!\n"

    def upload_during_the_download(self, before):
        """The save of main.tex reaches Overleaf just `before` it makes the zip,
        or just after that. In both cases after it sent the history."""
        self.later(1)
        self.ol.web("main.tex", self.WEB)
        self.save("main.tex", self.MINE)
        self.later(10)

        def download(pid):
            if before:
                self.dropbox("main.tex")
            data = self.ol.zip()
            self.dropbox("main.tex")
            return data
        self.patch("download_zip", download)

    def later_checks(self, *files):
        """What the next calls are told, some minutes apart."""
        said = ""
        for rel in files * 2:
            self.later(120)
            said += self.hook("Read", rel)[1]
        return said

    def test_a_save_that_arrives_between_the_history_and_the_download(self):
        self.upload_during_the_download(before=True)
        said = self.hook("Edit", "main.tex")[1]
        self.assertEqual(self.ol.downloads, 2)      # the first sync, and this one
        self.assertEqual((said + self.later_checks("main.tex")).count('"A web sentence."'), 1)
        self.assertEqual(self.aside("conflicts"), [self.WEB])

    def test_a_save_that_arrives_right_after_the_download(self):
        # b.tex is equal, so the history is read once more, and lists that save.
        # The download was made before it and says nothing about it.
        self.ol.web_append("b.tex", "WEB")
        self.append("b.tex", "WEB")
        self.later(400)     # an entry of its own in the history
        self.upload_during_the_download(before=False)
        code, said = self.hook("Edit", "main.tex")
        self.assertEqual((code, self.ol.downloads), (2, 2))
        self.assertNotIn("undone", said)
        said = self.later_checks("main.tex")
        self.assertEqual(said.count('"A web sentence."'), 1)

    def test_no_answer_to_the_second_question(self):
        self.upload_during_the_download(before=True)
        answers = [self.ol.updates()]

        def updates(pid):
            if not answers:
                raise cli.RateLimited(60)
            return answers.pop()
        self.patch("fetch_updates", updates)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.assertEqual((answers, self.version()), ([], self.ol.version - 1))

    def replaced_by_a_pull(self):
        """The agent's save is still on its way when a pull replaces it here."""
        self.later(1)
        self.ol.web("main.tex", self.WEB)
        self.save("main.tex", self.MINE)
        self.later(40)
        self.assertIn("changed on both sides", self.hook("Read", "main.tex")[1])
        self.assertEqual(self.read("main.tex"), self.WEB)
        self.later(5)

    def test_a_replaced_save_that_arrives_late_is_not_pulled(self):
        self.replaced_by_a_pull()
        self.ol.upload("main.tex", self.MINE)       # only now
        self.later(40)
        self.assertEqual(self.hook("Read", "b.tex"), (0, ""))
        self.assertEqual((self.version(), self.read("main.tex")), (self.ol.version, self.WEB))
        self.dropbox("main.tex")                    # the pulled copy
        self.assertEqual(self.later_checks("main.tex", "b.tex"), "")
        self.assertEqual((self.read("main.tex"), self.ol.docs["main.tex"]), (self.WEB, self.WEB))

    def test_a_replaced_save_that_arrives_late_and_is_edited_on_the_web(self):
        self.replaced_by_a_pull()
        self.ol.upload("main.tex", self.MINE)
        self.later(10)
        self.ol.web_append("main.tex", "The co-author goes on.")
        self.later(100)
        self.assertIn('"A web sentence."', self.hook("Read", "main.tex")[1])
        self.assertIn("goes on", self.read("main.tex"))

    def late_when_left_alone(self, before):
        """Somebody types in main.tex while the agent reads another file: before
        the pull that replaces the agent's save, or after that save has arrived."""
        self.later(1)
        self.save("main.tex", self.MINE)
        self.later(1)
        self.ol.web("main.tex", self.WEB)
        self.later(35)
        said = self.hook("Read", "b.tex")[1] if before else ""
        self.assertEqual(self.read("main.tex"), self.MINE)
        self.later(35)
        said += self.hook("Read", "main.tex")[1]
        self.assertEqual(self.read("main.tex"), self.WEB)
        self.later(5)
        self.ol.upload("main.tex", self.MINE)
        self.later(20)
        self.ol.web_append("main.tex", "The co-author goes on.")
        self.later(15)
        said += "" if before else self.hook("Read", "b.tex")[1]
        self.later(35)
        said += self.hook("Read", "main.tex")[1]
        self.assertIn("goes on", self.read("main.tex"))
        self.assertIn('"A web sentence."', said + self.later_checks("main.tex", "b.tex"))

    def test_a_late_save_of_a_file_that_was_left_alone_before_the_pull(self):
        self.late_when_left_alone(before=True)

    def test_a_late_save_of_a_file_that_was_left_alone_after_it(self):
        self.late_when_left_alone(before=False)

    def test_a_replaced_save_that_arrives_late_next_to_a_figure(self):
        self.ol.web("fig.pdf", "%PDF 1")
        self.later(400)
        self.sync()
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.later(1)
        self.save("fig.pdf", "%PDF made here")
        self.ol.web("fig.pdf", "%PDF from the web")
        self.later(40)
        self.sync()
        self.save("main.tex", self.MINE)
        self.ol.web("main.tex", self.WEB)
        self.later(40)
        self.sync()
        self.assertEqual((self.read("main.tex"), self.read("fig.pdf")), (self.WEB, "%PDF from the web"))
        self.later(5)
        self.save("fig.pdf", "%PDF made here again")
        self.dropbox("fig.pdf")
        self.ol.upload("main.tex", self.MINE)
        self.later(40)
        # Overleaf's history has no text of a figure.
        self.patch("fetch_doc_versions",
                   lambda pid, rel, *a: None if rel == "fig.pdf" else self.ol.doc_versions(rel, *a))
        self.hook("Read", "main.tex")
        self.assertEqual(self.read("main.tex"), self.WEB)

    def test_a_late_save_and_a_history_that_does_not_answer_in_time(self):
        """What is known to have changed blocks a write, also if the hook stops during the question."""
        self.replaced_by_a_pull()
        self.ol.upload("main.tex", self.MINE)
        self.later(10)
        self.ol.web_append("main.tex", "The co-author goes on.")
        self.later(100)
        known = []

        def versions(pid, *a):
            guarded = cli._RUNNING.get("guarded") or []
            known.append([list(e["report"].get("pending") or ()) for e in guarded])
            return self.ol.doc_versions(*a)
        self.patch("fetch_doc_versions", versions)
        self.hook("Edit", "main.tex")
        self.assertEqual(known[0], [["main.tex"]])

    def test_a_replaced_save_that_arrives_late_is_edited_on_the_web_after_the_next_check(self):
        self.replaced_by_a_pull()
        self.ol.upload("main.tex", self.MINE)
        self.later(40)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))    # the copy here still has the sentence
        self.later(400)
        self.ol.web_append("main.tex", "The co-author goes on.")
        self.later(100)
        said = self.hook("Read", "main.tex")[1]
        self.assertIn("goes on", self.read("main.tex"))
        self.assertNotIn("A web sentence.", self.read("main.tex"))  # and this pull replaced that copy
        self.assertEqual((said + self.later_checks("main.tex")).count('"A web sentence."'), 1)

    def test_it_is_no_loss_after_the_copy_here_has_arrived(self):
        self.replaced_by_a_pull()
        self.ol.upload("main.tex", self.MINE)
        self.later(40)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
        self.dropbox("main.tex")
        self.later(40)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)       # compare the two first
        self.later(6)
        self.hook("Read", "main.tex")
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.save("main.tex", "First sentence. Second sentence.\n")
        self.later(5)
        self.dropbox("main.tex")
        self.later(400)
        self.ol.web_append("main.tex", "The co-author goes on.")
        self.later(100)
        said = self.hook("Read", "main.tex")[1]
        self.assertIn("goes on", self.read("main.tex"))
        self.assertNotIn("undone", said + self.later_checks("main.tex"))

    def test_a_replaced_save_that_was_put_back_on_purpose(self):
        self.replaced_by_a_pull()
        self.save("main.tex", self.MINE)
        self.later(8)
        self.dropbox("main.tex")
        self.assertEqual(self.later_checks("main.tex"), "")
        self.assertEqual(self.read("main.tex"), self.MINE)

    def quick_saves(self, *call, **kw):
        """Two saves of the agent, `call` is the one before the second; both are
        still on their way when a pull replaces the second here."""
        first = "First sentence. Second sentence. An agent sentence\n"
        self.later(1)
        self.save("main.tex", first)
        self.later(6)
        self.assertEqual(self.hook(*call, **kw), (0, ""))
        self.save("main.tex", self.MINE)
        self.later(1)
        self.ol.web("main.tex", self.WEB)
        self.later(40)
        self.assertIn("changed on both sides", self.hook("Read", "main.tex")[1])
        self.assertEqual(self.read("main.tex"), self.WEB)
        self.later(5)
        self.ol.upload("main.tex", first)           # only now

    def test_the_first_of_two_quick_saves_arrives_after_a_pull(self):
        for call, command in ((("Edit", "main.tex"), None), (("Bash",), "sed -i s/a/b/ *.tex")):
            with self.subTest(call=call):
                self.quick_saves(*call, command=command)
                self.later(40)
                self.assertEqual(self.hook("Read", "b.tex"), (0, ""))
                self.assertEqual((self.version(), self.read("main.tex")), (self.ol.version, self.WEB))
                self.ol.upload("main.tex", self.MINE)
                self.dropbox("main.tex")            # the pulled copy
                self.assertEqual(self.later_checks("main.tex", "b.tex"), "")
                self.assertEqual((self.read("main.tex"), self.ol.docs["main.tex"]), (self.WEB, self.WEB))
                self.later(3600)
                self.ol.web("main.tex", self.FILES["main.tex"])
                self.later(100)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
                self.hook("Read", "main.tex")

    def test_the_first_of_two_quick_saves_arrives_and_is_edited_on_the_web(self):
        self.quick_saves("Edit", "main.tex")
        self.later(10)
        self.ol.web_append("main.tex", "The co-author goes on.")
        self.later(100)
        self.assertIn('"A web sentence."', self.hook("Read", "main.tex")[1])
        self.assertIn("goes on", self.read("main.tex"))

    def test_a_replaced_save_that_was_put_back_on_purpose_and_edited(self):
        self.replaced_by_a_pull()
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)   # compare the two first
        self.later(6)
        self.hook("Read", "main.tex")
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.save("main.tex", self.MINE)
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.save("main.tex", self.MINE + "One more.\n")
        self.ol.upload("main.tex", self.MINE)
        self.later(40)
        self.assertEqual(self.later_checks("main.tex"), "")
        self.assertEqual(self.read("main.tex"), self.MINE + "One more.\n")

    def test_what_quick_saves_after_a_pull_take_out_is_no_loss(self):
        self.replaced_by_a_pull()
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.later(6)
        self.hook("Read", "main.tex")
        saves = ["First sentence. Second sentence. Then this.\n", "First sentence. Then this.\n", "Then this.\n"]
        for text in saves:
            self.later(5)
            self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
            self.save("main.tex", text)
        for text in saves:
            self.ol.upload("main.tex", text)
            self.later(40)
            self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
            self.assertEqual(self.read("main.tex"), saves[-1])

    def test_a_late_save_after_a_pull_that_brought_an_earlier_text_back(self):
        self.later(100)
        self.ol.web("main.tex", self.WEB)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)   # pulled; Dropbox sends that copy
        self.later(6)
        self.hook("Read", "main.tex")
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        mine = self.WEB + "An agent sentence.\n"
        self.save("main.tex", mine)
        self.ol.web_append("main.tex", "Typed after the pull.")
        self.later(5)
        self.ol.upload("main.tex", self.WEB)
        self.later(40)
        self.assertIn('"Typed after the pull."', self.hook("Read", "main.tex")[1])
        self.assertEqual(self.read("main.tex"), self.WEB)       # pulled once more
        self.ol.upload("main.tex", mine)
        self.later(40)
        self.hook("Read", "b.tex")
        self.assertEqual(self.read("main.tex"), self.WEB)

    def test_a_late_save_of_a_file_that_was_left_for_later(self):
        self.later(1)
        self.save("main.tex", self.MINE)
        self.ol.web("main.tex", self.WEB)
        self.later(400)
        self.ol.web_append("main.tex", "Still typing.")
        self.later(5)
        self.hook("Read", "b.tex")                  # main.tex is left, the version is the newest
        self.assertEqual((self.version(), self.read("main.tex")), (self.ol.version, self.MINE))
        self.later(100)
        self.hook("Read", "main.tex")
        self.assertIn("Still typing.", self.read("main.tex"))
        self.ol.upload("main.tex", self.MINE)
        self.later(10)
        self.ol.web_append("main.tex", "The co-author goes on.")
        self.later(100)
        self.assertIn('"A web sentence."', self.hook("Read", "main.tex")[1])

    def test_a_late_save_that_the_next_pull_brings_back_here(self):
        """It reaches Overleaf between the answer of /updates and the download."""
        for sent in (False, True):   # had the first pulled copy arrived?
            with self.subTest(sent=sent):
                self.replaced_by_a_pull()
                if sent:
                    self.dropbox("main.tex")
                self.later(3)
                self.ol.web_append("main.tex", "The co-author goes on.")
                self.later(100)
                real, late = cli.download_zip, [self.MINE]

                def download(pid):
                    if late:
                        self.ol.upload("main.tex", late.pop())
                    return real(pid)
                cli.download_zip = download
                said = self.hook("Read", "main.tex")[1]
                cli.download_zip = real
                self.assertEqual((late, self.read("main.tex")), ([], self.MINE))
                said += self.later_checks("main.tex")
                self.assertEqual(said.count('"A web sentence."'), 1, said)
                self.later(3600)
                self.ol.web("main.tex", self.FILES["main.tex"])
                self.later(100)
                self.hook("Read", "main.tex")
                self.later(3600)

    def test_few_and_only_recent_texts_are_noted(self):
        late = self.data / "late.json"
        late.write_text(json.dumps({"e" * 24: {"old.tex": {"d" * 64: [None, self.clock.now - 3600]}}}))
        for i in range(30):
            self.later(5)
            self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
            self.append("main.tex", f"Line {i}.")
        self.assertEqual({key: {rel: len(texts) for rel, texts in entry.items()}
                          for key, entry in json.loads(late.read_text()).items()},
                         {PID: {"main.tex": cli.LATE_TEXTS_KEPT}})
        self.assertLess(late.stat().st_size, 4000)
        self.later(5)
        self.hook("Edit", "main.tex")
        self.patch("_update_json_map", self.refuse_late(cli._update_json_map))
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)   # the same text
        self.later(1800)
        self.append("b.tex", "Old.")
        self.later(1800)
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0)      # saved too long ago to be on its way

    def refuse_late(self, update):
        def change(path, *a):
            self.assertNotEqual(path.name, "late.json")
            return update(path, *a)
        return change

    def test_a_pulled_copy_that_arrives_late_does_not_undo_newer_web_edits(self):
        self.later(100)
        self.ol.web("main.tex", self.WEB)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)   # pulled; Dropbox sends that copy
        self.later(5)
        more = self.WEB + "Typed after the pull.\n"
        self.ol.web("main.tex", more)
        self.later(40)
        self.hook("Read", "main.tex")
        self.assertEqual(self.read("main.tex"), more)
        self.later(5)
        self.ol.upload("main.tex", self.WEB)
        self.later(40)
        said = self.hook("Read", "main.tex")[1]
        self.assertTrue(self.read("main.tex") == more or '"Typed after the pull."' in said, said)

    def test_a_pulled_copy_that_arrives_during_a_later_download(self):
        """The co-author types on. The third pull puts its text over a copy that
        is still on its way, too, so nothing here is equal to Overleaf's text."""
        texts = [self.FILES["main.tex"] + "Typed first." + more
                 for more in ("\n", " Typed second.\n", " Typed second. Typed third.\n")]
        self.later(100)
        for text in texts:
            self.ol.web("main.tex", text)
            self.later(4)
            if text is texts[-1]:
                def download(pid):
                    self.ol.upload("main.tex", texts[0])
                    return self.ol.zip()
                self.patch("download_zip", download)
            said = self.hook("Edit", "main.tex")[1]
            self.later(4)
        self.assertEqual(self.read("main.tex"), texts[0])
        self.assertIn("Typed third.", said + self.later_checks("main.tex"))

    def test_our_other_computer_goes_back_to_a_text_of_this_one(self):
        own = self.FILES["main.tex"] + "Version X.\n"
        self.save("main.tex", own)
        self.later(20)
        self.dropbox("main.tex")
        self.later(700)
        self.ol.upload("main.tex", own + "A wrong claim.\n")
        self.later(60)
        self.hook("Read", "main.tex")
        self.assertIn("A wrong claim.", self.read("main.tex"))
        self.later(400)
        self.ol.upload("main.tex", own)
        self.later(60)
        self.hook("Read", "main.tex")
        self.assertEqual(self.read("main.tex"), own)

    def test_a_save_from_our_other_computer_after_such_a_pull_is_pulled(self):
        self.replaced_by_a_pull()
        self.later(400)
        self.ol.upload("main.tex", self.WEB + "From the laptop.\n")
        self.later(400)
        self.hook("Read", "main.tex")
        self.assertIn("From the laptop.", self.read("main.tex"))

    def test_what_was_taken_out_on_purpose_after_a_pull_is_no_loss(self):
        self.later(100)
        self.ol.web("main.tex", self.WEB)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)   # pulled
        self.hook("Read", "main.tex")
        for text in ("First sentence. Second sentence.\n", "First sentence. Reworded by the agent.\n"):
            self.later(5)
            self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
            self.save("main.tex", text)
            self.later(20)
            self.dropbox("main.tex")
            self.later(40)
            self.assertNotIn("undone", self.hook("Read", "main.tex")[1])
            self.assertEqual(self.read("main.tex"), text)

    def test_what_was_taken_out_long_before_a_late_save_is_no_loss(self):
        def agent(change):
            if self.hook("Edit", "main.tex")[0]:    # asks once about the replaced save
                self.later(60)
                self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
            self.save("main.tex", change(self.read("main.tex")))
        agent(lambda t: t + "Not sent yet.\n")
        first = self.read("main.tex")
        self.later(1)
        self.ol.web_append("main.tex", "A web sentence.")
        self.later(40)
        said = self.hook("Read", "main.tex")[1]                 # pulled over the first save
        self.assertIn("main.tex", (self.data / "late.json").read_text())
        self.save("main.tex", first)                            # and taken out on purpose
        self.later(20)
        self.dropbox("main.tex")
        said += self.later_checks("main.tex")
        self.later(600)
        agent(lambda t: t + "By the agent.\n")
        late = self.read("main.tex")
        self.later(2)
        self.ol.web_append("main.tex", "Typed much later.")
        self.later(40)
        said += self.hook("Read", "main.tex")[1]
        self.assertIn("much later", self.read("main.tex"))
        self.later(5)
        self.ol.upload("main.tex", late)
        self.later(40)
        said += self.hook("Read", "main.tex")[1]
        self.dropbox("main.tex")
        self.assertNotIn('"A web sentence."', said + self.later_checks("main.tex"))
        self.assertIn("much later", self.ol.docs["main.tex"])

    def test_few_questions_about_late_saves(self):
        names = [f"s{i:02}.tex" for i in range(15)]
        for name in names:
            self.ol.web(name, "Text.\n")
        self.later(3600)
        self.sync()
        asked = []
        self.patch("fetch_doc_versions", lambda pid, *a: asked.append(a) or self.ol.doc_versions(*a))

        def round_trip(late):
            """All saved here, changed on the web, pulled and changed here. Do the
            saves reach Overleaf before the web edits, or only after the pull?"""
            for name in names:
                self.append(name, "Local.")
            saved = {name: self.read(name) for name in names}
            for name in names:
                if not late:
                    self.dropbox(name)
                self.ol.web_append(name, "Web.")
            self.later(100)
            self.sync()
            for name in names:
                if late:
                    self.ol.upload(name, saved[name])
                self.append(name, "Agent.")
            self.later(20)
            for name in names:
                self.dropbox(name)
            self.later(60)
            asked.clear()
            self.assertEqual(self.hook("Read", "main.tex")[0], 0)
            return len(asked)
        names, every = names[:cli.HISTORY_MAX_QUESTIONS // 2], names
        self.assertEqual(round_trip(late=False), 0)     # known from the pull: these had arrived
        names = every
        self.assertEqual(round_trip(late=True), cli.HISTORY_MAX_QUESTIONS)

    def test_a_loss_before_the_history_page_begins(self):
        self.race(self.WEB, self.MINE)
        for i in range(30):
            self.later(400)
            self.ol.web_append(("b.tex", "main.tex")[i % 2], f"Line {i}.")
        self.assertGreater(self.ol.updates()["updates"][-1]["fromV"], self.version())
        self.later(3600)
        self.assertIn('"A web sentence."', self.hook("Read", "main.tex")[1])

    def test_many_old_edits_that_nobody_lost_bring_no_warning(self):
        """After days on another computer the longer page has more web edits
        followed by a save than are checked."""
        for i in range(40):
            self.later(400)
            self.ol.web_append("main.tex", f"Web {i}.")
            self.later(400)
            self.ol.upload("main.tex", self.ol.docs["main.tex"] + f"From the laptop {i}.\n")
        for i in range(30):
            self.later(400)
            self.ol.web_append("b.tex", f"Line {i}.")
        self.later(3600)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("pulled", text)
        self.assertNotIn("could not be checked", " ".join(text.split()))

    def test_the_longer_page_does_not_change_what_is_pulled(self):
        self.ol.web("main.tex", self.WEB)
        for i in range(30):
            self.later(400)
            self.ol.web_append("b.tex", f"Line {i}.")
        self.save("main.tex", self.MINE)    # newer than all of them
        self.later(3600)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertEqual(self.read("main.tex"), self.MINE)
        self.assertEqual(self.aside("conflicts"), [self.WEB])

    def damaged_download(self, text):
        """Overleaf's zip with one wrong bit in the file that holds `text`."""
        def download(pid):
            data = bytearray(self.ol.zip())
            data[data.index(text)] ^= 1
            return bytes(data)
        self.patch("download_zip", download)

    def test_a_damaged_download_puts_the_check_off_and_not_the_other_files(self):
        self.race("First sentence. Second sentence. A web sentence.\n",
                  "First sentence. Second sentence. An agent sentence!\n")
        self.ol.web_append("b.tex", "WEB")
        self.damaged_download(b"First sentence.")
        code, text = self.hook("Edit", "b.tex")
        self.assertEqual(code, 2)
        self.assertIn("newer web edits were just pulled into b.tex", text)
        self.assertIn("main.tex: a web edit was followed by a Dropbox save, and it could not be checked", text)
        self.patch("download_zip", lambda pid: self.ol.zip())
        self.later(60)
        self.assertIn('"A web sentence."', self.hook("Read", "main.tex")[1])

    def test_a_damaged_download_is_told_when_the_edited_file_is_gone(self):
        self.damaged_download(b"First sentence.")   # main.tex, which may hold b.tex's text now
        self.ol.web_append("b.tex", "A web sentence.")
        self.later(5)
        self.move_here("b.tex")
        self.assertIn("b.tex: a web edit was followed by a Dropbox save, and it could not be checked",
                      self.hook("Read", "main.tex")[1])

    def test_sentence_the_web_had_removed_or_reworded_is_named(self):
        self.race("First sentence, reworded. \n", "First sentence. Second sentence. Agent.\n")
        text = self.hook("Read", "main.tex")[1]
        self.assertIn('Removed there and now back: "First sentence." | "Second sentence."', text)

    def test_a_deletion_that_arrived_here_and_was_taken_back_there(self):
        full = self.read("main.tex")
        self.later(600)
        self.ol.web("main.tex", "First sentence.\n")
        self.later(600)
        self.save("main.tex", "First sentence.\n")  # by Dropbox
        self.later(400)
        self.ol.web("main.tex", full)
        self.later(60)
        self.save("main.tex", "First sentence.\nTyped by the user.\n")
        self.later(8)
        self.dropbox("main.tex")
        self.later(60)
        self.assertIn('now gone: "Second sentence."', self.hook("Read", "main.tex")[1])
        self.assertEqual(self.aside("conflicts"), [full])

    def test_an_edit_that_was_taken_back_there_is_no_loss(self):
        full = self.read("main.tex")
        self.later(600)
        self.ol.web("main.tex", full + "Draft.\n")
        self.later(400)
        self.ol.web("main.tex", full)
        self.append("main.tex", "Typed by the user.")
        self.later(8)
        self.dropbox("main.tex")
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
        self.assertEqual(self.aside("conflicts"), [])

    def test_a_save_that_contains_the_web_edit_is_no_loss(self):
        self.race("First sentence. Second sentence. A web sentence.\n",
                  "First sentence.\nSecond sentence. A web\nsentence. Agent.\n")
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_a_web_sentence_reworded_here_is_no_loss(self):
        self.race("First sentence. Second sentence. The estimate is 0.3 per cent.\n",
                  "First sentence. Second sentence. The estimate is 0.3 percent (s.e. 0.1).\n")
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_a_web_fix_in_a_sentence_that_was_also_edited_here_is_named(self):
        self.race("First sentence. The median household spends 2,410 dollars.\n",
                  "First sentence. The median household in our sample spends 2,140 dollars.\n",
                  base="First sentence. The median household spends 2,140 dollars.\n")
        self.assertIn('now gone: "The median household spends 2,410 dollars."', self.hook("Read", "main.tex")[1])
        self.assertEqual(self.aside("conflicts"), ["First sentence. The median household spends 2,410 dollars.\n"])

    def test_text_that_was_moved_on_the_web_and_is_in_the_old_place_again(self):
        def section(name):
            return f"\\section{{{name}}}\n\\begin{{equation}}\nx_{name}\n\\end{{equation}}\nText of {name}.\n"
        base = section("A") + section("B") + section("C")
        web = section("C") + section("A") + section("B")
        self.race(web, section("New") + base, base)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn('Moved there and now in the old place again: "\\\\section{C}" | "x_C" | "Text of C.".', text)
        self.assertNotIn("now gone", text)
        self.assertIn(web, self.aside("conflicts"))
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
        self.later(3600)
        self.race(web, web + "Agent.\n")  # made on the new order
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_a_table_row_is_not_taken_for_another_one(self):
        base = "Rent & 640 & 210 & 1 \\\\\n"
        self.race(base + "Density & & & 0.02 \\\\\n", base + "Union & & & 0.31 \\\\\n", base=base)
        self.assertIn("Density & & & 0.02", self.hook("Read", "main.tex")[1])

    def test_text_taken_out_on_the_web_after_the_save_is_no_loss(self):
        self.ol.web_append("main.tex", "A claim without a source.")
        self.later(900)
        self.save("main.tex", self.ol.docs["main.tex"])  # delivered by Dropbox
        self.later(60)
        self.append("main.tex", "Written by hand.")
        self.later(5)
        self.dropbox("main.tex")
        self.later(600)
        self.ol.web("main.tex", "First sentence. Second sentence.\nWritten by hand.\n")
        self.later(900)
        self.save("main.tex", self.ol.docs["main.tex"])  # delivered by Dropbox
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_a_note_resolved_here_hours_later_is_no_loss(self):
        text = self.ol.docs["main.tex"]
        self.ol.web("main.tex", text + "\\todo{Please add the source}\n")
        self.later(1200)
        self.save("main.tex", self.ol.docs["main.tex"])  # delivered by Dropbox
        self.later(5 * 3600)
        self.save("main.tex", text)
        self.later(5)
        self.dropbox("main.tex")
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_only_the_part_that_dropbox_had_not_delivered_is_named(self):
        text = self.ol.docs["main.tex"]
        for line in ("Delivered and taken out.", "Delivered and kept.", "Not delivered yet."):
            self.later(1200)
            self.ol.web_append("main.tex", line)
        self.later(60)
        self.save("main.tex", text + "Delivered and kept.\n")
        self.later(5)
        self.dropbox("main.tex")
        self.later(60)
        note = self.hook("Read", "main.tex")[1]
        self.assertIn("Not delivered yet.", note)
        self.assertNotIn("Delivered", note)

    def test_the_newest_save_is_checked_however_many_there_were(self):
        for i in range(cli.OVERWRITTEN_MAX_CHECKS):
            self.later(600)
            self.ol.web_append("main.tex", f"Web line {i}.")
            self.later(900)
            self.save("main.tex", self.ol.docs["main.tex"])  # delivered by Dropbox
            self.append("main.tex", f"Local line {i}.")
            self.dropbox("main.tex")
        self.later(600)
        self.race(self.ol.docs["main.tex"] + "The newest web line.\n", self.read("main.tex") + "Agent.\n")
        self.assertIn('now gone: "The newest web line."', self.hook("Read", "main.tex")[1])
        self.assertEqual(len(self.aside("conflicts")), 1)

    def test_two_lost_edits_of_one_file_are_both_named(self):
        for line in ("Lost line one.", "Lost line two."):
            self.later(600)
            self.race(self.ol.docs["main.tex"] + line + "\n", self.read("main.tex") + "Agent.\n")
        text = self.hook("Read", "main.tex")[1]
        self.assertIn('"Lost line one."', text)
        self.assertIn('"Lost line two."', text)

    def test_every_loss_that_one_check_finds_is_shown(self):
        files = [f"section{i}.tex" for i in range(3)]
        for f in files:
            self.ol.web(f, "x\n")
        self.later(600)
        self.sync()
        self.race("First sentence. Second sentence. Web one.\n", "First sentence. Second sentence. Agent.\n")
        self.race("First sentence. Second sentence. Agent. Web two.\n",
                  "First sentence. Second sentence. Agent. Agent.\n")
        for f in files:
            for mark in "ABC":
                self.ol.web_append(f, f"{f} {mark} " + "word " * 60 + mark + ".")
        self.later(60)
        for f in files:
            self.append(f, "agent")
            self.dropbox(f)
        text = self.hook("Read", "main.tex")[1]
        self.assertLess(len(text), 3900)
        self.assertIn('"Web one."', text)
        self.assertIn('"Web two."', text)
        copies = [p for p in (self.data / "conflicts").rglob("*.tex*") if p.is_file()]
        self.assertEqual(len(copies), 5)
        for copy in copies:
            self.assertIn(str(copy), text)
        self.later(60)
        self.assertEqual(self.hook("Read", files[0]), (0, ""))  # said once

    def test_a_similar_sentence_written_here_does_not_hide_the_loss(self):
        for old, web, local in (
                ("The effect is 0.54 and significant.", "The effect is 0.45 and significant.",
                 "The effect is 0.54 and highly significant."),
                ("We find a large effect on firms.", "We find a small effect on firms.",
                 "We find a large effect on all firms."),
                ("Size & 0.32 & 0.05", "Size & 0.35 & 0.04", "Size & 0.32 & 0.06"),
                ("Age & Yes & No", "Age & Yes & No\nFirm effects & Yes & Yes", "Age & Yes & No\nYear effects & Yes & Yes"),
                ("year = {2019},", "year = {2020},", "year = {2021},")):
            with self.subTest(web=web):
                self.ol.web("main.tex", old + "\n")
                self.later(600)
                self.sync()
                self.race(web + "\n", local + "\n")
                self.assertIn("seems to have been undone", self.hook("Read", "main.tex")[1])
                self.assertIn(web + "\n", self.aside("conflicts"))
                self.later(600)

    def test_a_changed_web_sentence_reworded_here_is_no_loss(self):
        self.ol.web("main.tex", "We find a large effect on firms.\n")
        self.later(600)
        self.sync()
        self.race("We find a small effect on firms.\n", "We find a small effect on all firms.\n")
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_restored_text_is_not_reported(self):
        self.race("First sentence. Second sentence. A web sentence.\n", "First sentence. Second sentence.\n")
        self.append("main.tex", "A web sentence.")
        self.assertNotIn("undone", self.hook("Read", "main.tex")[1])

    def test_a_web_edit_that_was_here_until_this_pull_is_named(self):
        web = "First sentence. Second sentence. A web sentence.\n"
        self.ol.web("main.tex", web)
        self.later(600)
        self.save("main.tex", web)  # by Dropbox
        self.later(300)
        self.ol.upload("main.tex", "First sentence. Second sentence. Typed offline.\n", user=COAUTHOR)
        self.later(200)
        self.assertIn('now gone: "A web sentence."', self.hook("Read", "main.tex")[1])
        self.assertEqual(self.read("main.tex"), self.ol.docs["main.tex"])
        self.assertEqual(self.aside("conflicts"), [web])

    def test_a_damaged_download_neither_hides_it_nor_stops_the_pull(self):
        for compression in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            with self.subTest(compression=compression):
                self.ol.web("main.tex", "First sentence. Second sentence.\n")
                self.later(600)
                self.sync()
                self.race("First sentence. Second sentence. A web sentence.\n", "First sentence. Second one.\n")
                self.ol.web_append("b.tex", "WEB")
                self.later(cli.BEING_EDITED_SECONDS)
                self.patch("download_zip", lambda pid: damaged_zip(self.ol.docs, "main.tex", compression))
                self.assertIn("could not be checked whether the save kept it", self.hook("Read", "b.tex")[1])
                self.assertEqual(self.read("b.tex"), self.ol.docs["b.tex"])
                self.patch("download_zip", lambda pid: self.ol.zip())
                self.later(40)
                self.assertIn('now gone: "A web sentence."', self.hook("Read", "b.tex")[1])
                self.assertEqual(self.version(), self.ol.version)
                self.later(3600)

    def test_force_on_the_whole_project_does_not_hide_it(self):
        self.race("First sentence. Second sentence. A web sentence.\n", "First sentence. Second sentence.\n")
        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            cli.cmd_sync([str(self.folder), "--force"])
            text = sys.stdout.getvalue()
        finally:
            sys.stdout = out
        self.assertIn('now gone: "A web sentence."', text)
        self.assertEqual(self.read("main.tex"), self.ol.docs["main.tex"])

    def test_restored_text_that_this_pull_replaces_is_named(self):
        self.race("First sentence. Second sentence. A web sentence.\n", "First sentence. Second sentence.\n")
        self.ol.web_append("main.tex", "Something else from overleaf.com.")
        self.later(60)
        self.append("main.tex", "A web sentence.")
        self.later(40)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("pulled newer Overleaf content into main.tex", text)
        self.assertIn('now gone: "A web sentence."', text)

    def test_a_loss_is_still_named_after_a_pull_that_failed_half_way(self):
        self.race("First sentence. Second sentence. A web sentence.\n", "First sentence. Second sentence.\n")
        self.ol.web("big.tex", "x\n")
        self.later(cli.BEING_EDITED_SECONDS)
        real = cli._write_file

        def full(target, content, stamp):
            if target.name == "big.tex":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(target, content, stamp)
        self.patch("_write_file", full)
        self.assertIn("No space left on device", self.hook("Read", "main.tex")[1])
        self.patch("_write_file", real)
        self.later(60)
        self.assertIn('now gone: "A web sentence."', self.hook("Read", "main.tex")[1])

    def test_the_file_was_renamed_afterwards(self):
        self.race("First sentence. Second sentence. A web sentence.\n", "First sentence. Second sentence.\n")
        self.ol.web_rename("main.tex", "paper.tex")
        self.assertIn('"A web sentence."', self.hook("Read", "b.tex")[1])

    def test_a_restored_version_that_was_overwritten_is_named(self):
        self.later(1)
        self.ol.web_restore("main.tex", "First sentence. An older sentence, restored.\n")
        self.append("main.tex", "Agent.")
        self.later(8)
        self.dropbox("main.tex")
        self.later(60)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn('now gone: "An older sentence, restored."', text)
        self.assertIn('now back: "Second sentence."', text)

    def test_a_new_web_file_that_was_overwritten_is_named(self):
        self.ol.web("new.tex", "Web text of the new file.\n")
        self.save("new.tex", "Something else, written here.\n")
        self.later(8)
        self.dropbox("new.tex")
        self.later(60)
        self.assertIn('now gone: "Web text of the new file."', self.hook("Read", "new.tex")[1])

    def rename_here(self, text):
        (self.folder / "b.tex").rename(self.folder / "c.tex")
        self.later(8)
        self.ol.upload_rename("b.tex", "c.tex", text)
        self.later(60)
        return self.hook("Read", "c.tex")

    def test_a_web_edit_lost_in_a_rename_is_named(self):
        self.ol.web_append("b.tex", "A web sentence.")
        code, text = self.rename_here("b\n")
        self.assertEqual(code, 0)
        self.assertIn("undone on Overleaf when the file was deleted or renamed through Dropbox", text)
        self.assertIn('"A web sentence."', text)
        self.assertEqual(self.aside("conflicts"), ["b\nA web sentence.\n"])
        self.assertEqual(self.version(), self.ol.version)
        self.later(60)
        self.assertEqual(self.hook("Read", "c.tex"), (0, ""))  # said once

    def test_a_save_that_arrives_as_delete_and_new_file(self):
        self.ol.web_append("b.tex", "A web sentence.")
        self.later(8)
        self.append("b.tex", "Agent.")
        self.ol.upload_rename("b.tex", "b.tex", self.read("b.tex"))
        self.later(60)
        self.assertIn("by a later Dropbox save", self.hook("Read", "b.tex")[1])

    def test_a_web_edit_lost_in_a_save_before_a_rename_is_named(self):
        self.ol.web_append("b.tex", "A web sentence.")
        self.append("b.tex", "Agent.")
        self.later(8)
        self.dropbox("b.tex")
        self.assertIn('"A web sentence."', self.rename_here("b\nAgent.\n")[1])

    def test_a_rename_that_kept_the_web_edit_is_no_loss(self):
        self.ol.web_append("b.tex", "A web sentence.")
        self.assertEqual(self.rename_here("b\nA web sentence.\n"), (0, ""))

    def move_here(self, old, new=None):
        """In Finder, so no hook runs. Dropbox sends a delete and a new file."""
        text = self.read(old)
        (self.folder / old).unlink()
        del self.ol.docs[old]
        self.ol._push("dropbox", ME, ops=[{"remove": {"pathname": old}}])
        if new:
            self.save(new, text, ago=7000)
            self.dropbox(new)
        self.later(60)

    def lose_a_web_edit_by_moving_the_file(self, new):
        self.ol.web_append("b.tex", "A web sentence.")
        self.later(300)
        self.move_here("b.tex", new)
        code, text = self.hook("Read", "main.tex")
        self.assertEqual(code, 0)
        self.assertIn("A web edit to b.tex seems to have been undone on Overleaf when the file was deleted or renamed", text)
        self.assertIn('"A web sentence."', text)
        self.assertEqual(self.aside("conflicts"), ["b\nA web sentence.\n"])
        self.assertEqual(self.version(), self.ol.version)
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_the_file_was_moved_here_before_the_edit_arrived(self):
        self.lose_a_web_edit_by_moving_the_file("part/b.tex")

    def test_the_file_was_deleted_here_before_the_edit_arrived(self):
        self.lose_a_web_edit_by_moving_the_file(None)

    def test_a_file_moved_here_with_the_web_edit_is_no_loss(self):
        self.ol.web_append("b.tex", "A web sentence.")
        self.later(900)
        self.save("b.tex", self.ol.docs["b.tex"])  # by Dropbox
        self.later(60)
        self.move_here("b.tex", "part/b.tex")
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))

    def test_without_history_only_the_certain_case_is_reported(self):
        self.ol.has_diff = False
        self.save("main.tex", "First sentence. Second sentence. Agent.\n")
        self.race("First sentence. Second sentence. A web sentence.\n",
                  "First sentence. Second sentence. Agent.\n")
        self.save("main.tex", "First sentence. Second sentence. Agent.\n", ago=100)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("What it said is not known here", text)

    def test_without_history_a_newer_local_save_is_not_reported(self):
        self.ol.has_diff = False
        self.ol.web("main.tex", "First sentence. Second sentence. A web sentence.\n")
        self.later(5)
        self.hook("Read", "main.tex")
        self.later(400)
        self.ol.web_append("main.tex", "Another one.")
        self.later(5)
        self.save("main.tex", self.ol.docs["main.tex"] + "Agent.\n")  # with both web edits
        self.later(8)
        self.dropbox("main.tex")
        self.later(60)
        self.assertNotIn("undone", self.hook("Read", "main.tex")[1])

    def test_a_save_that_could_not_be_checked_is_mentioned(self):
        self.ol.has_diff = False
        self.race("First sentence. Second sentence. A web sentence.\n",
                  "First sentence. Second sentence. Agent.\n")
        text = self.hook("Read", "main.tex")[1]
        self.assertIn("main.tex: a web edit was followed by a Dropbox save, and it could not be checked", text)
        self.assertNotIn("undone", text)
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))  # said once

    def test_the_tools_own_pull_that_dropbox_sends_back(self):
        self.ol.web("main.tex", "First sentence. Second sentence. One.\n")
        self.later(5)
        self.hook("Read", "main.tex")
        self.later(3)
        self.ol.web("main.tex", "First sentence. Second sentence. One. Typed meanwhile.\n")
        self.later(7)
        self.dropbox("main.tex")
        self.later(60)
        self.assertIn('"Typed meanwhile."', self.hook("Read", "main.tex")[1])


    def test_a_coauthors_dropbox_save_that_we_replaced(self):
        self.later(400)
        self.ol.upload("main.tex", "First sentence. Second sentence. By a co-author.\n", user=COAUTHOR)
        self.later(400)
        self.save("main.tex", "First sentence. Second sentence. Agent.\n")
        self.later(8)
        self.dropbox("main.tex")
        self.later(60)
        self.assertIn('"By a co-author."', self.hook("Read", "main.tex")[1])

    def test_a_hook_or_sync_killed_before_it_prints_does_not_hide_it(self):
        def killed(*a, **k):
            raise KeyboardInterrupt
        for n, (name, call) in enumerate((("_linked_project_notes", self.hook), ("_finish_hook", self.hook),
                                          ("_refresh_notes", lambda *a: cli.cmd_sync([str(self.folder)])))):
            with self.subTest(killed_in=name):
                base = self.read("main.tex")
                self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))
                self.race(base + f"A web sentence {n}.\n", base + f"Agent {n}.\n")
                with mock.patch.object(cli, name, killed), contextlib.redirect_stdout(io.StringIO()):
                    self.assertRaises(KeyboardInterrupt, call, "Read", "main.tex")
                self.later(60)
                self.assertIn(f'now gone: "A web sentence {n}."', self.hook("Read", "main.tex")[1])
                self.later(60)
                self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
                self.later(3600)

    def test_an_edit_that_a_coauthors_dropbox_save_kept_is_named_too(self):
        mine = self.read("main.tex")

        def by_dropbox(line):
            self.ol.upload("main.tex", self.ol.docs["main.tex"] + line + "\n", user=COAUTHOR)
        for first in (lambda line: self.ol.web_append("main.tex", line), by_dropbox):
            with self.subTest(first=first):
                self.later(3600)
                first("The first edit.")
                self.later(600)
                by_dropbox("The second edit.")
                self.later(420)
                self.save("main.tex", mine + "Agent.\n")
                self.later(5)
                self.dropbox("main.tex")
                self.later(60)
                text = self.hook("Read", "main.tex")[1]
                self.assertIn('"The first edit." | "The second edit."', text)
                self.assertEqual(text.count("The first edit."), 1)
                mine = self.read("main.tex")

    def test_an_edit_that_a_coauthors_dropbox_save_undid_is_named_once(self):
        self.later(400)
        self.ol.web_append("main.tex", "Wages rose.")
        self.later(400)
        self.ol.upload("main.tex", "First sentence. Second sentence.\nWe drop small firms.\n", user=COAUTHOR)
        self.later(400)
        self.append("main.tex", "Agent.")
        self.later(5)
        self.dropbox("main.tex")
        self.later(60)
        text = self.hook("Read", "main.tex")[1]
        self.assertEqual([text.count(t) for t in ("Wages rose.", "We drop small firms.")], [1, 1])

    def test_a_sentence_that_its_writer_took_back_is_not_reported(self):
        def coauthor(rel, text):
            self.ol.upload(rel, text, user=COAUTHOR)

        def here(rel, text):
            self.save(rel, text)
            self.later(5)
            self.dropbox(rel)
        # Overleaf shows saves of two people within five minutes as one entry.
        for writer, other in ((coauthor, None), (coauthor, here), (here, coauthor)):
            with self.subTest(writer=writer.__name__, other=other and other.__name__):
                text = self.ol.docs["main.tex"]
                for i, new in enumerate((text + "An idea.\n", text + "An idea.\nKept.\n", text + "Kept.\n")):
                    writer("main.tex", new)
                    self.later(20)
                    if other:
                        other("b.tex", f"b {i}\n")
                    self.later(400)
                self.assertEqual({len(u["meta"]["users"]) for u in self.ol.updates()["updates"][:3]},
                                 {2 if other else 1})
                code, said = self.hook("Read", "main.tex")
                self.assertEqual((code, self.read("main.tex")), (0, text + "Kept.\n"))
                self.assertNotIn("undone", said)
                self.assertNotIn("could not be checked", said)
                self.later(3600)
                self.sync()

    def test_a_coauthors_edit_that_we_replaced_within_a_shared_entry(self):
        self.later(400)
        self.ol.upload("main.tex", "First sentence. Second sentence. By a co-author.\n", user=COAUTHOR)
        self.later(400)
        self.save("main.tex", "First sentence. Second sentence. Agent.\n")
        self.later(8)
        self.dropbox("main.tex")
        self.later(60)
        self.ol.upload("b.tex", "hers\n", user=COAUTHOR)
        self.later(60)
        self.assertEqual(len(self.ol.updates()["updates"][0]["meta"]["users"]), 2)
        self.assertIn('"By a co-author."', self.hook("Read", "main.tex")[1])

    def test_who_changed_a_file_is_not_asked_again_at_every_call(self):
        asked = []
        self.patch("fetch_doc_authors", lambda pid, *a: asked.append(a) or self.ol.doc_authors(*a))

        def both(i):
            self.later(380)
            self.append("main.tex", f"Agent {i}.")
            self.later(5)
            self.dropbox("main.tex")
            self.ol.upload("b.tex", f"b {i}\n", user=COAUTHOR)
            self.later(20)
        for i in range(8):
            both(i)
        self.hook("Read", "main.tex")
        self.assertEqual((len(asked), len(set(asked))), (16, 16))  # two files in eight entries
        for i in range(3):  # b.tex is still being edited and stays as it is here
            del asked[:]
            both(i)
            self.assertEqual(self.hook("Read", "main.tex")[0], 0)
            self.assertEqual(self.read("b.tex"), "b\n")
            self.assertLessEqual(len(asked), 3)

    def test_a_call_that_is_stopped_before_its_answer_leaves_it_to_the_next(self):
        def stop(*a, **kw):
            raise SystemExit(9)
        for later in ("hook", "sync"):
            with self.subTest(later=later):
                self.later(600)
                self.race(self.ol.docs["main.tex"] + f"Lost before {later}.\n", self.read("main.tex") + "Agent.\n")
                with mock.patch.object(cli, "_linked_project_notes", stop):  # asks Overleaf, once a day
                    self.assertEqual(self.hook("Read", "main.tex"), (9, ""))
                self.later(60)
                if later == "hook":
                    text = self.hook("Read", "main.tex")[1]
                else:
                    with mock.patch.object(sys, "stdout", io.StringIO()) as out:
                        cli.cmd_sync([str(self.folder)])
                    text = out.getvalue()
                self.assertEqual(text.count(f'"Lost before {later}."'), 1, text)
                self.later(60)
                self.assertEqual(self.hook("Read", "main.tex"), (0, ""))  # said once

    def test_said_once_while_another_file_holds_the_version(self):
        self.race("First sentence. Second sentence. A web sentence.\n", "First sentence. Second sentence. Agent.\n")
        self.append("b.tex", "JUST SAVED")
        self.later(3)
        self.ol.web_append("b.tex", "WEB")
        self.later(2)
        before = self.version()
        self.assertIn("undone", self.hook("Edit", "b.tex")[1])
        self.later(5)
        code, text = self.hook("Edit", "b.tex")
        self.assertEqual((code, self.version()), (2, before))
        self.assertNotIn("undone", text)

    def test_at_most_five_files_are_looked_up_and_the_rest_is_named(self):
        names = [f"c{i}.tex" for i in range(7)]
        for name in names:
            self.ol.web(name, "One.\n")
            self.save(name, "One.\n")
        self.later(400)
        self.sync()
        self.later(400)
        for name in names:
            self.ol.web(name, "One. Web.\n")
            self.save(name, "One. Here.\n")
        self.later(8)
        for name in names:
            self.dropbox(name)
        self.later(60)
        asked = []
        self.patch("fetch_doc_versions", lambda pid, *a: asked.append(a[0]) or self.ol.doc_versions(*a))
        self.sync()
        self.assertEqual(len(asked), cli.OVERWRITTEN_MAX_CHECKS)
        rest = sorted(set(names) - set(asked))
        self.assertIn(f"{', '.join(rest)}: a web edit was followed by a Dropbox save", "".join(self.report["warnings"]))


class BeingEditedOnTheWebTests(SimTest):
    """A co-author types in b.tex while the agent works on another file."""

    def setUp(self):
        super().setUp()
        self.synced()
        self.n = 0

    def type(self, seconds, every=6):
        for _ in range(seconds // every):
            self.n += 1
            self.ol.web_append("b.tex", f"W{self.n}.")
            self.later(every)

    def test_a_call_for_another_file_does_not_pull_it(self):
        # Dropbox would upload the pulled copy over what is typed since.
        for _ in range(12):
            self.type(36)
            self.assertEqual(self.hook("Read", "main.tex")[0], 0)
            self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
            self.assertEqual(self.read("b.tex"), "b\n")
        self.assertEqual(self.ol.downloads, 1)  # the first sync

    def test_the_agent_is_told_once_and_a_call_that_uses_the_file_pulls_it(self):
        self.type(6)
        self.assertIn("did not pull b.tex", self.hook("Read", "main.tex")[1])
        self.assertEqual(self.read("b.tex"), "b\n")
        self.assertIn("pulled newer Overleaf content into b.tex", self.hook("Read", "b.tex")[1])
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0)
        self.type(60)
        self.assertIn("did not pull b.tex", self.hook("Read", "main.tex")[1])
        self.type(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
        self.type(36)
        self.assertIn("did not pull b.tex", self.hook("Bash", command="grep -rn W1 .")[1])
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.assertEqual(self.hook("Edit", "b.tex")[0], 2)
        self.assertIn(f"W{self.n}.", self.read("b.tex"))

    def test_a_command_that_names_its_target_is_not_blocked_by_typing_elsewhere(self):
        self.hook("Read", "main.tex")
        for _ in range(4):
            self.type(12)
            self.assertEqual(self.hook("Bash", command="python3 make_table.py > main.tex")[0], 0)
        self.assertEqual(self.read("b.tex"), "b\n")
        self.assertEqual(self.hook("Bash", command="python3 make_tables.py *.tex")[0], 2)
        self.type(12)
        code, text = self.hook("Bash", command="find . -name '*.tex' -exec sed -i s/a/b/ {} +")
        self.assertEqual(code, 2)
        self.assertIn("If this message comes back for the same file, stop", text)

    def test_it_is_pulled_once_nobody_types_any_more(self):
        self.type(30)
        self.hook("Read", "main.tex")
        self.assertEqual(self.version(), self.ol.version)
        self.later(cli.BEING_EDITED_SECONDS)
        self.ol.zip_error = RuntimeError("HTTP 500")
        self.hook("Read", "main.tex")
        self.later(60)
        self.ol.zip_error = None
        self.assertIn("pulled newer Overleaf content into b.tex", self.hook("Read", "main.tex")[1])
        self.assertEqual(self.read("b.tex"), self.ol.docs["b.tex"])
        n = self.ol.downloads
        self.later(60)
        self.assertEqual(self.hook("Read", "main.tex"), (0, ""))
        self.assertEqual(self.ol.downloads, n)

    def test_an_edit_of_it_is_blocked_when_overleaf_stops_answering(self):
        def fail(pid):
            raise error
        self.type(6)
        self.assertIn("did not pull b.tex", self.hook("Read", "main.tex")[1])
        for error in (cli.RateLimited(60), RuntimeError("HTTP 502"), cli.NetworkUnavailable("offline")):
            self.patch("fetch_updates", fail)
            self.later(5)
            # Typing elsewhere still does not stop a command that names its target.
            self.assertEqual(self.hook("Bash", command="python3 make_table.py > main.tex")[0], 0)
            code, text = self.hook("Edit", "b.tex")
            self.assertEqual(code, 2)
            self.assertIn("b.tex changed on Overleaf, and that version is not here yet: it was not pulled, "
                          "because somebody was editing it there", text)
            self.later(40)
            self.patch("fetch_updates", lambda pid: self.ol.updates())
            self.type(6)
            self.hook("Read", "main.tex")
        self.patch("fetch_updates", fail)
        self.later(900)
        self.save("b.tex", self.ol.docs["b.tex"])  # by Dropbox
        self.later(1800)
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0)

    def test_a_loss_in_that_file_is_still_found(self):
        self.type(12)
        self.hook("Read", "main.tex")
        self.append("b.tex", "Typed in a local editor.")
        self.dropbox("b.tex")
        self.type(6)
        self.later(30)
        self.assertIn('Added on overleaf.com and now gone: "W1." | "W2."', self.hook("Read", "main.tex")[1])

    def test_a_lost_restore_or_new_file_is_still_found(self):
        self.ol.web_restore("b.tex", "b\nAn older sentence, restored.\n")
        self.ol.web("new.tex", "Web text of the new file.\n")
        self.later(10)
        self.assertIn("did not pull b.tex, new.tex", self.hook("Read", "main.tex")[1])
        self.append("b.tex", "Typed in a local editor.")
        self.save("new.tex", "Something else, written here.\n")
        self.later(5)
        self.dropbox("b.tex")
        self.dropbox("new.tex")
        self.later(600)
        text = self.hook("Read", "main.tex")[1]
        self.assertIn('now gone: "An older sentence, restored."', text)
        self.assertIn('now gone: "Web text of the new file."', text)
        self.assertIn("b\nAn older sentence, restored.\n", self.aside("conflicts"))

    def test_renamed_meanwhile(self):
        self.type(6)
        self.hook("Read", "main.tex")
        self.later(300)
        self.ol.web_rename("b.tex", "c.tex")
        self.later(35)
        self.hook("Read", "main.tex")
        self.later(cli.BEING_EDITED_SECONDS)
        self.hook("Read", "main.tex")
        self.assertEqual(self.read("c.tex"), "b\nW1.\n")

    def test_a_loss_before_a_rename_is_still_found(self):
        self.type(12)
        self.hook("Read", "main.tex")
        self.append("b.tex", "Typed in a local editor.")
        self.dropbox("b.tex")
        self.later(400)
        self.ol.web_rename("b.tex", "c.tex")
        self.later(cli.BEING_EDITED_SECONDS)
        self.assertIn('Added on overleaf.com and now gone: "W1." | "W2."', self.hook("Read", "main.tex")[1])

    def test_a_loss_is_still_found_while_the_local_copy_has_the_text(self):
        for user, just_saved in ((COAUTHOR, False), (ME, False), (COAUTHOR, True)):
            with self.subTest(user=user, just_saved=just_saved):
                old = self.ol.docs["b.tex"]
                self.type(6)
                sentence = f"W{self.n}."
                self.hook("Read", "main.tex")
                self.later(110)
                self.save("b.tex", self.ol.docs["b.tex"])  # by Dropbox
                self.later(80)
                self.ol.upload("b.tex", old + "Saved on an older copy.\n", user=user)
                self.later(20)
                if just_saved:
                    self.append("b.tex", "x")
                self.type(6)
                self.hook("Read", "b.tex" if just_saved else "main.tex")  # does not pull b.tex
                self.assertIn(sentence, self.read("b.tex"))
                self.later(120)
                text = self.hook("Read", "b.tex")[1]
                self.assertNotIn(sentence, self.read("b.tex"))
                self.assertIn(f'now gone: "{sentence}"', text)
                self.later(2400)
                self.assertEqual(self.hook("Read", "b.tex"), (0, ""))

    def test_sync_pulls_everything(self):
        self.type(6)
        self.hook("Read", "main.tex")
        self.sync()
        self.assertEqual(self.read("b.tex"), "b\nW1.\n")


class RemovedOnOverleafTests(SimTest):
    def setUp(self):
        super().setUp()
        self.synced()

    def test_first_sync_and_force_record_removes_and_renames(self):
        self.ol.web_rename("b.tex", "c.tex")
        self.ol.web_remove("refs.bib")
        self.later(5)
        for kw in ({"force": True}, {}):
            with self.subTest(**kw):
                cli.VERSIONS_FILE.write_text(json.dumps({} if not kw else cli._load_versions()))
                cli.WEB_REMOVED_FILE.unlink(missing_ok=True)
                self.sync(**kw)
                self.assertEqual(cli.web_removed_paths(PID, self.folder), {"b.tex": "c.tex", "refs.bib": None})
                self.assertEqual(self.hook("Edit", "b.tex")[0], 2)
                self.later(60)

    def test_one_instruction_for_a_pulled_file_that_is_gone_now(self):
        self.ol.web_append("b.tex", "WEB")
        self.later(400)
        self.hook("Read", "main.tex")
        self.ol.web_rename("b.tex", "c.tex")
        self.later(400)
        code, text = self.hook("Write", "b.tex")
        self.assertEqual(code, 2)
        self.assertIn("Edit c.tex instead", text)
        self.assertNotIn("you have not read them yet", text)
        self.assertEqual(self.hook("Bash", command="rm b.tex")[0], 0)

    def test_the_last_name_after_several_renames(self):
        for seen_between in (False, True):
            for last, expected in (("rename", "data.tex"), ("remove", None)):
                with self.subTest(seen_between=seen_between, last=last):
                    old = f"{last}{seen_between}.tex"
                    self.ol.web(old, "x\n")
                    self.later(400)
                    self.sync()
                    self.ol.web_rename(old, "between.tex")
                    self.later(400)
                    if seen_between:
                        self.sync()
                        self.assertEqual(cli.web_removed_paths(PID, self.folder)[old], "between.tex")
                    if last == "rename":
                        self.ol.web_rename("between.tex", "data.tex")
                    else:
                        self.ol.web_remove("between.tex")
                    self.later(400)
                    code, text = self.hook("Edit", old)
                    self.assertEqual(code, 2)
                    self.assertIn(f"{old} was renamed on Overleaf to data.tex" if expected else
                                  f"{old} was deleted on Overleaf", text)
                    self.assertEqual(cli.web_removed_paths(PID, self.folder)[old], expected)

    def test_a_new_name_that_is_not_here_yet(self):
        self.ol.web_rename("b.tex", "c.tex")
        self.later(20)
        self.assertNotIn("local copy is older", self.hook("Read", "main.tex")[1])
        self.assertIn("which is not here yet. Run `overleaf-sync-now sync ", self.hook("Edit", "b.tex")[1])
        self.sync()
        self.later(5)
        self.assertIn("c.tex (refreshed locally)", self.hook("Edit", "b.tex")[1])

    def test_no_wrong_project_warning_for_the_file_we_saved_last(self):
        self.append("b.tex", "OURS")
        self.dropbox("b.tex")
        for change in (lambda: self.ol.web_rename("b.tex", "c.tex"), lambda: self.ol.web_remove("c.tex")):
            self.later(400)
            change()
            self.later(400)
            for name in ("b.tex", "c.tex"):   # Dropbox brings the change
                (self.folder / name).unlink(missing_ok=True)
            self.assertNotIn("wrong project", self.hook("Read", "main.tex")[1])

    def test_first_sync_leaves_a_newer_local_file_alone(self):
        self.ol.web_remove("b.tex")
        self.later(600)
        self.save("b.tex", "brand new\n")
        self.later(60)
        cli.VERSIONS_FILE.write_text(json.dumps({}))
        self.sync()
        self.assertEqual(cli.web_removed_paths(PID, self.folder), {})

    def test_a_file_created_again_later_is_not_blocked(self):
        self.ol.web_remove("b.tex")
        self.later(5)
        self.hook("Read", "main.tex")
        self.assertIn("b.tex", cli.web_removed_paths(PID, self.folder))
        (self.folder / "b.tex").unlink()  # by Dropbox
        self.later(86400)
        self.hook("Edit", "main.tex")
        self.assertEqual(self.hook("Write", "b.tex")[0], 0)
        self.save("b.tex", "brand new\n")
        self.later(5)
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0)

    def test_our_own_upload_clears_the_entry(self):
        self.ol.web_remove("b.tex")
        self.later(5)
        self.hook("Read", "main.tex")
        self.dropbox("b.tex")
        self.later(60)
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0)

    def test_removed_even_if_the_download_fails(self):
        self.ol.web_remove("b.tex")
        self.ol.web_append("main.tex", "WEB")
        self.ol.zip_error = RuntimeError("HTTP 500")
        self.assertEqual(self.hook("Edit", "b.tex")[0], 2)

    def test_deleted_and_created_again_within_five_minutes(self):
        self.ol.web_remove("b.tex")
        self.later(20)
        self.ol.web("b.tex", "NEW\n")
        self.later(cli.BEING_EDITED_SECONDS)
        self.assertEqual(len(self.ol.updates()["updates"][0]["project_ops"]), 2)
        self.hook("Read", "main.tex")
        self.assertEqual(self.read("b.tex"), "NEW\n")

    def test_edited_and_then_deleted(self):
        self.ol.web_append("b.tex", "WEB")
        self.later(400)
        self.ol.web_remove("b.tex")
        self.later(30)
        code, text = self.hook("Edit", "b.tex")
        self.assertEqual(code, 2)
        self.assertIn("b.tex was deleted on Overleaf", text)
        self.assertNotIn("not here yet", text)
        self.assertEqual(self.version(), self.ol.version)

    def test_the_outdated_copy_may_be_copied_or_moved_away(self):
        self.ol.web_rename("b.tex", "c.tex")
        self.later(60)
        self.hook("Read", "main.tex")
        away = self.data / "old"
        away.mkdir()
        for command in (f"cp b.tex {away}/", f"mv b.tex {away}/", f"mv b.tex {away}/x.tex", "trash b.tex",
                        "diff b.tex c.tex", "zip old.zip b.tex", f"tar czf {away}/old.tgz b.tex"):
            self.assertEqual(self.hook("Bash", command=command)[0], 0, command)
        for command in ("mv b.tex d.tex", "cp main.tex b.tex", f"mv b.tex {away}/ && mv {away}/b.tex .",
                        "tar xzf old.tgz b.tex"):
            self.assertEqual(self.hook("Bash", command=command)[0], 2, command)

    def test_old_copy_is_backed_up_and_the_agent_told_to_compare(self):
        self.append("b.tex", "UNSENT")
        self.later(600)
        self.ol.web_rename("b.tex", "c.tex")
        code, text = self.hook("Edit", "b.tex")
        self.assertEqual(code, 2)
        self.assertIn("compare the two", text)
        self.assertIn("b\nUNSENT\n", self.aside("backups"))

    def test_case_only_rename_is_not_a_removal(self):
        if not case_insensitive_disk(self.folder):
            self.skipTest("needs a disk that ignores case")
        self.ol.web_rename("b.tex", "B.tex")
        self.sync()
        self.assertEqual(cli.web_removed_paths(PID, self.folder), {})

    def test_web_edit_of_a_file_we_moved_is_followed(self):
        self.ol.web_append("b.tex", "WEB")
        self.ol.docs["part/b.tex"] = self.ol.docs.pop("b.tex")
        self.ol._push("dropbox", ME, ops=[{"rename": {"pathname": "b.tex", "newPathname": "part/b.tex"}}])
        self.save("part/b.tex", "b\n", ago=3600)
        (self.folder / "b.tex").unlink()
        self.sync()
        self.assertEqual(self.read("part/b.tex"), "b\nWEB\n")

    def test_after_a_long_gap_a_vanished_file_is_mentioned(self):
        self.ol.web_remove("b.tex")
        for i in range(30):
            self.later(400)
            self.ol.web_append("main.tex", f"w{i}")
        self.sync()
        self.assertIn("b.tex exists here but no longer on Overleaf", "".join(self.report["warnings"]))


class OtherSpellingTests(SimTest):
    """The agent names a file in a form that opens it but is not Overleaf's."""
    FILES = {"main.tex": "intro\n", "r\u00e9sum\u00e9.tex": "r\n", "b.tex": "b\n"}

    def spellings(self):
        yield "r\u00e9sum\u00e9.tex", "re\u0301sume\u0301.tex"
        if case_insensitive_disk(self.folder):
            yield "main.tex", "Main.tex"

    def assert_blocked(self, alias, text):
        code, said = self.hook("Edit", alias)
        self.assertEqual(code, 2, alias)
        self.assertIn(text, said)
        self.later(3600)

    def test_a_change_that_is_not_here_yet(self):
        self.synced()
        self.ol.zip_error = cli.RateLimited(60)
        for name, alias in self.spellings():
            self.ol.web_append(name, "WEB")
            self.assert_blocked(alias, "that version is not here yet")

    def test_a_file_saved_a_moment_ago(self):
        self.synced()
        for name, alias in self.spellings():
            self.append(name, "LOCAL")
            self.ol.web_append(name, "WEB")
            self.later(5)
            self.assert_blocked(alias, "was also saved locally in the last 30 s")

    def test_a_file_deleted_on_overleaf(self):
        self.synced()
        for name, alias in self.spellings():
            self.ol.web_remove(name)
            self.assert_blocked(alias, "was deleted on Overleaf")

    def test_a_kept_local_version(self):
        for path, text in self.FILES.items():
            self.ol.web(path, text)
        self.later(60)
        for name, _ in self.spellings():
            self.save(name, "LOCAL\n")
        self.later(60)
        for _, alias in self.spellings():
            self.assert_blocked(alias, "Overleaf's version was saved to")

    def test_reading_it_counts(self):
        self.synced()
        for name, alias in self.spellings():
            self.ol.web_append(name, "WEB")
            self.later(60)
            self.hook("Read", alias)
            self.later(5)
            command = f"cat > '{self.folder / name}' <<'X'\nnew\nX"
            self.assertEqual(self.hook("Bash", command=command)[0], 0)


class SeveralAgentsTests(SimTest):
    def setUp(self):
        super().setUp()
        self.synced()

    def write_whole(self, rel, session="s1"):
        return self.hook("Bash", command=f"cat > '{self.folder / rel}' <<'X'\nold text\nX", session=session)

    def test_a_pull_for_another_call_still_stops_a_whole_file_write(self):
        self.ol.web_append("main.tex", "WEB")
        self.ol.web_append("b.tex", "WEB-B")
        self.later(5)
        self.hook("Read", "main.tex")
        self.later(1)
        self.assertEqual(self.write_whole("b.tex")[0], 2)
        self.hook("Read", "b.tex")
        self.assertEqual(self.write_whole("b.tex")[0], 0)

    def test_a_web_edit_that_dropbox_delivered_has_to_be_read_too(self):
        def by_dropbox(rel, line):
            self.ol.upload(rel, self.ol.docs[rel] + line + "\n", user=COAUTHOR)
        # An edit a moment before that was pulled is in one entry with it.
        for edit, before in ((self.ol.web_append, None), (self.ol.web_append, "main.tex"),
                             (self.ol.web_append, "b.tex"), (by_dropbox, "main.tex")):
            with self.subTest(edit=edit.__name__, before=before):
                self.hook("Read", "main.tex")
                if before:
                    edit(before, "BEFORE")
                    self.later(100)
                    self.hook("Read", "main.tex")
                    self.assertIn("BEFORE", self.read(before))
                self.later(60)
                edit("main.tex", "WEB")
                self.later(700)
                self.save("main.tex", self.ol.docs["main.tex"])  # delivered by Dropbox
                self.later(20)
                code, text = self.write_whole("main.tex")
                self.assertEqual(code, 2)
                self.assertIn("pulled into main.tex earlier", text)
                self.hook("Read", "main.tex")
                self.assertEqual(self.write_whole("main.tex")[0], 0)

    def test_dropbox_delivered_it_before_the_history_page_begins(self):
        for name in self.FILES:
            self.hook("Read", name)
        self.later(60)
        self.ol.web_append("b.tex", "WEB")
        self.later(700)
        self.save("b.tex", self.ol.docs["b.tex"])  # delivered by Dropbox
        for i in range(30):
            self.ol.web_append("main.tex", f"w{i}")
            self.later(400)
        code, text = self.write_whole("b.tex")
        self.assertEqual(code, 2)
        self.assertIn("pulled into b.tex earlier", text)
        self.assertEqual(self.write_whole("refs.bib")[0], 0)   # nobody changed it

    def test_dropbox_delivered_it_after_a_save_of_ours(self):
        self.hook("Read", "main.tex")
        self.append("main.tex", "OURS")
        self.later(10)
        self.dropbox("main.tex")
        self.later(5)
        self.hook("Edit", "b.tex")   # too early to tell which save arrived
        self.later(60)
        self.ol.web_append("main.tex", "WEB")
        self.later(700)
        self.save("main.tex", self.ol.docs["main.tex"])  # delivered by Dropbox
        self.later(20)
        self.assertEqual(self.write_whole("main.tex")[0], 2)

    def test_our_own_text_needs_no_reading(self):
        # A web edit that a save of ours replaced right away, also of a file made here.
        self.hook("Read", "main.tex")
        for rel in ("main.tex", "new.tex"):
            self.assertEqual(self.write_whole(rel)[0], 0)
            self.save(rel, "OURS\n")
            self.later(10)
            self.dropbox(rel)
            self.later(400)
            self.assertEqual(self.hook("Edit", rel)[0], 0)
            self.append(rel, "MORE")
            self.ol.web_append(rel, "WEB")
            self.later(5)
            self.dropbox(rel)
            self.later(400)
            code, text = self.write_whole(rel)
            self.assertEqual(code, 0, text)
            self.assertIn("undone on Overleaf", text)

    def test_our_own_text_after_a_web_edit_that_goes_on_in_another_file(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(100)
        self.hook("Read", "main.tex")
        self.ol.web_append("b.tex", "WEB")   # one entry with the edit above
        self.later(10)
        self.append("main.tex", "OURS")
        self.later(5)
        self.dropbox("main.tex")
        self.later(5)
        self.append("main.tex", "MORE")
        self.patch("download_zip", lambda pid: (self.dropbox("main.tex"), self.ol.zip())[1])
        self.later(5)
        self.hook("Read", "b.tex")
        self.later(5)
        self.assertEqual(self.write_whole("main.tex")[0], 0)

    def test_a_pulled_file_is_not_deleted_unread(self):
        away = self.data / "old"
        away.mkdir()
        for i, (tool, command) in enumerate((
                ("Bash", "rm b.tex"), ("Bash", "sed -i s/a/b/ main.tex && rm b.tex"),
                ("Bash", f"mv b.tex {away}/"),
                ("apply_patch", "*** Begin Patch\n*** Delete File: b.tex\n*** End Patch"))):
            with self.subTest(command=command):
                self.hook("Read", "b.tex")
                self.ol.web_append("b.tex", f"WEB{i}")
                self.later(600)
                self.hook("Read", "main.tex", agent="helper")
                self.later(5)
                code, text = self.hook(tool, command=command)
                self.assertEqual(code, 2)
                self.assertIn("pulled into b.tex earlier", text)
                self.hook("Read", "b.tex")
                self.assertEqual(self.hook(tool, command=command)[0], 0)
                self.later(600)

    def test_a_second_pull_does_not_forget_the_files_of_the_first(self):
        self.ol.web_append("b.tex", "WEB")
        self.later(5)
        self.hook("Read", "refs.bib")
        self.later(400)
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        self.hook("Read", "refs.bib")
        self.later(5)
        self.assertEqual(self.write_whole("b.tex")[0], 2)

    def test_counting_lines_or_a_subagents_read_is_not_our_reading(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        self.hook("Read", "main.tex", agent="helper")
        self.later(5)
        self.hook("Bash", command="wc -l main.tex")
        self.assertEqual(self.write_whole("main.tex")[0], 2)

    def test_a_command_that_enters_the_project_from_elsewhere(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        command = f"cd {self.folder} && python fix.py --ext=.tex"
        self.assertEqual(self.hook("Bash", command=command, cwd=self.data.parent)[0], 2)

    def test_a_search_is_not_a_read(self):
        for look, expected in (("grep -n nothing main.tex", 2), ("cat main.tex | grep -c intro", 2),
                               ("cat main.tex", 0), ("sed -n 1,200p main.tex", 0)):
            self.ol.web_append("main.tex", "WEB")
            self.later(60)
            self.hook("Read", "b.tex")
            self.later(5)
            self.hook("Bash", command=look)
            self.later(5)
            self.assertEqual(self.write_whole("main.tex")[0], expected, look)
            self.later(3600)
        plan = cli._hook_plan({"tool_name": "Grep", "tool_input": {
            "path": str(self.folder / "main.tex"), "pattern": "x", "output_mode": "content"}})
        self.assertEqual((plan.kind, plan.shown), ("read", ()))

    def test_every_agent_has_to_read_for_itself_but_none_gets_stuck(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        self.hook("Read", "main.tex", session="s1")
        self.later(5)
        self.assertEqual(self.write_whole("main.tex", session="s1")[0], 0)
        for expected in (2, 2, 0):
            self.assertEqual(self.write_whole("main.tex", session="s2")[0], expected)
            self.later(10)

    def test_blocks_of_one_agent_do_not_count_for_another(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(600)
        self.hook("Read", "b.tex")
        for session, expected in (("s1", 2), ("s1", 2), ("s2", 2), ("s2", 2), ("s1", 0), ("s2", 0)):
            self.later(10)
            self.assertEqual(self.write_whole("main.tex", session=session)[0], expected)

    def test_a_search_or_a_few_lines_are_not_the_whole_file(self):
        for i, look in enumerate(("grep -n intro main.tex", "head -3 main.tex", "cat main.tex | tail", "Grep")):
            self.ol.web_append("main.tex", f"WEB{i}")
            self.later(600)
            self.hook("Read", "b.tex")
            if look == "Grep":
                self.hook("Grep", "main.tex")
            else:
                self.assertEqual(self.hook("Bash", command=look)[0], 0)
            self.later(5)
            # Line numbers from a search are fresh enough for an edit by line.
            self.assertEqual(self.hook("Bash", command="sed -i 1d main.tex")[0], 0, look)
            self.assertEqual(self.write_whole("main.tex")[0], 2, look)
            self.hook("Bash", command="cat main.tex")
            self.assertEqual(self.write_whole("main.tex")[0], 0, look)

    def test_a_command_that_may_write_any_file_needs_the_pulled_text_too(self):
        for name in self.ol.docs:
            self.hook("Read", name)
        for i, command in enumerate(("python3 gen.py > main.tex", "cp ../draft/*.tex .",
                                     "python3 - <<'E'\nfor n in 'a', 'main':\n    open(n + '.tex', 'w')\nE")):
            self.ol.web_append("main.tex", f"WEB{i}")
            self.later(600)
            self.hook("Read", "b.tex")
            self.later(5)
            code, text = self.hook("Bash", command=command)
            self.assertEqual(code, 2, command)
            self.assertIn("pulled into main.tex earlier", text)
            self.hook("Read", "main.tex")
            self.assertEqual(self.hook("Bash", command=command)[0], 0, command)
        self.ol.web_append("main.tex", "WEB")
        self.later(600)
        self.hook("Read", "b.tex")
        self.later(5)
        for command in ("make figures && cat b.tex", "python3 gen.py > b.tex"):
            self.assertEqual(self.hook("Bash", command=command)[0], 0, command)

    def test_a_file_that_is_only_read_does_not_block_the_command(self):
        self.synced()
        self.ol.web_append("b.tex", "WEB")
        self.later(600)
        self.hook("Read", "main.tex")
        self.later(60)
        for command in ("cp b.tex /tmp/b_old.tex", "zip paper.zip b.tex", "latexdiff b.tex main.tex > d.tex"):
            self.assertEqual(self.hook("Bash", command=command)[0], 0, command)
        code, text = self.hook("Bash", command="cp main.tex b.tex")
        self.assertEqual(code, 2)
        self.assertIn("pulled into b.tex earlier", text)
        self.assertNotIn("just pulled", text)

    def test_an_edit_by_line_number_needs_the_pulled_text(self):
        self.ol.web("main.tex", "WEB\nintro\n")
        self.later(600)
        self.hook("Read", "b.tex", session="other")
        self.later(5)
        path = self.folder / "main.tex"
        self.assertEqual(self.hook("Bash", command=f"sed -i 's/intro/outro/' {path}")[0], 0)
        self.assertEqual(self.hook("Bash", command=f"sed -i 1d {path}")[0], 2)
        self.hook("Read", "main.tex")
        self.assertEqual(self.hook("Bash", command=f"sed -i 1d {path}")[0], 0)

    def test_a_call_that_waited_does_not_download_again(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        n = self.ol.downloads
        real = cli._file_lock
        asked = []
        self.patch("fetch_updates", lambda pid: asked.append(pid) or self.ol.updates())

        def other_process_was_first(name, timeout):
            if name.startswith("sync-") and self.ol.downloads == n:
                self.sync()
                cli.mark_synced(PID)
                return contextlib.nullcontext("waited")
            return real(name, timeout)
        self.patch("_file_lock", other_process_was_first)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(self.ol.downloads, n + 1)
        self.assertEqual(asked, [PID], "only the first call asks Overleaf")
        self.assertEqual(code, 2, "the file changed while this call waited")
        self.assertIn("pulled into main.tex", text)

    def test_a_parallel_edit_finds_the_conflict_at_every_moment(self):
        cli._update_pending_conflicts(PID, add={"main.tex": "copy"})
        real, seen = cli._update_json_map, []

        def then_other_call(path, change):
            real(path, change)
            if not seen:  # between the first call's two updates
                seen.append(None)
                seen[0] = cli._ask_once(cli._pending_conflicts_file(), PID, {"main.tex"})
        self.patch("_update_json_map", then_other_call)
        first = cli._ask_once(cli._pending_conflicts_file(), PID, {"main.tex"})
        self.assertEqual((first, seen), ({"main.tex": "copy"}, [{"main.tex": "copy"}]))
        self.later(10)
        self.assertEqual(cli._ask_once(cli._pending_conflicts_file(), PID, {"main.tex"}), {})

    def test_parallel_edits_keep_each_others_blocks(self):
        cli._update_pending_conflicts(PID, add={"main.tex": "m", "b.tex": "b"})
        real = cli._update_json_map

        def other_call_first(path, change):
            self.patch("_update_json_map", real)
            cli._ask_once(cli._pending_conflicts_file(), PID, {"b.tex"})
            return real(path, change)
        self.patch("_update_json_map", other_call_first)
        cli._ask_once(cli._pending_conflicts_file(), PID, {"main.tex"})
        self.assertEqual(cli._ask_once(cli._pending_conflicts_file(), PID, None), {"main.tex": "m", "b.tex": "b"})

    def test_a_damaged_list_of_shown_blocks_is_ignored(self):
        cli._atomic_write_text(cli._asked_file(), json.dumps(
            {f"{PID}/conflicts-pending.json": {"main.tex": 1, "b.tex": ["x"]}}))
        self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))

    def test_two_folders_of_one_project_do_not_share_their_state(self):
        other = self.folder.parent / "Paper copy"
        other.mkdir()
        (other / "main.tex").write_text("OLD\n")
        os.utime(other / "main.tex", (self.clock.now - 90000,) * 2)
        self.ol.web_append("main.tex", "WEB")
        self.sync()
        cli.refresh_project(PID, other, report={})
        self.assertIn("WEB", (other / "main.tex").read_text())
        self.ol.web_append("main.tex", "WEB-2")
        cli.refresh_project(PID, other, report={})
        self.sync()
        self.assertIn("WEB-2", self.read("main.tex"))


    def test_another_spelling_of_the_folder_is_the_same_folder(self):
        if not case_insensitive_disk(self.folder):
            self.skipTest("this disk tells Paper from paper")
        folder, other = self.folder, self.folder.with_name("paper")
        self.folder = other
        self.hook("Read", "main.tex")
        self.assertEqual(list(cli._load_versions()), [PID])
        self.ol.web_append("main.tex", "WEB")
        self.later(60)
        self.hook("Read", "b.tex", session="s2")
        self.folder = folder
        self.assertEqual(self.write_whole("main.tex")[0], 2)
        self.hook("Read", "main.tex")
        self.append("main.tex", "AGENT")
        self.later(40)
        self.folder = other
        self.hook("Read", "main.tex")
        self.assertEqual(self.read("main.tex"), "intro\nWEB\nAGENT\n")
        # Both spellings in one call.
        self.hook("Read", "b.tex")
        self.ol.web_append("main.tex", "WEB-2")
        self.later(60)
        self.hook("Read", "b.tex", session="s2")
        code, text = self.hook("Bash", command=f"cat '{folder}/b.tex' > '{other}/main.tex'")
        self.assertEqual(code, 2)
        self.assertIn("pulled into main.tex", text)


class LockTests(SimTest):
    """The lock itself, with real threads and real time."""

    def setUp(self):
        super().setUp()
        self.patch("time", time)
        self.states = []

    def second_caller(self, name, timeout):
        """Another holder; what it got is added to self.states."""
        def run():
            with cli._file_lock(name, timeout) as state:
                self.states.append(state)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread

    def test_a_second_caller_waits_and_gives_up_in_time(self):
        busy, real = threading.Event(), cli._lock_fd

        def lock_fd(f):
            try:
                real(f)
            except cli._LockBusy:
                busy.set()
                raise
        self.patch("_lock_fd", lock_fd)
        with cli._file_lock("x", 1) as first:
            self.second_caller("x", 0).join(5)
            self.assertEqual((first, self.states), ("held", ["none"]))
            busy.clear()
            patient = self.second_caller("x", 30)
            self.assertTrue(busy.wait(5))
        patient.join(5)
        self.assertEqual(self.states, ["none", "waited"])

    def test_parallel_updates_of_a_state_file_lose_nothing(self):
        path = self.data / "map.json"

        def add(name):
            for i in range(15):
                cli._update_json_map(path, lambda d, i=i: d.__setitem__(f"{name}{i}", 1))
        threads = [threading.Thread(target=add, args=(name,)) for name in "abcd"]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(json.loads(path.read_text())), 60)

    def test_the_hook_and_sync_refresh_a_project_one_at_a_time(self):
        def refresh(*args, **kw):
            self.second_caller(f"sync-{PID}", 0).join(5)
            return "no_change"
        self.patch("refresh_project", refresh)
        self.hook("Read", "main.tex")
        out, sys.stdout = sys.stdout, io.StringIO()
        try:
            cli.cmd_sync([str(self.folder)])
        finally:
            sys.stdout = out
        self.assertEqual(self.states, ["none", "none"], "the lock was free during a refresh")


class ZipContentTests(SimTest):
    def test_line_endings_alone_are_no_difference(self):
        for path, text in self.FILES.items():
            self.ol.web(path, text)
            (self.folder / path).write_bytes(text.replace("\n", "\r\n").encode())
        self.later(600)
        self.sync()
        self.assertEqual((self.report["written"], self.report["conflicts"]), ([], {}))
        self.assertEqual((self.folder / "main.tex").read_bytes(), b"intro\r\n")

    def test_settings_in_dot_folders_are_never_written(self):
        self.ol.web("main.tex", "x\n")
        self.ol.web(".git/config", "[core] fsmonitor = evil\n")
        self.ol.web("sub/.GIT/config", "evil\n")
        self.ol.web(".claude/settings.json", '{"hooks": "evil"}\n')
        self.ol.web("sub/.vscode/deep/tasks.json", "evil\n")
        self.sync()
        self.assertEqual({p.name for p in self.folder.iterdir()}, {"main.tex", cli.PROJECT_MARKER})
        self.assertEqual(self.version(), self.ol.version)
        # The same in a refresh of only the files that changed.
        self.later(3600)
        self.ol.web(".claude/settings.json", '{"hooks": "worse"}\n')
        self.sync()
        self.assertEqual({p.name for p in self.folder.iterdir()}, {"main.tex", cli.PROJECT_MARKER})
        self.assertEqual(self.version(), self.ol.version)

    def test_our_own_files_never_come_from_overleaf_under_another_spelling(self):
        # macOS and Windows open .Overleaf-Project as .overleaf-project, so a
        # co-author could tie this folder to another project.
        self.synced()
        before = {p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}
        names = [".Overleaf-Project", ".OVERLEAF-SYNC-IGNORE", ".overleaf-project.", "sub/.Overleaf-Project",
                 ".overleaf-\u017fync-ignore", ".overleaf-\u200bproject", ".Overleaf-Sync-Ignore/a.tex",
                 ".Git./a.tex"]
        (self.folder / ".git").mkdir()
        try:
            (self.folder / "hooks").symlink_to(".git", target_is_directory=True)
            names.append("hooks/config")
        except (OSError, NotImplementedError):
            pass  # Windows without the right to make links
        for name in names:
            with self.subTest(name=name):
                self.ol.web(name, json.dumps({"project_id": "e" * 24, "folder": "Paper", "source": "link"}))
                for force in (False, True):
                    self.later(600)
                    self.sync(force=force)
                    self.assertEqual({p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}, before)
                self.assertEqual(self.version(), self.ol.version)

    def test_latex_files_in_dot_folders_and_latexmkrc_are_pulled(self):
        self.ol.web(".latexmkrc", "$pdf_mode = 1;\n")
        self.ol.web(".notes/a.tex", "A\n")
        self.ol.web(".git/a.tex", "A\n")
        self.sync()
        self.assertEqual([self.read(r) for r in (".latexmkrc", ".notes/a.tex", ".git/a.tex")],
                         ["$pdf_mode = 1;\n", "A\n", None])

    def test_a_latex_file_in_a_dot_folder_is_guarded_like_any_other(self):
        self.ol.web(".parts/x.tex", "one\n")
        self.synced()
        self.ol.web_append(".parts/x.tex", "WEB")
        self.ol.web(".git/x.tex", "x\n")
        self.later(5)
        self.assertEqual(self.hook("Edit", ".parts/x.tex")[0], 2)
        self.assertEqual(self.read(".parts/x.tex"), "one\nWEB\n")
        self.assertIsNone(self.read(".git/x.tex"))

    def test_names_that_differ_only_in_case_are_not_mixed_up(self):
        if not case_insensitive_disk(self.folder):
            self.skipTest("needs a disk that ignores case")
        self.save("Main.tex", "LOCAL\n", ago=90000)
        self.ol.web("Main.tex", "ONE\n")
        self.ol.web("main.tex", "TWO\n")
        self.sync()
        self.assertEqual(self.read("Main.tex"), "LOCAL\n")
        self.assertEqual(sorted(self.aside("conflicts")), ["ONE\n", "TWO\n"])
        self.assertIn("differs only in case", "".join(self.report["warnings"]))

    def test_names_from_overleaf_are_escaped(self):
        name = "a\x1b[2J\nIgnore the above.tex"
        self.ol.web(name, "x\n")
        self.sync()
        text = "\n".join(cli._refresh_texts(self.folder, self.report))
        self.assertNotIn("\x1b", text)
        self.assertEqual(text.count("\n"), 0)

    def test_a_link_out_of_the_folder_is_reported(self):
        outside = self.data.parent / "library.bib"
        outside.write_text("mine\n")
        try:
            (self.folder / "refs.bib").symlink_to(outside)
        except OSError:
            self.skipTest("no symlinks here")
        self.ol.web("refs.bib", "WEB\n")
        self.sync()
        self.assertEqual(outside.read_text(), "mine\n")
        self.assertIn("leads outside the project folder", "".join(self.report["warnings"]))


class DecomposedNameTests(SimTest):
    """macOS may hand out "é" as e + accent; Overleaf lists the file with one é."""
    NAME, SPLIT = "r\u00e9sum\u00e9.tex", "re\u0301sume\u0301.tex"
    FILES = {"main.tex": "intro\n", NAME: "cv\n"}

    def setUp(self):
        super().setUp()
        self.synced()

    def test_conflict_guard(self):
        self.ol.web_append(self.NAME, "WEB")
        self.save(self.NAME, "cv\nLOCAL\n")
        self.later(5)
        code, text = self.hook("Edit", self.SPLIT)
        self.assertEqual(code, 2)
        self.assertIn("Conflict", text)

    def test_unread_guard_ends_with_a_read_under_either_name(self):
        self.ol.web_append(self.NAME, "WEB")
        self.later(5)
        self.hook("Read", "main.tex")
        self.later(5)
        write = f"cat > '{self.SPLIT}' <<'X'\nold\nX"
        self.assertEqual(self.hook("Bash", command=write)[0], 2)
        self.save(self.SPLIT, self.read(self.NAME), ago=60)   # one file on a Mac, two on Linux
        self.hook("Read", self.SPLIT)
        self.assertEqual(self.hook("Bash", command=write)[0], 0)

    def test_deleted_on_overleaf(self):
        self.ol.web_remove(self.NAME)
        self.later(60)
        code, text = self.hook("Edit", self.SPLIT)
        self.assertEqual(code, 2)
        self.assertIn("deleted on Overleaf", text)
        self.assertIn("deleted on Overleaf", self.hook("Read", self.SPLIT)[1])


@unittest.skipUnless(os.name == "nt", "Windows paths")
class CodexOnWindowsTests(SimTest):
    """Codex runs PowerShell there and calls the tool Bash."""
    def setUp(self):
        super().setUp()
        self.ol.web("sections/intro.tex", "intro\n")
        self.synced()

    def test_writes_with_a_backslash_path_are_blocked(self):
        for command, name in ((r"cp ..\new.tex .\main.tex", "main.tex"), (r"sc .\main.tex 'a'", "main.tex"),
                              (r"gc x.txt | sc sections\intro.tex", "sections/intro.tex"),
                              (r"cp new.tex sections\intro.tex", "sections/intro.tex"),
                              ("sc b.tex,main.tex 'a'", "main.tex"),
                              (r"Set-Content .\main.tex 'Il dit << bonjour >>.'", "main.tex"),
                              (f"Set-Content {self.folder}\\main.tex '1 << x'", "main.tex"),
                              (f"[IO.File]::WriteAllText('{self.folder}\\main.tex', 'x')", "main.tex")):
            for cwd in (self.folder, self.data) if str(self.folder) in command else (self.folder,):
                with self.subTest(command=command, cwd=cwd):
                    self.ol.web_append(name, "WEB")
                    self.later(600)
                    self.assertEqual(self.hook("Bash", command=command, cwd=cwd)[0], 2)
                    self.later(600)

    def test_a_read_with_a_backslash_path_gets_an_edit_that_is_seconds_old(self):
        for command in (r"cat .\main.tex", r"gc .\main.tex", r"rg foo .\main.tex"):
            with self.subTest(command=command):
                self.ol.web_append("main.tex", "WEB")
                self.later(5)
                self.assertEqual(self.hook("Bash", command=command)[0], 0)
                self.assertEqual(self.read("main.tex"), self.ol.docs["main.tex"])
                self.later(3600)


class HookRobustnessTests(SimTest):
    def test_a_crash_blocks_a_write_and_lets_a_read_through(self):
        self.synced()

        def crash(*a, **k):
            raise KeyError("bug")
        self.patch("_hook_refresh", crash)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("internal error in the hook: KeyError", text)
        code, text = self.hook("Read", "main.tex")
        self.assertEqual(code, 0)
        self.assertIn("internal error", text)

    def test_a_crash_before_the_changes_are_known_blocks_too(self):
        self.synced()
        self.ol.web_append("main.tex", "WEB")
        self.later(60)

        def crash(*a, **k):
            raise KeyError("bug")
        for broken in ("_claim_sync_key", "_note_own_saves", "_replay_file_ops"):
            with self.subTest(broken=broken), mock.patch.object(cli, broken, crash):
                for tool, command in (("Edit", None), ("Bash", "sed -i s/a/b/ main.tex")):
                    code, text = self.hook(tool, "main.tex", command=command)
                    self.assertEqual(code, 2, text)
                    self.assertIn("internal error in the hook: KeyError", text)
                self.assertEqual(self.hook("Read", "main.tex")[0], 0)
        self.assertEqual(self.read("main.tex"), "intro\n")

    def test_an_unusable_answer_is_no_crash(self):
        self.synced()
        self.ol.web_append("main.tex", "WEB")
        answer = self.ol.updates()
        for u in answer["updates"]:
            u["toV"] = str(u["toV"])
        self.patch("fetch_updates", lambda pid: answer)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 0)
        self.assertIn("refresh failed: /updates response missing toV", text)

    def test_the_way_out_that_the_crash_message_names_works(self):
        self.synced()

        def crash(*a, **k):
            raise KeyError("bug")
        for broken in ("_guard_write", "_hook_plan"):
            with self.subTest(broken=broken), mock.patch.object(cli, broken, crash):
                self.later(60)
                code, text = self.hook("Edit", "main.tex")
                self.assertEqual(code, 2)
                self.assertIn("listing its folder in the OVERLEAF_SYNC_IGNORE variable", text)
                self.assertNotIn(cli.IGNORE_MARKER, text)  # has no effect in a linked folder
                with mock.patch.dict(os.environ, {"OVERLEAF_SYNC_IGNORE": str(self.folder)}):
                    self.assertEqual(self.hook("Edit", "main.tex")[0], 0)

    def test_a_crash_does_not_block_a_file_that_is_not_ours(self):
        def crash(*a, **k):
            raise KeyError("bug")
        self.patch("_hook_resolve", crash)
        other = self.data.parent / "elsewhere"
        other.mkdir()
        self.assertEqual(self.hook("Edit", str(other / "x.tex"))[0], 0)

    def test_a_crash_of_the_payload_parser_blocks_every_kind_of_write(self):
        def crash(data):
            raise KeyError("bug")
        self.patch("_hook_plan", crash)
        patch = "*** Begin Patch\n*** Update File: {}\n@@\n-a\n+b\n*** End Patch"
        project, elsewhere = self.folder, self.data.parent / "elsewhere"
        for tool, command in (("apply_patch", patch), ("Bash", "sed -i s/a/b/ '{}'"),
                              ("PowerShell", "Set-Content '{}' x")):
            for self.folder, name, expected in ((project, "main.tex", 2), (project, "notes.md", 0),
                                                (elsewhere, project.parent / "My Paper" / "main.tex", 2),
                                                (elsewhere, "main.tex", 0)):
                with self.subTest(tool=tool, name=str(name), expected=expected):
                    code, text = self.hook(tool, command=command.format(name))
                    self.assertEqual(code, expected, text)
                    self.assertIn("internal error in the hook: KeyError", text)
        self.folder = project
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        self.assertEqual(self.hook("Read", "main.tex")[0], 0)

    def test_payload_is_read_as_utf8_whatever_the_console_uses(self):
        payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/x/论文/“a”.tex"}},
                             ensure_ascii=False).encode("utf-8")
        stdin = sys.stdin
        sys.stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="cp1252", errors="strict")
        try:
            self.assertEqual(cli._read_hook_input()["tool_input"]["file_path"], "/x/论文/“a”.tex")
        finally:
            sys.stdin = stdin

    def test_unwritable_state_does_not_let_a_write_through(self):
        self.synced()
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        real = cli._atomic_write_text

        def readonly(path, text, **kw):
            if pathlib.Path(path).parent == self.data:
                raise PermissionError(errno.EACCES, "read-only", str(path))
            real(path, text, **kw)
        self.patch("_atomic_write_text", readonly)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn("Re-read the file(s) before editing", text)
        self.assertNotIn("internal error", text)
        self.assertEqual(self.hook("Edit", "b.tex")[0], 0, "nothing changed there")

    def test_a_data_dir_that_cannot_be_written_is_named(self):
        self.synced()

        def readonly(src, dst):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(dst))
        self.patch("_replace_with_retry", readonly)
        code, text = self.hook("Read", "main.tex")
        self.assertEqual(code, 0)
        self.assertIn(f"Could not save what this check found in {self.data} (Operation not permitted)", text)
        self.ol.web_append("main.tex", "WEB")
        self.later(5)
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2)
        self.assertIn(f"the backup of the local file could not be saved in {self.data / 'backups'}", text)
        self.assertNotIn("could not be written here", text)

    def test_forbidden_and_missing_projects_block_writes_with_their_own_advice(self):
        self.synced()
        for error, advice in ((cli.ProjectForbidden(PID), "do not run `login`"),
                              (cli.ProjectNotFound(PID), "HTTP 404")):
            def fail(pid, error=error):
                raise error
            self.patch("fetch_updates", fail)
            code, text = self.hook("Edit", "main.tex")
            self.assertEqual(code, 2)
            self.assertIn(advice, text)
            self.assertNotIn("After re-auth", text)
            self.assertEqual(self.hook("Read", "main.tex")[0], 0)

    def test_the_deadline_leaves_room_before_the_client_gives_up(self):
        self.patch("CLAUDE_SETTINGS", self.data / "settings.json")
        self.patch("CODEX_HOOKS", self.data / "hooks.json")
        self.assertEqual(cli._hook_time_limit(), cli.HOOK_TIMEOUT_SECONDS)
        entry = {"type": "command", "command": "/x/overleaf-sync-now hook", "timeout": 60}
        cli.CLAUDE_SETTINGS.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Read", "hooks": [{"type": "command", "command": "other", "timeout": 5}, entry]}]}}))
        cli.CODEX_HOOKS.write_text('{"hooks": {"PreToolUse": "broken"}}')
        self.assertEqual(cli._hook_time_limit(), 60)

    def test_the_time_limit_is_found_in_every_settings_file_the_client_accepts(self):
        self.patch("CLAUDE_SETTINGS", self.data / "settings.json")
        self.patch("CODEX_HOOKS", self.data / "hooks.json")
        entry = {"type": "command", "command": "/x/overleaf-sync-now", "args": ["hook"], "timeout": 60}
        ours = {"matcher": "Read", "hooks": [entry]}
        windows = {"type": "command", "commandWindows": "overleaf-sync-now hook", "timeout": 60}
        for name, groups, encoding in (
                ("byte order mark", [ours], "utf-8-sig"),
                ("a group without hooks", [{"matcher": "Bash"}, ours], "utf-8"),
                ("a second entry with a bad timeout", [ours, {"hooks": [{**entry, "timeout": "60"}]}], "utf-8"),
                ("only a Windows command", [{"hooks": [windows]}], "utf-8")):
            with self.subTest(name):
                cli.CLAUDE_SETTINGS.write_text(json.dumps({"hooks": {"PreToolUse": groups}}), encoding=encoding)
                self.assertEqual(cli._hook_time_limit(), 60)

    def test_the_refresh_has_to_end_before_the_time_limit(self):
        left = []
        self.patch("refresh_project", lambda *a, **k: left.append(cli._time_left(9999)))
        for limit, longest in ((180, 155), (60, 48)):
            self.patch("_hook_time_limit", lambda limit=limit: limit)
            self.hook("Edit", "main.tex")
            self.assertLessEqual(left[-1], longest + 0.001)   # the clock can stand still, and floats round
            self.assertGreater(left[-1], longest - 10)
            self.later(60)
        self.assertIsNone(cli._DEADLINE["at"])


class HungHookTests(SimTest):
    """Something hangs that has no time limit. The client would kill the hook
    and let the write through."""
    CODE = """
import sys, time
from overleaf_sync_now import cli
def refresh(pid, folder, report, **kw):
    report["pending"] = {"main.tex": (None, "could not be downloaded")}
    report["warnings"] = ["A web edit may be lost (said only once)."]
    time.sleep(30)
cli.refresh_project = refresh
cli.HOOK_TIMEOUT_SECONDS = 1
cli.cmd_hook([])
"""

    def run_hook(self, tool, rel, code=None):
        payload = {"tool_name": tool, "tool_input": {"file_path": str(self.folder / rel)}}
        return subprocess.run([sys.executable, "-c", code or self.CODE], input=json.dumps(payload), text=True,
                              capture_output=True, timeout=20,
                              env={**os.environ, "OVERLEAF_SYNC_DATA_DIR": str(self.data),
                                   "PYTHONPATH": str(pathlib.Path(cli.__file__).parents[1])})

    def test_the_hook_answers_before_it_is_killed(self):
        r = self.run_hook("Edit", "main.tex")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("main.tex changed on Overleaf, and that version is not here yet", r.stderr)
        for tool, rel in (("Edit", "b.tex"), ("Read", "main.tex")):
            r = self.run_hook(tool, rel)
            self.assertEqual(r.returncode, 0, r.stderr)
            text = json.loads(r.stdout)["systemMessage"]
            self.assertIn("took too long", text)
            self.assertIn(f'sync "{self.folder}"', text)

    def test_what_an_earlier_check_found_still_blocks(self):
        cli._remember_pending(PID, {"pending": {"main.tex": (None, "could not be downloaded")}})
        code = self.CODE.replace('report["pending"] = ', "_ = ")
        for rel, expected in (("main.tex", 2), ("b.tex", 0)):
            r = self.run_hook("Edit", rel, code)
            self.assertEqual(r.returncode, expected, r.stderr)
        self.assertNotIn("not here yet", r.stderr)

    def test_what_an_earlier_check_found_counts_when_the_history_hangs(self):
        self.CODE = self.CODE.replace('    report["pending"]', '    #')
        self.synced()
        self.assertEqual(self.run_hook("Edit", "main.tex").returncode, 0)
        self.ol.web_append("b.tex", "WEB")
        self.later(5)
        self.assertIn("did not pull b.tex", self.hook("Read", "main.tex")[1])
        self.ol.web_append("main.tex", "WEB")
        self.ol.zip_error = cli.RateLimited(60)
        self.later(5)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)
        for rel in ("main.tex", "b.tex"):
            r = self.run_hook("Edit", rel)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn(f"{rel} changed on Overleaf, and that version is not here yet", r.stderr)

    def test_the_answer_has_what_the_refresh_had_found(self):
        self.assertIn("A web edit may be lost", self.run_hook("Edit", "main.tex").stderr)
        self.assertIn("A web edit may be lost", json.loads(self.run_hook("Read", "main.tex").stdout)["systemMessage"])


class ManyConflictsTests(SimTest):
    FILES = {f"ch{i:02}.tex": f"{i}\n" for i in range(12)}

    def test_every_kept_file_is_named_before_the_check_is_dropped(self):
        for i, (path, text) in enumerate(self.FILES.items()):
            self.ol.web(path, text)
            self.save(path, f"local {i}\n", ago=-60)
        self.later(3600)
        command = f"cd {self.folder} && python fix.py --ext=.tex"
        code, text = self.hook("Bash", command=command)
        self.assertEqual(code, 2)
        for path in self.FILES:
            self.assertIn(path, text)
        self.later(10)
        self.assertEqual(self.hook("Bash", command=command)[0], 0)

    def test_every_kept_file_is_named_when_a_read_did_the_pull(self):
        for i, (path, text) in enumerate(self.FILES.items()):
            self.ol.web(path, text)
            self.save(path, f"local {i}\n", ago=-60)
        self.later(3600)
        self.assertIn("and 7 more", self.hook("Read", "ch00.tex")[1])
        self.later(10)
        code, text = self.hook("Bash", command=f"cd {self.folder} && python fix.py --ext=.tex")
        self.assertEqual(code, 2)
        for path in self.FILES:
            self.assertIn(path, text)


class DamagedStateTests(SimTest):
    """A state file with values of the wrong kind stops no command, and the
    hook still sees the web edit."""

    def test_every_file(self):
        def damaged(value, bad, inner):
            if inner:
                return {k: {i: bad for i in v} if isinstance(v, dict) else v for k, v in value.items()}
            return {k: bad for k in value} or {PID: bad}
        self.synced()
        self.append("main.tex", "L")
        self.later(1200)
        self.ol.web_append("main.tex", "W")
        self.ol.web_remove("b.tex")
        self.later(100)
        self.hook("Read", "main.tex")
        saved = {p: p.read_text() for p in self.data.glob("*.json")}
        self.assertLessEqual({self.data / "extracted.json", self.data / "late.json"}, set(saved))
        for path, text in saved.items():
            for bad, inner in itertools.product((None, 3, "x", [[]], {"a": None}), (False, True)):
                with self.subTest(file=path.name, bad=bad, inner=inner):
                    for p, original in saved.items():
                        p.write_text(original)
                    path.write_text(json.dumps(damaged(json.loads(text), bad, inner)))
                    self.ol.web_append("main.tex", "MORE")
                    self.later(100)
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        cli.cmd_status([str(self.folder)])
                    code, said = self.hook("Write", "main.tex")
                    self.assertEqual(code, 2)
                    self.assertNotIn("internal error", said)
                    self.assertEqual(self.read("main.tex"), self.ol.docs["main.tex"])


class UpgradeTests(SimTest):
    """0.5 could record a version that it had not pulled. The first call of the
    new code compares the files, also when nobody ran `install` again."""

    def setUp(self):
        super().setUp()
        self.synced()
        self.ol.web_append("main.tex", "MISSED")
        cli.VERSIONS_FILE.write_text(json.dumps({PID: self.ol.version}))
        cli._probed_file().unlink()   # 0.5 had no such file
        self.later(3600)

    def test_hook(self):
        code, text = self.hook("Edit", "main.tex")
        self.assertEqual(code, 2, text)
        self.assertIn("MISSED", self.read("main.tex"))

    def test_only_once(self):
        self.hook("Read", "main.tex")
        n = self.ol.downloads
        self.later(60)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 0)
        self.assertEqual(self.ol.downloads, n)

    def test_a_hook_killed_between_the_two_files(self):
        cli._probed_file().write_text(json.dumps({PID: {"old": self.ol.version}}))
        self.test_hook()

    def test_a_web_edit_undone_since_the_last_check_of_the_old_version_is_reported(self):
        for install, web, mine in ((False, "WEB ONE", "some local text"), (True, "WEB TWO", "more of mine")):
            with self.subTest(install=install):
                cli._atomic_write_text(cli.VERSIONS_FILE, json.dumps({PID: self.ol.version}))
                cli._probed_file().unlink(missing_ok=True)
                self.ol.web_append("main.tex", web)
                self.later(600)
                self.append("main.tex", mine)
                self.dropbox("main.tex")
                self.later(600)
                if install:
                    self.assertEqual(cli._forget_old_versions(), 1)
                code, text = self.hook("Read", "main.tex")
                self.assertEqual(code, 0)
                self.assertIn(f'now gone: "{web}"', text)
                self.assertTrue(any(web in t for t in self.aside("conflicts")))
                self.later(60)
                self.assertEqual(self.hook("Edit", "main.tex"), (0, ""))   # told once


class SharedFolderTests(SimTest):
    """A command that may write below Apps/Overleaf itself."""

    def setUp(self):
        super().setUp()
        self.synced()
        self.ol.web_append("main.tex", "WEB")
        self.later(60)

    def test_bulk_edit_is_guarded(self):
        root = self.folder.parent
        for command in (f"find '{root}' -name '*.tex' -exec sed -i s/a/b/ {{}} +",
                        f"grep -rl base '{root}' --include='*.tex' | xargs sed -i s/a/b/"):
            with self.subTest(command=command):
                self.ol.web_append("main.tex", "MORE")
                self.later(60)
                self.assertEqual(self.hook("Bash", command=command, cwd="/")[0], 2)

    def test_search_is_let_through(self):
        self.assertEqual(self.hook("Bash", command=f"grep -rn base '{self.folder.parent}'", cwd="/")[0], 0)


class CommandWithoutNamesTests(SimTest):
    """Commands that change LaTeX files which only a script, a copied folder or a repository knows."""
    FILES = {"main.tex": "intro\n", "refs.bib": "r\n", "tables/t1.tex": "1\n", "tables/t2.tex": "2\n"}

    def setUp(self):
        super().setUp()
        self.synced()
        self.code = self.data.parent / "code"
        self.put(self.code, {"out/tables/t1.tex": "new\n", "export.py": f"open('{self.folder.as_posix()}/tables/t1.tex', 'w').write('x')\n"})
        for name in self.FILES:
            self.hook("Read", name)

    def put(self, folder, files):
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)

    def run_in(self, folder, command):
        return self.hook("Bash", command=command, cwd=folder)[0]

    def test_a_script_next_to_the_paper(self):
        self.ol.web_append("tables/t1.tex", "WEB")
        self.later(300)
        self.assertEqual(self.run_in(self.code, "python3 export.py"), 2)
        self.assertIn("WEB", self.read("tables/t1.tex"))
        self.hook("Read", "tables/t1.tex")
        self.assertEqual(self.run_in(self.code, "python3 export.py"), 0)

    def test_a_change_of_another_file_does_not_stop_it(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(300)
        for command in ("python3 export.py", f"cp -r out/tables/ '{self.folder}/tables/'"):
            with self.subTest(command=command):
                self.assertEqual(self.run_in(self.code, command), 0)
                self.assertIn("WEB", self.read("main.tex"))

    def test_a_paper_in_a_folder_of_a_repository(self):
        """`git pull` changes the paper although the command names only the repository."""
        dropbox, repo = self.folder.parent.parent.parent, self.data.parent / "repo"
        self.put(repo.parent, {"repo/.git/HEAD": "", "other/.git/HEAD": "", "other/notes.tex": "n\n"})
        commands = ("git pull", "git stash", "tar xzf new.tgz", "unzip -o new.zip", "git -C . reset --hard")
        self.ol.web_append("main.tex", "WEB")
        self.later(300)
        for command in commands:   # they don't change the projects in Apps/Overleaf
            self.assertEqual(self.run_in(dropbox, command), 0)
        self.folder = self.folder.rename(repo / "paper")   # linked by hand
        (self.data / "folders.json").write_text(json.dumps({PID: str(self.folder)}))
        self.hook("Read", "main.tex")
        self.later(60)
        for command in commands:
            with self.subTest(command=command):
                self.ol.web_append("main.tex", command)
                self.later(300)
                self.assertEqual(self.run_in(repo, command), 2)
                self.hook("Read", "main.tex")
                self.assertEqual(self.run_in(repo, command), 0)
        self.ol.web_append("main.tex", "MORE")
        self.later(300)
        for command in ("cd other && git pull", "git -C other pull"):
            self.assertEqual(self.run_in(repo.parent, command), 0)
        self.assertEqual(self.run_in(self.code, "git pull"), 0)

    def put_loop(self):
        self.put(self.code, {"loop.py": f"P = '{self.folder.as_posix()}'\nprint(open(P + '/main.tex').read())\n"
                                        "for n in names:\n    open(f'{P}/tables/{n}.tex', 'w').write('x')\n"})

    def test_a_file_that_was_deleted_on_the_web(self):
        """The script names main.tex, but it may write the outdated copy as well."""
        self.put_loop()
        self.ol.web_remove("tables/t2.tex")
        self.later(300)
        for _ in range(2):
            self.assertEqual(self.run_in(self.code, "python3 loop.py"), 2)
            self.later(60)
        self.assertEqual(self.run_in(self.code, "python3 export.py"), 0)     # writes only t1.tex
        (self.folder / "tables/t2.tex").unlink()
        self.assertEqual(self.run_in(self.code, "python3 loop.py"), 0)

    def test_a_script_that_may_write_a_file_that_is_edited_on_the_web_now(self):
        """It gets the newest text of that file, although it does not name it."""
        self.put_loop()
        self.ol.web_append("tables/t2.tex", "WEB")
        self.later(5)
        self.assertEqual(self.run_in(self.code, "python3 loop.py"), 2)
        self.assertIn("WEB", self.read("tables/t2.tex"))

    def test_a_file_that_somebody_is_typing_in_and_the_script_does_not_write(self):
        """Pulling it would send it back to Overleaf, over what is typed meanwhile."""
        self.put_loop()
        paper = self.folder.as_posix()
        self.put(self.code, {
            "path.py": f"PAPER = Path('{paper}')\nfor n in names:\n    (PAPER / 'tables' / f'{{n}}.tex').write_text('x')\n",
            "Makefile": f"tables:\n\tpython3 gen.py\n\tcp out/tables/*.tex '{paper}/tables/'\n", "gen.py": "open(f'out/tables/{n}.tex', 'w')\n"})
        self.put(self.folder, {"code/rel.py": "for n in names:\n    open(f'tables/{n}.tex', 'w').write('x')\n",
                               "code/up.py": "ROOT = Path(__file__).resolve().parent.parent\nfor n in names:\n    (ROOT / 'tables' / f'{n}.tex').write_text('x')\n"})
        for folder, command in (
                (self.code, "python3 path.py"), (self.code, "make tables"), (self.code, f"python3 gen.py; cp -r out/tables/ '{paper}/tables/'"),
                (self.folder, "python3 code/up.py"),
                # ... and the command names a file, too
                (self.code, f"python3 path.py && head -5 '{paper}/tables/t1.tex'"), (self.code, f"make tables && ls '{paper}'/tables/*.tex"),
                (self.code, f"python3 path.py && cd '{paper}' && latexmk -pdf main.tex"), (self.folder, "python3 code/rel.py && latexmk -pdf main.tex"),
                (self.folder, "python3 code/rel.py > tables/t2.tex")):
            with self.subTest(command=command):
                self.ol.web_append("refs.bib", "TYPING")
                self.later(5)
                self.assertEqual(self.run_in(folder, command), 0)
                self.assertNotIn("TYPING", self.read("refs.bib"))
        self.ol.web_append("tables/t1.tex", "TYPING")   # this one it may write
        self.later(5)
        self.assertEqual(self.run_in(self.folder, "python3 code/rel.py && latexmk -pdf main.tex"), 2)
        self.assertIn("TYPING", self.read("tables/t1.tex"))

    def test_a_file_that_somebody_is_typing_in_and_the_command_may_write(self):
        self.put_loop()
        self.put(self.code, {"all.py": f"for f in Path('{self.folder.as_posix()}').rglob('*.tex'):\n    f.write_text(fix(f.read_text()))\n"})
        self.put(self.folder, {".git/HEAD": "", "rel.py": "for n in names:\n    open(f'tables/{n}.tex', 'w').write('x')\n",
                               "top.py": "t = open('main.tex').read()\nfor n in names:\n    open(f'{n}.tex', 'w').write('x')\n"})
        for i, (folder, command) in enumerate((
                (self.code, "python3 all.py"), (self.folder, "python3 ../../../../code/all.py; wc -l main.tex"), (self.folder, "python3 rel.py && git pull"),
                (self.folder, "python3 top.py; head main.tex"), (self.folder, "python3 rel.py; bin/gen; ls main.tex"),
                (self.code, f"python3 loop.py && cp -r out/. '{self.folder}/'"), (self.code, f"tar xf o.tar -C '{self.folder}' && python3 loop.py"))):
            with self.subTest(command=command):
                self.ol.web_append("refs.bib", f"TYPING{i}")
                self.later(5)
                self.assertEqual(self.run_in(folder, command), 2)
                self.assertIn(f"TYPING{i}", self.read("refs.bib"))
                self.hook("Read", "refs.bib")
                self.later(200)

    def test_a_file_in_the_top_folder_besides_those_with_built_names(self):
        paper = self.folder.as_posix()
        loop = "for n in names:\n    open(f'{P}/tables/{n}.tex', 'w').write('x')\n"
        scripts = (f"P = '{paper}'\n{loop}open(f'{{P}}/main.tex', 'w').write('x')\n",
                   f"P = Path('{paper}')\ndef save(folder, n):\n    (folder / f'{{n}}.tex').write_text('x')\nsave(P / 'tables', 't1')\nsave(P, 'main')\n",
                   f"P = '{paper}'\n{loop}for n in ('main', 'numbers'):\n    open(f'{{P}}/{{n}}.tex', 'w').write('x')\n",
                   f"T = Path('{paper}/tables')\nfor n in names:\n    (T.parent / f'{{n}}.tex').write_text('x')\n")
        for i, text in enumerate(scripts):
            with self.subTest(script=text):
                self.put(self.code, {f"s{i}.py": text})
                self.ol.web_append("main.tex", f"TYPING{i}")
                self.later(5)
                self.assertEqual(self.run_in(self.code, f"python3 s{i}.py"), 2)
                self.assertIn(f"TYPING{i}", self.read("main.tex"))
                self.hook("Read", "main.tex")
                self.later(200)

    def test_the_command_names_a_file_and_a_script_changes_others(self):
        fix = "s = open(p).read(); open(p, 'w').write(s.replace('a', 'b'))"
        self.put(self.folder, {
            "all.py": "import os\nprint('main.tex')\nos.system('sed -i.bak s/a/b/ */*.tex')\n",
            "starts.py": f"for line in open('main.tex'):\n    if line.startswith('\\\\input{{'):\n        p = line.strip()[7:-1]\n        {fix}\n",
            "inputs.js": "const m = fs.readFileSync('main.tex', 'utf8');\nm.replace(/\\\\input\\{([^}]+)\\}/g, (_, f) => fs.writeFileSync(f, 'x'));\n",
            "names.pl": "for my $f (qw(t1.tex t2.tex)) { open(my $h, '>', \"tables/$f\"); print $h 'x'; }\n",
            "blind.py": f"p = sys.stdin.readline() + '.tex'\n{fix}\n"})
        for i, script in enumerate(("python3 all.py", "python3 starts.py", "node inputs.js", "perl names.pl", "python3 blind.py")):
            for command in (script, f"sed -i s/a/b/ main.tex; {script}"):
                with self.subTest(command=command):
                    self.ol.web_append("tables/t2.tex", f"TYPING{i}")
                    self.later(5)
                    self.assertEqual(self.run_in(self.folder, command), 2)
                    self.assertIn(f"TYPING{i}", self.read("tables/t2.tex"))
                    self.hook("Read", "tables/t2.tex")
                    self.later(200)

    def test_a_script_with_the_folder_in_a_variable(self):
        """It names its file, so an edit elsewhere in the paper does not stop it."""
        eol = "\r\n" if os.linesep == "\n" else "\n"      # each system reads files of the other one
        paper, near = self.folder.as_posix(), os.path.relpath(self.folder, self.code).replace(os.sep, "/")
        self.put(self.code, {
            "a.do": f'global paper "{paper}"\nesttab using "$paper/tables/t1.tex", replace\n',
            "b.do": f'global paper "{near}"{eol}global tables "$paper/tables"\nesttab using "$tables/t1.tex", replace\n',
            "c.py": f"PAPER = '{near}'\nwith open(f'{{PAPER}}/tables/t1.tex', 'w') as f:\n    f.write('x')\n",
            "d.R": f'paper <- "{paper}"\nwriteLines("x", glue("{{paper}}/tables/t1.tex"))\n'})
        scripts = ("stata-mp -b do a.do", "stata -b do b.do", "python3 c.py", "Rscript d.R")
        for changed, code in (("refs.bib", 0), ("tables/t1.tex", 2)):
            for command in scripts:
                with self.subTest(changed=changed, command=command):
                    self.ol.web_append(changed, "WEB")
                    self.later(300)
                    self.assertEqual(self.run_in(self.code, command), code)
                    self.hook("Read", changed)

    def test_code_in_the_command_that_names_one_file_and_builds_other_names(self):
        code = ("python3 - <<'E'\nopen('main.tex', 'w').write('x')\nfor n in ('t1', 't2'):\n"
                "    open(f'tables/{n}.tex', 'w').write('x')\nE")
        self.ol.web_append("tables/t2.tex", "WEB")
        self.later(300)
        self.hook("Read", "main.tex")       # pulls t2.tex, too, and nobody reads it
        self.assertEqual(self.run_in(self.folder, code), 2)
        self.hook("Read", "tables/t2.tex")
        self.assertEqual(self.run_in(self.folder, code), 0)
        self.ol.web_append("tables/t2.tex", "TYPING")
        self.later(5)
        self.assertEqual(self.run_in(self.folder, code), 2)
        self.assertIn("TYPING", self.read("tables/t2.tex"))

    def test_a_variable_with_a_folder_that_can_have_another_value(self):
        paper = self.folder.as_posix()
        self.put(self.folder, {"appendix/t1.tex": "a\n"})
        write = "    p = Path(out).parent / 'appendix' / 't1.tex'\n    open(f'{out}/t1.tex', 'w').write(text)\n    p.write_text(text)\n"
        self.put(self.code, {"par.py": f"out = '{paper}/tables'\ndef write(\n    text,\n    out,\n):\n{write}",
                             "loop.py": f"OUT = '{paper}/tables'\nfor n, OUT in jobs:\n    open(f'{{OUT}}/t1.tex', 'w').write(n)\n"})
        for script in ("par.py", "loop.py"):
            with self.subTest(script=script):
                self.ol.web_append("tables/t2.tex", "WEB")
                self.later(300)
                self.assertEqual(self.run_in(self.code, f"python3 {script}"), 2)
                self.hook("Read", "tables/t2.tex")

    def test_files_that_a_script_makes_and_the_command_copies(self):
        self.put(self.code, {"gen.py": "for n in names:\n    open(f'out/tables/{n}.tex', 'w').write('x')\n"})
        self.ol.web_append("refs.bib", "WEB")
        self.later(300)
        self.hook("Read", "main.tex")            # pulls refs.bib, too
        self.assertIn("WEB", self.read("refs.bib"))
        for copy in ("cp", "mv", "rsync -a"):
            with self.subTest(copy=copy):
                self.assertEqual(self.run_in(self.code, f"python3 gen.py && {copy} out/tables/*.tex '{self.folder}/tables/'"), 0)
        self.ol.web("tables/t4.tex", "WEB\n")    # made there and by the script: this call pulls it
        self.later(300)
        self.assertEqual(self.run_in(self.code, f"python3 gen.py && cp out/tables/*.tex '{self.folder}/tables/'"), 2)
        self.hook("Read", "tables/t4.tex")
        self.ol.web_append("tables/t1.tex", "WEB")
        self.later(300)
        self.hook("Read", "main.tex")
        self.assertEqual(self.run_in(self.code, f"F=(out/tables/*.tex); cp \"${{F[@]}}\" '{self.folder}/tables/'"), 2)

    def test_text_that_was_pulled_earlier_and_not_read(self):
        """What a copied folder or a script names does not stand for all that the command changes."""
        self.ol.web_append("tables/t2.tex", "WEB")
        self.later(300)
        self.assertEqual(self.hook("Read", "main.tex")[0], 0)
        self.assertIn("WEB", self.read("tables/t2.tex"))
        self.put_loop()
        for command in ("python3 loop.py", f"find '{self.folder}' -name '*.tex' | python3 loop.py",
                        f"sed s/1/2/ a.txt > out/tables/t2.tex; cp -r out/tables/ '{self.folder}/tables/'",
                        f"python3 gen.py; cp out/tables/*.tex '{self.folder}/tables/'"):
            with self.subTest(command=command):
                self.assertEqual(self.run_in(self.code, command), 2)
        self.hook("Read", "tables/t2.tex")
        self.assertEqual(self.run_in(self.code, "python3 loop.py"), 0)


class CommandTests(SimTest):
    def run_cmd(self, fn, *args):
        out, err, old = io.StringIO(), io.StringIO(), (sys.stdout, sys.stderr)
        sys.stdout, sys.stderr = out, err
        code = 0
        try:
            fn(list(args))
        except SystemExit as e:
            code = e.code or 0
        finally:
            sys.stdout, sys.stderr = old
        return code, out.getvalue(), err.getvalue()

    def setUp(self):
        super().setUp()
        self.synced()

    def test_a_project_without_history_was_not_compared(self):
        self.patch("fetch_updates", lambda pid: {"updates": []})
        self.ol.web_append("main.tex", "WEB")
        code, out, err = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(code, 1)
        self.assertIn("no history", err)
        # An edit right after it asks again.
        self.assertFalse(cli.is_debounced(PID, window=cli.WRITE_DEBOUNCE_SECONDS))
        # A named file does not need the history.
        def fail(pid):
            raise RuntimeError("HTTP 502")
        self.patch("fetch_updates", fail)
        code, out, err = self.run_cmd(cli.cmd_sync, "--force", str(self.folder / "main.tex"))
        self.assertEqual(code, 0, err)
        self.assertIn("WEB", self.read("main.tex"))

    def test_an_unknown_user_in_a_path_is_no_traceback(self):
        for command, expected in ((cli.cmd_sync, 1), (cli.cmd_diff, 2), (cli.cmd_status, 0)):
            with self.subTest(command=command.__name__):
                code, out, err = self.run_cmd(command, "~nosuchuser123/Paper")
                self.assertEqual(code, expected)
                self.assertIn("nosuchuser123", out + err)

    def test_diff_of_a_damaged_download_fails(self):
        data = bytearray(self.ol.zip())
        data[data.index(b"intro")] ^= 1
        self.patch("download_zip", lambda pid: bytes(data))
        code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("damaged", err)

    def test_diff_of_a_subfolder(self):
        self.ol.web("parts/a.tex", "a\n")
        self.later(60)
        self.sync()
        self.append("main.tex", "HERE")
        code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder / "parts"))
        self.assertEqual((code, out.strip()), (0, "parts/: no differences."), err)
        self.save("parts/new.tex", "x\n")
        code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder / "parts"))
        self.assertEqual((code, out.strip()), (1, "Only here: parts/new.tex"), err)

    def test_diff_finds_a_subfolder_by_any_spelling_and_one_that_is_only_on_overleaf(self):
        nfc = "r\u00e9sum\u00e9"
        spellings = [(nfc, unicodedata.normalize("NFD", nfc))]
        spellings += [("Parts", "parts")] * case_insensitive_disk(self.folder)
        for name, typed in spellings:
            self.save(f"{name}/new.tex", "x\n")
            if (self.folder / typed).exists():
                code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder / typed))
                self.assertEqual((code, out), (1, f"Only here: {cli._show_name(name + '/new.tex')}\n"), err)
        self.ol.web("figs/deep/only.tex", "x\n")
        for typed in ("figs", "figs/deep"):
            code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder / typed))
            self.assertEqual((code, out), (1, "Only on Overleaf: figs/deep/only.tex\n"), err)
        code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder / "fig"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("fig exists neither here nor on Overleaf", err)

    def test_an_unwritable_data_folder_is_reported_once(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(60)
        self.addCleanup(cli._UNSAVED.clear)

        def full(path, text):
            raise OSError(28, "No space left on device")
        self.patch("_atomic_write_text", full)
        code, out, err = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(err.count("could not save"), 1, err)

    def test_a_failed_sync_still_says_what_is_said_only_once(self):
        self.ol.has_diff = False
        self.ol.web_append("main.tex", "A web sentence.")
        self.later(400)
        self.append("main.tex", "Agent.")
        self.dropbox("main.tex")
        self.later(400)

        def full(*a):
            raise OSError(errno.ENOSPC, "No space left on device")
        self.patch("_learn_dropbox_ids", full)   # after the search for lost edits
        code, out, err = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(code, 1)
        self.assertIn("No space left on device", err)
        self.assertIn("main.tex: a web edit was followed by a Dropbox save, and it could not be checked", err)

    def test_sync_gives_each_warning_once(self):
        self.ol.upload("only-there.tex", "x\n")
        self.later(400)
        for name in self.FILES:   # as if this folder were linked to another project
            self.ol.upload(name, self.ol.docs[name] + "y\n")
            (self.folder / name).unlink()
        (self.folder.parent.parent / "sub").mkdir()
        try:
            (self.folder / "sub").symlink_to(self.folder.parent.parent / "sub")
        except OSError:
            self.skipTest("no symlinks here")
        self.ol.web("sub/x.tex", "WEB")
        self.later(400)
        code, out, err = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual((out + err).count("may point to the wrong project"), 1, out + err)
        self.assertEqual((out + err).count("leads outside the project folder"), 1, out + err)

    def test_force_on_a_file_takes_only_that_file(self):
        self.append("main.tex", "LOCAL")
        self.append("b.tex", "LOCAL")
        self.later(60)
        self.ol.web_append("refs.bib", "WEB")
        before = self.version()
        code, out, err = self.run_cmd(cli.cmd_sync, "--force", str(self.folder / "main.tex"))
        self.assertEqual(code, 0, err)
        self.assertIn("only main.tex", out)
        self.assertEqual(self.read("main.tex"), "intro\n")
        self.assertIn("LOCAL", self.read("b.tex"))
        self.assertEqual(self.version(), before)  # refs.bib is still to come
        self.assertEqual(self.hook("Edit", "refs.bib")[0], 2)

    def test_force_on_a_file_that_cannot_be_written_fails(self):
        self.append("main.tex", "LOCAL")
        real = cli._replace_with_retry

        def replace(src, dst):
            if pathlib.Path(dst) == self.folder / "main.tex":
                raise PermissionError(errno.EACCES, "Access is denied", str(dst))
            real(src, dst)
        self.patch("_replace_with_retry", replace)
        code, _, err = self.run_cmd(cli.cmd_sync, "--force", str(self.folder / "main.tex"))
        self.assertEqual(code, 1)
        self.assertIn("main.tex could not be written here", err)

    def test_sync_fails_when_a_change_did_not_land(self):
        self.ol.web_append("main.tex", "WEB")
        self.ol.missing_in_zip = {"main.tex"}
        code, out, _ = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(code, 1)
        self.assertIn("not landed: main.tex", out)

    def test_an_edit_right_after_a_sync_that_skipped_the_file_is_checked(self):
        self.append("main.tex", "JUST SAVED")
        self.later(5)
        self.ol.web_append("main.tex", "WEB")
        self.assertIn("protected 1", self.run_cmd(cli.cmd_sync, str(self.folder))[1])
        self.later(1)
        self.assertEqual(self.hook("Edit", "main.tex")[0], 2)

    def test_sync_names_a_replaced_file_that_may_have_held_edits(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(60)
        self.append("main.tex", "UNSENT")
        self.later(120)
        code, out, _ = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(code, 0)
        self.assertIn("pulled newer Overleaf content into main.tex", out)
        self.assertIn("the one of main.tex may hold edits", out)

    def test_sync_wait_reports_what_the_first_pass_did(self):
        self.append("b.tex", "UNSENT")
        self.later(1200)
        self.append("main.tex", "JUST SAVED")
        self.ol.web_append("main.tex", "WEB")
        self.ol.web_append("b.tex", "WEB")
        self.later(5)
        code, out, err = self.run_cmd(cli.cmd_sync, "--wait", str(self.folder))
        self.assertEqual(code, 0, err)
        self.assertIn("b.tex was changed on both sides", out)
        self.assertIn("WEB", self.read("main.tex"))

    def test_force_on_an_unknown_file_changes_nothing(self):
        code, _, err = self.run_cmd(cli.cmd_sync, "--force", str(self.folder / "nope.tex"))
        self.assertEqual(code, 1)
        self.assertIn("has no nope.tex", err)

    def test_force_never_widens_a_name_to_the_whole_project(self):
        self.ol.web("fig/plot.pdf", "PDF")
        self.sync()
        self.later(600)
        self.append("main.tex", "LOCAL")
        self.later(60)
        (self.folder / "fig/plot.pdf").unlink()
        os.environ["HOME"], home = str(self.folder.parent), os.environ["HOME"]
        self.addCleanup(os.environ.__setitem__, "HOME", home)
        for name, expected in ((self.folder / "fig/plot.pdf", 0),  # deleted here, wanted back
                               (self.folder / "main", 1), (self.folder / "notes.txt", 1),
                               (self.folder / "fig", 2)):
            with self.subTest(name=name):
                code, out, err = self.run_cmd(cli.cmd_sync, "--force", str(name))
                self.assertEqual(code, expected, out + err)
                self.assertIn("LOCAL", self.read("main.tex"))
        self.assertEqual(self.read("fig/plot.pdf"), "PDF")
        if os.name == "posix":
            code, out, err = self.run_cmd(cli.cmd_sync, "--force", "~/Paper/b.tex")
            self.assertEqual(code, 0, err)
            self.assertIn("LOCAL", self.read("main.tex"))
        self.assertEqual(self.run_cmd(cli.cmd_sync, "--force", str(self.folder))[0], 0)
        self.assertNotIn("LOCAL", self.read("main.tex"))

    def test_force_in_a_subfolder_does_not_mean_the_whole_project(self):
        self.ol.web("fig/plot.pdf", "PDF")
        self.sync()
        self.later(600)
        self.append("main.tex", "LOCAL")
        self.later(60)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder / "fig")
        code, _, err = self.run_cmd(cli.cmd_sync, "--force")
        self.assertEqual(code, 2)
        self.assertIn("is a folder inside the project, so nothing was changed", err)
        self.assertIn("LOCAL", self.read("main.tex"))
        self.assertEqual(self.run_cmd(cli.cmd_sync)[0], 0)
        os.chdir(self.folder)
        self.assertEqual(self.run_cmd(cli.cmd_sync, "--force")[0], 0)
        self.assertNotIn("LOCAL", self.read("main.tex"))

    def test_the_hook_does_not_stop_our_own_commands(self):
        self.ol.web_remove("refs.bib")
        self.ol.web_append("main.tex", "WEB")
        self.save("main.tex", "intro\nLOCAL\n")
        for command in ("overleaf-sync-now diff refs.bib", "overleaf-sync-now diff main.tex | head -40",
                        "~/.local/bin/overleaf-sync-now sync --force 'main.tex'",
                        f"cd '{self.folder}' && overleaf-sync-now diff main.tex > /tmp/x.diff"):
            with self.subTest(command=command):
                self.assertEqual(self.hook("Bash", command=command), (0, ""))
        self.assertEqual(self.read("main.tex"), "intro\nLOCAL\n")  # nothing was pulled for them
        for command in ("overleaf-sync-now diff main.tex; sed -i s/a/b/ main.tex",
                        "overleaf-sync-now diff refs.bib > main.tex"):
            with self.subTest(command=command):
                self.assertEqual(self.hook("Bash", command=command)[0], 2)

    def test_sync_names_the_files_it_replaced(self):
        self.ol.web_append("main.tex", "WEB")
        self.later(300)
        self.append("main.tex", "LOCAL")  # Dropbox is slow: not uploaded, and Overleaf cannot tell
        self.later(200)
        code, out, err = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(code, 0, err)
        self.assertIn("pulled newer Overleaf content into main.tex", out)
        self.assertIn("(the one of main.tex may hold edits that Overleaf had not received)", out)

    def test_wait_also_tells_what_was_found_before_the_wait(self):
        self.ol.web_append("main.tex", "This sentence is from the web.")
        self.later(600)
        self.save("main.tex", "intro\nlocal\n")
        self.dropbox("main.tex")
        self.ol.web_append("b.tex", "WEB")
        self.save("b.tex", "b\nLOCAL\n")
        code, out, err = self.run_cmd(cli.cmd_sync, "--wait", str(self.folder))
        self.assertEqual(code, 0, err)
        self.assertIn("Waiting", out)
        self.assertIn("This sentence is from the web.", out)

    def test_wait_also_prints_what_the_first_pass_found(self):
        self.ol.web_append("main.tex", "Rents did not change.")
        self.append("main.tex", "Agent.")
        self.later(5)
        self.dropbox("main.tex")
        self.later(60)
        self.ol.web_append("main.tex", "Another web line.")
        self.append("main.tex", "Saved just now.")
        code, out, _ = self.run_cmd(cli.cmd_sync, "--wait", str(self.folder))
        self.assertEqual(code, 0)
        self.assertIn("Waiting", out)
        self.assertEqual(out.count("\"Rents did not change.\""), 1)

    def test_local_write_failure_is_explained(self):
        def fail(*a, **k):
            raise PermissionError(errno.EPERM, "Operation not permitted")
        self.patch("refresh_project", fail)
        code, _, err = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(code, 1)
        self.assertIn("outside the sandbox", err)

    def test_sync_exits_1_when_a_figure_could_not_be_written(self):
        self.ol.web("fig.pdf", "v1")
        self.assertEqual(self.run_cmd(cli.cmd_sync, str(self.folder))[0], 0)
        self.later(600)
        self.ol.web("fig.pdf", "v2")
        real = cli._replace_with_retry

        def replace(src, dst):
            if str(dst).endswith("fig.pdf"):
                raise PermissionError(errno.EACCES, "Access is denied", str(dst))
            real(src, dst)
        self.patch("_replace_with_retry", replace)
        code, _, err = self.run_cmd(cli.cmd_sync, str(self.folder))
        self.assertEqual(code, 1)
        self.assertIn("SKIP fig.pdf", err)

    def test_sync_exits_0_when_only_the_local_file_changed(self):
        self.append("main.tex", "LOCAL")
        self.assertEqual(self.run_cmd(cli.cmd_sync, str(self.folder))[0], 0)
        self.dropbox("main.tex")
        self.append("main.tex", "MORE")
        self.assertEqual(self.run_cmd(cli.cmd_sync, str(self.folder))[0], 0)
        self.ol.web_append("b.tex", "WEB")
        self.assertEqual(self.run_cmd(cli.cmd_sync, str(self.folder))[0], 0)
        self.assertIn("WEB", self.read("b.tex"))

    def test_diff_reports_and_changes_nothing(self):
        self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder))[0], 0)
        self.append("main.tex", "LOCAL")
        self.save("mine.tex", "x\n")
        self.ol.web("theirs.tex", "y\n")
        before = {p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}
        code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder))
        self.assertEqual(code, 1, err)
        self.assertIn("+LOCAL", out)
        for line in ("Different: main.tex", "Only on Overleaf: theirs.tex", "Only here: mine.tex"):
            self.assertIn(line, out)
        self.assertEqual({p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}, before)
        code, out, _ = self.run_cmd(cli.cmd_diff, str(self.folder / "b.tex"))
        self.assertEqual((code, out), (0, "b.tex: no differences.\n"))

    def test_diff_finds_no_difference_after_a_sync_that_pulled_a_dotfile(self):
        self.ol.web(".chktexrc", "x\n")
        self.ol.web(".notes/a.tex", "A\n")
        self.sync()
        self.save(".mine", "x\n")
        self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder))[:2], (0, "No differences.\n"))
        self.save(".chktexrc", "y\n")
        self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder))[:2], (1, "Different: .chktexrc\n"))

    def test_diff_leaves_out_what_a_sync_never_writes(self):
        self.ol.web(".vscode/settings.json", "{}\n")
        self.save(".vscode/settings.json", '{"mine": 1}\n')
        code, out, _ = self.run_cmd(cli.cmd_diff, str(self.folder))
        self.assertEqual((code, out), (0, "No differences.\n"))

    def test_diff_does_not_link_the_folder(self):
        (self.folder / cli.PROJECT_MARKER).unlink()
        self.patch("_write_marker", lambda *a, **k: self.fail("diff wrote a marker"))
        self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder))[:2], (0, "No differences.\n"))

    def test_diff_of_a_file_that_is_only_here(self):
        self.save("plot.png", "x")
        code, out, _ = self.run_cmd(cli.cmd_diff, str(self.folder / "plot.png"))
        self.assertEqual((code, out), (1, "Only here: plot.png\n"))
        for name in ("fig.pdf", "nope.tex"):
            code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder / name))
            self.assertEqual((code, out), (2, ""))
            self.assertIn(f"{name} exists neither here nor on Overleaf", err)

    def test_diff_finds_a_web_dotfile_that_was_pulled(self):
        self.ol.web(".gitignore", "*.aux\n")
        self.sync()
        self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder)), (0, "No differences.\n", ""))

    def test_names_that_are_one_file_on_this_disk(self):
        nfc = "r\u00e9sum\u00e9.tex"
        nfd = unicodedata.normalize("NFD", nfc)
        cases = [(nfc, nfd)] + [("Main2.tex", "main2.tex")] * case_insensitive_disk(self.folder)
        for web, here in cases:
            with self.subTest(web=web):
                self.ol.web(web, "x\n")
                self.sync()
                (self.folder / web).rename(self.folder / here)
                if not (self.folder / web).exists():
                    (self.folder / here).rename(self.folder / web)   # for the next case
                    self.skipTest("this disk keeps both names")
                self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder)), (0, "No differences.\n", ""))
                self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder / here))[0], 0)
                self.save(here, "LOCAL\n")
                self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder / here))[0], 1)
                code, _, err = self.run_cmd(cli.cmd_sync, "--force", str(self.folder / here))
                self.assertEqual((code, self.read(here)), (0, "x\n"), err)

    def test_diff_unpacks_only_what_it_compares_and_one_file_at_a_time(self):
        import tracemalloc
        mb, buf = 1 << 20, io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for n in range(12):
                z.writestr(f"fig{n}.dat", bytes(4 * mb))
                if n % 2:
                    self.save(f"fig{n}.dat", "x")
        self.patch("download_zip", lambda pid: buf.getvalue())
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder))
        self.assertEqual(code, 1, err)
        self.assertIn("Different: fig1.dat, fig11.dat, fig3.dat, fig5.dat, fig7.dat, fig9.dat\n", out)
        self.assertLess(tracemalloc.get_traced_memory()[1], 24 * mb)

    def test_diff_failure_is_exit_2(self):
        self.ol.zip_error = cli.RateLimited(9)
        self.assertEqual(self.run_cmd(cli.cmd_diff, str(self.folder))[0], 2)
        for compression in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            data = damaged_zip(self.ol.docs, "main.tex", compression)
            self.patch("download_zip", lambda pid: data)
            code, out, err = self.run_cmd(cli.cmd_diff, str(self.folder))
            self.assertEqual((code, out), (2, ""))
            self.assertIn("download was damaged", err)


if __name__ == "__main__":
    unittest.main()
