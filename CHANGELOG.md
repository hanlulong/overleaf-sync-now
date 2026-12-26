# Changelog

All notable changes to `overleaf-sync-now`. Versions follow [SemVer](https://semver.org/).

## 0.7.0 — 2026-12-25

Commands that name no LaTeX file, such as `python3 export.py`, `make` or
`git pull`, are checked, too. Such a command can now be stopped until the agent
has read a co-author's new text.

**After upgrading, re-run `overleaf-sync-now install`** (`status` shows
`Install: NEEDS ATTENTION` until you do): the skill has new instructions. The
hooks themselves are the same as in 0.6.0.

### Fixed: text could be lost

- **Commands that name no LaTeX file were not checked at all.** `python3 export.py`,
  `bash build.sh`, `make`, `git pull`, `cp -r out/ tables/`, `tar x` or
  `sed -i s/a/b/ *` could overwrite a co-author's fresh edit. The hook now reads the
  scripts that a command runs (Python, R, Stata, MATLAB, shell, PowerShell, batch
  files, notebooks and others, with the files next to them that they import, the
  Makefile and the Snakefile), and it recognises commands that change files in a
  folder or git repository with LaTeX files in it, also when a project that you linked
  by hand is one of its folders. It pulls first and blocks the command while there is
  a pulled file, which it would replace, that the agent has not read. A script that
  compiles the document gets the newest text, too. File names that a script takes from
  its data stay invisible. For MATLAB, only the file named in the command is read, not
  the functions it calls from other files.
- **Files that the same command had just made were not expected in a copy.** After
  `python3 gen.py && cp out/*.tex tables/`, only the files that `out/` had before were
  checked. Now all `.tex` files in `tables/` are.
- **A script that copies a folder into the project was not recognised** when its code
  is in the command itself and also named a `.tex` file, for example
  `shutil.copytree(new, "tables")` followed by an edit of `main.tex`. Only `main.tex`
  was guarded, so a co-author's fresh edit in `tables/` could be overwritten without a
  warning. The LaTeX files in a folder that a script names are guarded now, unless the
  script shows which file it writes there. The same goes for file names that it takes
  from data (`open("tables/" + name, "w")`), for `cp -R` and `rsync` started from a
  script, for scripts that rewrite the files a document includes with `\input`, for
  JavaScript names such as `` `sections/${n}.tex` ``, and for a file name given as an
  argument when the script itself adds the folder.
- **Some web edits were lost without a report.** Overleaf replaces a file with what
  Dropbox uploads, so a web edit made while the agent works can still be lost; the
  tool reports that at a later check ([issue #2](https://github.com/hanlulong/overleaf-sync-now/issues/2)).
  In three cases it said nothing, and now it does:
  - The agent's save reached Overleaf while the tool was downloading the project.
  - A pull replaced text that had just been saved here, and Dropbox uploaded that text
    afterwards. The tool took it for a save from another computer and pulled it back.
    With several quick saves, it knows those that the hook saw, not quick saves in your
    editor.
  - More than about 25 newer entries were in the history by the time of the next check.
    It now looks through about 200 and compares the newest five web edits that a save
    followed; an older loss is still not reported.

  This costs one or two more short requests after some pulls.

### Changed

- **More commands can be blocked.** A script, `make`, `git pull` or `cp -r` that may
  change LaTeX files in an Overleaf folder is now treated like an edit. After a
  co-author's edit it is blocked until the agent has read the pulled files. It is also
  blocked while you are not logged in to Overleaf, or while it is not clear which
  project the folder is. This can stop a harmless script that only mentions a LaTeX
  file or a folder with some. A Python script is let through when nothing in it looks
  like a write and it imports only common modules of Python itself (`re`, `json`,
  `csv`, `time`, …; not numpy or pandas).
- When a file was deleted or renamed on Overleaf and the old copy is still here, a
  command that does not say which LaTeX files it changes (`git pull`, a script that
  builds the names) is blocked until that copy is gone.
- The message that blocks a command says that the command can still replace the web
  edit when it runs again: the agent has to carry the edit over.
- `sync --force` started in a subfolder of a project changes nothing and says so. It
  replaced the files of the whole project. Naming the subfolder was refused already.

### Docs

- The README said to restore a backup by copying the file back. That also undoes
  the web edits that the pull had brought, on Overleaf too. It now says to copy the
  passages that are missing.
- Named as a limitation: what a command that the hook cannot see overwrites right
  after a `sync` is not reported.
- The README is easier to read: the login, the limitations, removing the tool.

## 0.6.0 — 2026-12-25

A release about not losing text, on either side. A review found several ways
in which a web edit or a local edit could still disappear without a word. Most
are closed. Where Overleaf leaves no way to close one, the tool now looks for
the loss afterwards and reports it; "Known limitations" in the README lists
what it still cannot see.

**After upgrading, re-run `overleaf-sync-now install`** (`status` shows
`Install: NEEDS ATTENTION` until you do): the Claude Code hook now also covers
`Grep`, and the skill has new instructions. You may have to run
`overleaf-sync-now login` once. The first check of each project compares every
file, because 0.5 could record a version that it had not pulled. If a folder
was linked by hand to a project with another name, and you also have a project
with the folder's name, run `link` once more on each computer.

### Added

- **Overwritten web edits are found and reported.** Overleaf does not merge a
  file that arrives from Dropbox; it replaces its own copy. When a web edit was
  followed by a Dropbox save of the same file, the tool now looks at that edit
  in the project's history (`GET /project/<id>/diff`). If its words are gone,
  or are back in the place from which they were moved, the web version is saved
  in `<DATA_DIR>/conflicts/`, and the user and the agent get a note that quotes
  these sentences. 0.5.2 treated this case as "nothing changed". The first
  check after the upgrade also looks back to the last one that 0.5 made.
- **`overleaf-sync-now diff [folder|file]`** compares the local copy with
  Overleaf and changes nothing (exit code 0 equal, 1 different, 2 failed).
- **`sync --force <file>`** takes Overleaf's version of one file. In 0.5.2 the
  same command replaced every file of the project. With the project folder,
  `--force` still does that; a subfolder is refused.
- **`login --force`** logs in again, for example with another account.
- **`status` lists Dropbox "conflicted copy" files** in the project.
- **Dropbox's apps folder is recognised under translated names**
  (Aplicaciones, Applications, Applicazioni, Aplicativos, Aplikacje, 应用,
  應用程式, アプリ, 앱, Приложения and others). `OVERLEAF_SYNC_APPS_DIR` adds
  one more folder. Before, projects there were not protected at all.
- **Claude Code's `Grep` tool is covered** (on Windows it is on by default).
- **Python 3.15** is supported. `browser_cookie3` cannot be installed there
  without a compiler yet, so use `login`.

### Security

- **A link that came with the project is no longer trusted blindly.** Everybody
  who can edit a project can add a `.overleaf-project` file to it, and Overleaf
  may send it to your Dropbox. Such a file could make the tool pull another of
  your projects into the shared folder. If the file names a project with
  another name than the folder, although one with the folder's name exists,
  nothing is pulled until you run `link` on that computer. A file such as
  `.Overleaf-Project`, which macOS and Windows take for the same name, could
  replace the local link and is now skipped.
- **Paths in the commands that the tool prints are quoted** so that a shell
  runs nothing that a project or file name contains, such as `$(...)`.
  `projects` and `status` escape control characters in names.
- **Only cookies of overleaf.com and its subdomains are read** from a browser.
  Before, any domain that contained `overleaf.com` counted. The session is sent
  over https only, also after a redirect.
- **Backups of `settings.json` and `hooks.json` are readable by you only.**
  They can hold API keys. `install` and `uninstall` also correct the mode of
  the copies that older versions made.

### Fixed: text could be lost

- **A co-author's Dropbox saves were taken for our own** and never pulled.
  Every save through Dropbox has the same origin in Overleaf's history; the
  user id now tells them apart.
- **Unsent local edits were replaced without saying so** when the same file had
  also changed on the web. 0.5.2 reported it like any other pull. Overleaf's
  version is still pulled (the local one goes to `backups/`), but the hook now
  says that both sides had changed the file, and blocks the next edit once.
  This includes the second of two quick saves, when only the first had reached
  Overleaf.
- **A web change that failed to arrive did not stop an edit.** If the download
  failed, or a file was locked or could not be written, the edit went through
  with only a warning. If a file was missing from the download, the version was
  even recorded as synced. The change now stays pending, `sync` exits 1 and says
  so, and an edit of that file is blocked until it is here.
- **An edit went through after another call had pulled the file**, for example
  a parallel call in the same turn, a subagent or a second session. The pull
  is now remembered for each agent until it has read the file. This covers
  whole-file writes, edits by line number and edits that remove a whole range,
  which do not notice by themselves that the text has changed. A web edit that
  Dropbox itself delivered after the agent had read the file counts as well.
- **A pull could undo what a co-author was typing.** The file it writes goes
  back to Overleaf through Dropbox and replaces the text there. A file that was
  edited on overleaf.com in the last 90 seconds is now left for later, unless
  the agent is about to use that very file. This does not hold for `sync` by
  hand, or when the whole project is compared (a first sync, the first check
  after an upgrade, a long gap).
- **An edit went through when the whole project had to be compared and the
  download failed.** It is now blocked after a long gap, and on a first sync
  that is too slow for the hook. After another download error on a first sync
  it still goes through with a note, unless a newer web edit of the file is
  known.
- **A slow or stalled download could outlast the hook's time limit.** The
  client then kills the hook and lets the edit through. The hook now stops in
  time, and blocks if a web change to the file is known.
- **Shell commands are parsed instead of searched for file names.** A dense
  line of LaTeX or a long text without spaces could keep the hook busy past its
  time limit, and writes such as `sed -I`, one inside `echo "$(…)"`,
  `> My\ Paper/main.tex` or `cp a.tex "<project>/"` were not recognised. If a
  command does not show which file it writes, all LaTeX files of the project
  are guarded. Known limitations in the README names the exceptions.
- **An internal error in the hook let the edit through.** It now blocks an
  edit in an Overleaf folder.
- **A command over several projects** (`cp a.tex Paper1/ && cp a.tex Paper2/`,
  or a search and replace over all of `Apps/Overleaf`) checks each project it
  may write to, and names the project in each message.
- **A bulk edit could bring back a file that was deleted or renamed on
  Overleaf** when the command did not name the file. It is now blocked while
  such an old copy is still in the folder.
- **Chains of renames and deletes on the web** (rename and back, delete and
  create again) are replayed in order instead of being read one by one.
- **Two local folders linked to one project** shared one sync state, so the
  second looked up to date. Each now has its own.
- **A copied or renamed project folder** followed the original's project and
  was overwritten with its text. The folder is now matched by its own name; if
  the project was renamed on Overleaf too, the link is kept. If you had linked
  the folder with `link`, the tool asks for `link` again as soon as there is a
  project with the new name. A copy or a mount of the folder outside
  `Apps/Overleaf`, for example in a dev container, is not checked until you run
  `link` there.
- **Two projects with one name:** a failed check of one of them no longer
  counts as evidence for the other.

### Fixed: other

- **HTTP 403 for a project is no longer reported as an expired login** when
  the login works. The message says that this account cannot read the project.
  HTTP 404 has its own message, too. Both block edits.
- **`login` could save a logged-out visitor's cookie** and report success if
  the previous session had been checked within the last minute.
- **`install` keeps your settings and the position of the hook entry** in both
  clients' files (`onFailure`, a longer timeout, a wider matcher) and does not
  touch a file that is already right. Codex ties its trust to the position, so
  a needless rewrite made it skip the hook until it was trusted again.
- **`install` replaces only its own `SKILL.md`** instead of the whole folder.
  An edited one is copied to `<DATA_DIR>/backups/skill/` first. A skill that
  only mentions this tool is no longer taken for ours.
- **A hook of your own that runs overleaf-sync-now inside a longer command**
  was removed by `install` and `uninstall`. It is now left alone and named.
- `install` says so when `disableAllHooks` keeps the hook from running,
  instead of reporting that edits are protected.
- `install` writes the path of the copy you are running, accepts settings
  files with a byte order mark or empty ones, and handles each client on its
  own if the other's file is broken.
- `status` and `doctor` also check that the hook's command starts, report
  `disableAllHooks`, and give the real reason why a folder has no project.
  `Last sync` is the last time that everything was checked, not the last try.
  Once `install` has been run after an upgrade, it is `never` until the first
  check.
- Without a login, the full instructions come once in ten minutes instead of
  with every file that is read. A blocked edit always has them.
- Only LaTeX files are written into dot folders, and nothing into `.git`.
  Files that differ only in line endings count as equal.
- Common commands that change no LaTeX file (loops, `timeout 120 latexmk`,
  `git --no-pager diff`, `git commit`, `fd`, `tree`) are no longer taken for
  writes, so they are not blocked.
- Reading a file that is known to be older than Overleaf's version gives a
  note that says so. An empty answer from Overleaf's history is reported
  instead of being taken for "nothing changed".
- On Windows, messages are written in UTF-8, so accented names reach the agent
  intact, and the Codex hook starts from a folder such as `O'Brien` or `R&D`.
- One file that cannot be read, backed up or written no longer stops the pull
  of the others, and a pull that was cancelled leaves no temporary files in the
  Dropbox folder. One that was killed can leave a hidden one, which a later
  pull of that file removes.
- A file named in another spelling (upper and lower case, accents) is guarded
  too when it was renamed or deleted on Overleaf, or saved here a moment ago.
- Commands end with one line instead of a traceback when a folder is
  read-only, the disk is full or the terminal cannot show a character.
- `OVERLEAF_SYNC_DATA_DIR` accepts `~`. Private files are created with mode
  0600 instead of being changed to it afterwards.
- A session in one browser no longer hides a login in another.

### Changed

- **`rookiepy` is gone, and `playwright` is an optional extra**
  (`patchright` does its job). The install is about 160 MB smaller, and on
  macOS each browser asks for the keychain at most once per command.
- **The hook uses only the saved session.** It no longer opens the `login`
  browser profile in the background. Overleaf ends a session after about 5
  days without use, so after a longer break one edit is blocked and `login` is
  needed. The docs used to say "weeks".
- **`sync` names the files it changed, and exits 1** when something on
  Overleaf is not here afterwards. That includes a file saved locally in the
  last 30 seconds (`--wait` waits for it).
- **`projects --refresh` fails** when Overleaf's list cannot be read, instead
  of showing the old one.
- **`install` stops with an error** when it finds neither Claude Code nor
  Codex, also if there is a `~/.agents` folder. Before, it put the skill there
  and reported success, although no hook was installed.
- **The daily check of a link** says when the project is trashed, archived,
  read-only, shared only by link, or not the only one of its name. In those
  cases Overleaf does not sync it with Dropbox, so local edits do not reach it.

### Docs

- The README is shorter and says what the tool cannot do: the gap until
  Overleaf has processed a save, `@file` mentions, MCP file tools, and saves
  by two people that Overleaf's history merges into one entry.
- When Overleaf's official MCP server (December 2026) is the better choice.
  The table of related projects was checked again and is dated.
- Codex 0.166 or later is needed (0.174 on Windows).

## 0.5.2 — 2026-11-07

Small fix release. **After upgrading, re-run `overleaf-sync-now install`**
so the installed skill copies get the new SKILL.md, whose `blob/v0.5.2/`
links changed (`status` shows `Install: NEEDS ATTENTION` until you do). The
hook entries are unchanged.

### Fixed

- **`login` wrote `browser-profile/.overleaf-sync-channel` with default
  permissions** (0644 under a 022 umask), not the 0600 that SECURITY.md
  promises for files under the data dir. It is now written with the same
  private, atomic helper as the tool's other data files.

### Docs

- README: the Windows uv install line is now
  `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`,
  as in uv's docs; the plain `irm ... | iex` stops under Windows' default
  Restricted execution policy.
- README: Dropbox does not give collaborators your copy. Overleaf's Dropbox
  sync is a premium feature and the `Apps/Overleaf` folder cannot be shared.
- `docs/authentication.md`: `browser_cookie3` cannot read Chrome 127+
  App-Bound-encrypted cookies on Windows even as administrator (it has no
  App-Bound support).
- `docs/authentication.md`, a `pyproject.toml` comment and a `cli.py`
  comment no longer call Google's "This browser or app may not be secure"
  page `disallowed_useragent`, which is Google's OAuth error for a sign-in
  page shown inside an embedded user-agent, such as a webview.

### Tests

- The channel file must be 0600. Suite: 284 tests.

## 0.5.1 — 2026-11-07

Fix release from a review of 0.5.0. **After upgrading, re-run
`overleaf-sync-now install`** so the installed skill copies get the new
SKILL.md (`status` shows `Install: NEEDS ATTENTION` until you do). The
hook entries themselves are unchanged.

### Fixed

- **`<command> --help` ran the command.** `uninstall --help` removed the
  hooks and skill copies, `install --help` reinstalled, `setup`, `status`
  and `doctor --help` read browser cookie stores, and `save-cookie --help`
  sent "--help" to Overleaf as a cookie. Every subcommand except `hook`
  now prints its usage for `-h` / `--help` and exits 0.
- **`link` run from a subfolder of a project** wrote a marker that made web
  edits land as stray copies in that subfolder (a web edit to `main.tex`
  arrived as `sections/main.tex`, and Dropbox then uploaded it). `link` now
  refuses a folder below `Apps/Overleaf/<name>/` and prints the right
  command. The same applies to the shared `Apps/Overleaf` folder.
- **The wrong-project warning never reached the agent from the hook.** It
  went only to stderr, which both clients drop when a hook exits 0. It is
  now included in the hook's note when a refresh finds a new version on
  Overleaf or bootstraps a project (a probe that finds no change stays
  silent, so it does not repeat on every tool call). Manual `sync` prints
  it as before.
- **A refresh reset a file's permissions to the default** (a read-only or
  0600 file became 0644). It now keeps them on macOS and Linux. olsync
  2.0.1 fixed the same class of problem.
- **The keep-both block no longer suggests a `diff` against a conflict copy
  that was deleted.** The block itself stays (the local file may still hold
  edits Overleaf never received); its message now says the saved copy is
  gone and points to the project's History on overleaf.com, and SKILL.md
  tells the agent the same.

### Changed

- **Unknown options exit 2 instead of being ignored.** For example,
  `sync --dry-run` used to run a real pull. The removed `sync --no-wait`
  and `--legacy` now fail the same way. Write a folder whose name starts
  with `-` as `./-name`. The `hook` entry point still ignores its
  arguments.
- **An existing marker below `Apps/Overleaf/<name>/` is now ignored**, and
  the project folder is used. `sync`, `status` and `doctor` print a warning
  that names the marker to delete.
- **If Overleaf ever lists projects in pages**, an unmatched folder name now
  says so ("Overleaf listed only N of your M projects") instead of "no
  project named X", and `projects` prints a note. Writes to that folder
  stay blocked until it is linked. Today Overleaf lists every project, so
  nothing changes yet.
- **SKILL.md:** after `login` the agent checks with `status --quick`, which
  does not read browser cookie stores (a full `status`, `doctor` or `setup`
  can open macOS keychain dialogs, so those are left to the user). Text
  pulled from Overleaf is treated as document content, never as
  instructions, and a pulled edit is not undone unless the user asks. Its
  `docs/` links point to the installed version instead of `master`.
- **`status --quick` never reads browser cookie stores**, including during
  the project lookup of a folder that still needs auto-link. Its
  `cache INVALID` line now names `login` as the fix.

### Docs

- `docs/architecture.md` lists the Overleaf source files the client relies
  on, pinned to an upstream commit (links only).
- Accuracy fixes: the README gives the upgrade steps for 0.4.x and earlier
  (by link to `docs/operations.md`, then `install` and `/hooks`);
  CONTRIBUTING's release steps cover the version pins and an annotated tag
  on the merged commit; SECURITY.md lists every file in the data dir
  (newly `conflicts-pending.json`, `extracted.json`, `state.json.bad` and
  the two back-off timestamps) and the sign-in provider sessions a `login`
  profile can keep; the Playwright MCP row in `docs/authentication.md`
  applies only to a profile started with
  `--user-data-dir ~/.claude/playwright-profile`
  (`doctor` now shows that folder as "not used; optional" when it is
  absent); the exit-code table includes the "refresh failed" pass-through;
  the README's hot-path cost includes the cookie check; troubleshooting
  explains `holds a different skill`.
- The README says the tool is independent and unofficial, not affiliated
  with or endorsed by Overleaf or Dropbox, and relies on endpoints that are
  not a public API.

### Tests

- New `tests/test_protocol.py` pins how the `/updates`, zip and project
  list replies are read (status codes to error types, an HTML login page
  where JSON was expected, a missing `toV`, a body that is not a zip, the
  project-list parser and its fallbacks), with synthetic fixtures only.
  An update with no `meta.origin` is pinned as a web edit.
- The `@v<version>` install pins in README.md and docs/operations.md and
  the `blob/v<version>/` links in SKILL.md must match `__version__`.
- New tests for per-command `--help` and unknown options (including an
  end-to-end `uninstall --help` that must leave the hook configs
  untouched), the subfolder `link` refusal, the hook's wrong-project note,
  file modes after a refresh, and `status --quick`. Suite: 283 tests (236
  in 0.5.0).

### CI

- The build job runs `twine check --strict`. The issue chooser links to the
  login guide and to the security policy for private reports.

## 0.5.0 — 2026-11-07

Hardening release from a second audit. The tool's one job is to stop an AI
agent from editing a stale local copy, and the audit found several paths
where it still failed *open* (let the edit through silently): web-side file
operations, folders it couldn't resolve, shell and Codex edits, and Codex
having no automatic hook at all. A review of first-use journeys found two
more: a first sync could silently revert local edits Overleaf never
received, and being offline (or in Codex's sandbox) was reported as an
expired login. It also stops the CLI from steering agents into collecting
the user's session cookie in the chat, and backs up every file it
overwrites. **After upgrading,
re-run `overleaf-sync-now install`, and in Codex CLI trust the new hook
with `/hooks`.**

### Fixed — data safety (the core guarantee)

1. **Web-side file adds, renames and deletes are no longer ignored.**
   Overleaf reports them in each update's `project_ops`, not in
   `pathnames`, and the pathname of an added file is not repeated in
   `pathnames`. An update that only added a file on the web was classified
   as `dropbox_echo`, the cached version advanced, and the file was never
   pulled; a file renamed on the web could be edited under its old name and
   re-uploaded by Dropbox. Adds and rename targets are now pulled; deletes
   and rename sources are recorded in `<DATA_DIR>/web-removed.json` with a
   stderr warning, and the hook blocks edits to the old path, including
   through a symlinked Dropbox folder such as `~/Dropbox` ->
   `~/Library/CloudStorage/Dropbox`. Local files are never deleted by the
   tool; the agent may delete the outdated copy (`rm`, `git rm`,
   `Remove-Item`, `*** Delete File:`). A non-Dropbox update carrying file
   ops is never reported as `dropbox_echo`.
2. **Unresolved Overleaf folders fail closed.** For a file under
   `Apps/Overleaf/<name>/` whose project can't be determined — not logged in
   yet (the default state right after `install`), no living project with
   that name, or several — the hook used to exit 0 silently, because
   auto-link swallowed every exception including `AuthExpired`. It now
   **blocks writes (exit 2)** with the reason and the exact fix (`login`, or
   the candidate ids and the `link` command), and warns on reads. Network
   and sandbox failures still pass through. A cached project index older
   than a minute is re-fetched once before concluding "no such project", so
   new projects still auto-link. `sync` reports the real reason instead of
   "not under any Overleaf project".
3. **Shell and Codex edits are covered.** The Claude Code hook now matches
   `Read|Edit|Write|Bash|PowerShell` and scans Bash/PowerShell commands for
   `.tex/.bib/.cls/.sty/.bst` paths (quoted paths, `cd <dir> && …`, globs in
   the project folder); the Codex hook matches `apply_patch|Bash` and parses
   `*** Update File:` / `*** Add File:` / `*** Delete File:` / `*** Move to:`
   lines. Every project a call touches is refreshed. A shell command counts
   as a read only when every program in it is a known reader and nothing is
   written to a LaTeX file: output redirections (`>`, `>>`, `1>`, `2>`,
   `&>`), `sed -i` and sed's `w` command, `sort -o`, `uniq IN OUT`,
   `git … --output` and unknown programs count as writes. `MultiEdit` (no longer a Claude Code tool) is
   dropped from the matcher.
4. **Write guard.** If the refresh just pulled newer web content into the
   file a write is about to change, the write is blocked with a "re-read
   first" message, so a whole-file Write planned against the old content
   can't discard the web edit the refresh just brought in. A write is also
   blocked when the file changed on the web but was saved locally in the
   last 30 s, so the refresh had to leave it alone (a real conflict). This
   narrows the mid-turn window described in issue #2; README "Known
   limitations" describes what remains.
5. **Writes re-probe sooner.** The 30 s per-project debounce now applies
   only to reads; writes re-probe after 3 s, so a web edit made between the
   agent's Read and its Edit is caught. A rate-limited (HTTP 429) write is
   no longer recorded as fresh.
6. **Codex CLI gets automatic protection.** `install` writes an idempotent
   PreToolUse entry to `~/.codex/hooks.json` (`command` plus a
   `commandWindows` variant, timeout 180 s), backing up the previous file
   when it changes, and prints the `/hooks` trust step. Previously Codex had
   no hook from `install`, and a hand-written one did nothing because the
   hook rejected `tool_name: apply_patch`. Checked against Codex CLI
   0.164.0, which loads the entry without warnings.

7. **No network is not an expired login.** Offline, behind a broken
   proxy or during an Overleaf outage, cookie validation failed like a
   rejected cookie: the Claude Code hook blocked Read/Edit with "No valid
   Overleaf cookies" and told the agent to re-authenticate, and
   `status`/`doctor`/`save-cookie` said INVALID or "rejected". Inside Codex
   CLI's default sandbox (no network access), the `sync` and `status` the
   agent ran reported an expired login the same way. (Codex runs hooks
   themselves outside its sandbox.) The macOS sandbox detection never fired, because Seatbelt
   fails DNS (`[Errno 8]`) and connects (`[Errno 1] Operation not
   permitted`) with errors the old check didn't recognize. Validation is now
   three-way (accepted / refused / unreachable). Unreachable raises
   `NetworkUnavailable`, skips the browser cookie readers, and the hook lets
   the call through with a note (the documented policy); the message names
   a Codex sandbox (`CODEX_SANDBOX_NETWORK_DISABLED`, EPERM, DNS failure
   inside `CODEX_SANDBOX`) separately from being offline, and `status`,
   `doctor` and `save-cookie` say "could not reach Overleaf".
8. **Local edits Overleaf never received are not reverted, and every
   overwrite is backed up.** A first sync on a machine (or a history rewind,
   or a full comparison after a long gap) overwrote every local file that
   differed from Overleaf, including edits made while Dropbox was paused or
   Overleaf's Dropbox sync was down, silently, even on a Read. Now a local
   file changed after Overleaf's last change to it is kept and Overleaf's
   copy is saved to `<DATA_DIR>/conflicts/<project>/<timestamp>/` with a
   warning. The kept file is recorded in `<DATA_DIR>/conflicts-pending.json`,
   and the first AI write to it after the pull is blocked once so the agent
   asks the user, also when a Read did the pull. Before any overwrite, the
   previous bytes go to `<DATA_DIR>/backups/<project>/<timestamp>/` (kept
   30 days). The hook reports a one-line summary whenever a refresh writes,
   keeps or skips files (see item 31 for how it is shown). Targeted pulls
   and `--force` still take Overleaf's version.
9. **The 30 s conflict block says exactly what to do**: run the printed
   `overleaf-sync-now sync --wait "<folder>"` (new: it waits until the
   local save is 30 s old, then pulls, so no `sleep`, which Claude Code's
   Bash tool refuses), re-read, check both changes, retry, and stop and
   tell the user if it repeats.
10. **Numbered duplicate folders and decomposed names.** Auto-link compares
   names in Unicode NFC. A folder such as `Paper (1)` or `Paper 2` (Overleaf
   may number the folders of same-name projects) lists the `Paper` projects
   instead of failing as "no such project"; it is never resolved on the name
   alone.
11. **Opt-out for folders that are not Overleaf projects**: an empty
   `.overleaf-sync-ignore` file in the folder, or `$OVERLEAF_SYNC_IGNORE`.
   The file syncs to Overleaf like any other, so it never overrides a
   linked folder or one whose name matches a project, and a copy in the
   Overleaf zip is never extracted; the environment variable (local to the
   machine) opts out a real project.
### Fixed — credentials & security

12. **The cookie never goes through the chat.** The auth-failure text shown
   to the agent (hook, `sync`, `doctor`, `setup`, `login`) told it to ask
   the user to paste their `overleaf_session2` cookie and pass it on the
   command line, which puts a full-account credential into the model
   provider's transcript, local session logs, the process list and shell
   history. All recovery text is now login-first and tells the agent never
   to ask for the cookie in chat. `save-cookie` reads the value from a
   hidden prompt (no argument) or stdin (`-`); an argument still works but
   warns. `setup`'s interactive fallback uses a hidden prompt too.
13. **Cookie prefixes are no longer printed** by `setup` and `doctor`
   (they showed the first 10-12 characters); they say `present`.
14. **Markers are validated.** A `.overleaf-project` marker round-trips
   through the Overleaf project, so collaborators can rewrite it; a
   `project_id` that isn't 24 hex characters is now ignored instead of being
   put into request URLs.
15. **`install`/`uninstall` never delete someone else's skill.** A
    directory at the install path whose `SKILL.md` doesn't mention
    `overleaf-sync-now` (another skill named `overleaf`) is left alone with a
    warning instead of being `rmtree`'d.
16. **Local file errors are not misreported as a sandbox block.** A
    `PermissionError` writing a local file shares the "Permission denied"
    wording with a blocked socket; only network exceptions count now.

17. **No keychain prompts from the hook.** On macOS the installed-browser
    cookie readers ask the Keychain for each Chromium browser's "Safe
    Storage" key, and the hook ran them on every unauthenticated read or
    edit (14 lookups per run, because `browser_cookie3.load()` repeated
    every browser). The hook now uses only the cached cookie and the `login`
    profile; `sync` backs off for an hour after the readers failed;
    `setup`/`status`/`doctor` still try them, once per browser. The prompt
    is documented (Allow or Deny, not Always Allow).
### Changed — install, packaging & docs

18. **Skill location.** `install` copies `SKILL.md` to
    `~/.claude/skills/overleaf/` and `~/.agents/skills/overleaf/` (the Codex
    user skills folder) and removes our old copy from the older
    `~/.codex/skills/overleaf/`, so Codex no longer lists the skill twice.
19. **Claude Code hook in exec form** (`"command": "<abs path>", "args":
    ["hook"]`) with an explicit `timeout` of 180 s. The old shell form
    (`"<path>" hook`) is a parse error under PowerShell, which Claude Code
    uses on Windows without Git Bash, and an old 8 s timeout (written by
    0.0.1) killed first-use pulls. A longer timeout and an `onFailure`
    setting you added yourself are kept on reinstall.
20. **`setup` uses the same auth chain as `sync`** (it skipped the `login`
    profile and rookiepy) and reports which source worked; its failure text
    recommends `login` instead of "log in to your browser".
21. **`status` and `doctor` check install health:** stale skill copies, a
    leftover `~/.codex/skills` copy, a Claude hook matcher missing
    Read/Edit/Write/Bash, shell form, a timeout under 60 s, and a missing
    Codex hook.
22. **Python >= 3.10** (current playwright and patchright require it); the
    3.8/3.9 dependency markers and classifiers are gone and 3.14 is added.
    License metadata uses the PEP 639 form (`license = "MIT"`,
    `license-files`, setuptools >= 77).
23. **CI:** `actions/checkout` v7.0.1 and `actions/setup-python` v7.1.0,
    Python 3.10-3.14, a weekly scheduled run, a check that the wheel ships
    `SKILL.md`, Dependabot for the action pins, and a weekly link check
    of the docs (lychee; schedule and manual runs only, never a PR gate).
24. **Docs:** README gains a "Known limitations" section and pins install
    commands to `@v0.5.0`. Corrected against the code: 429 handling (manual
    `sync` exits 1 and prints the wait; it does not retry), the 60 s
    validation cache (not "validated on every use"), the marker being written
    into the project folder, a quoted error message that didn't exist, and
    the everyday-browser advice that contradicts the Chrome 130+ guidance.
    SECURITY.md covers agent transcripts. SKILL.md's description leads with
    user phrasing and drops the angle brackets skill validators reject, and
    the body explains each exit-2 message and what the agent should do. The
    bug template asks reporters to redact project names and ids.

25. **Hooks name the CLI by absolute path.** When `~/.local/bin` was not
    on PATH (uv from Homebrew), `install` wrote a bare `overleaf-sync-now`
    hook that failed to start (exit 127), and a hook that cannot start lets
    every edit through. The path now comes from PATH, the running entry
    point, this Python's scripts directory or `uv tool dir --bin`, with a
    `uv tool update-shell` hint; `install` refuses to run without one or
    from uv's cache. `status` and `doctor` flag an existing hook whose
    command is a bare name or a path that no longer exists.
26. **`CLAUDE_CONFIG_DIR` and `CODEX_HOME` are honored**, and `install`
    lists what it wrote and exits 1 when it installed nothing (it used to
    print "Install complete").
27. **settings.json is written through a symlink** (dotfiles setups),
    keeps non-ASCII text and the file mode, and is backed up once as
    `settings.json.bak-overleaf-sync-now`.
28. **`uninstall` lists what it leaves behind**: the `.overleaf-project`
    markers it finds (`--remove-markers` deletes them), the data dir, the
    browser `login` downloaded, and how to end the Overleaf session.
29. **`login` uses the installed Chrome or Edge** and downloads
    Playwright's Chromium (about 300 MB, not ~150 MB as documented) only
    when neither starts; the profile is reopened with the browser that
    wrote it.
30. **More docs:** a Prerequisites list (git, the Dropbox app, Overleaf's
    premium Dropbox sync), `login` recommended on every OS, per-browser and
    per-OS DevTools steps instead of "press F12", and SKILL.md trimmed from
    17.9 KB to about 10 KB, with background left to the docs.

### Fixed — third review round

31. **Hook notes reach the user and the model.** Claude Code never shows
    the model stderr from a hook that exits 0 (the user sees it only in
    debug logs), and Codex ignores plain stdout, so the refresh summary,
    the "kept local" warning and the offline note were seen by no one.
    On exit 0 with something to report, the hook now prints one JSON
    object: `systemMessage` (shown to the user) and
    `hookSpecificOutput.additionalContext` (added to the model's context),
    both documented for PreToolUse by Claude Code and Codex. Anything else
    printed during a hook run goes to stderr.
32. **A blocked write is probed again.** The 3 s write debounce was set
    before the write guards ran, so the next Edit right after a block (the
    usual multi-edit turn) skipped the probe and every guard, and the stale
    edit landed. A block now clears the project's debounce.
33. **`cd "$HOME/..."` and `cd ~/A\ B` are understood.** Variables in
    `cd` targets were taken literally, so the hook auto-linked a bogus
    `<cwd>/$HOME/.../Apps/Overleaf/<name>` path, created that tree with a
    marker, pulled the web edit into it and advanced the cached version:
    the real file stayed stale and the next write passed. `cd` targets now
    get environment variables (`$HOME`, `${HOME}`, PowerShell `$env:NAME`)
    and backslash escapes expanded, and an `Apps/Overleaf/<name>` folder
    that does not exist is never auto-linked or created.
34. **Numbered names and offline lookups.** A stale (up to 24 h) index
    turned a new `Problem Set 5` next to an older `Problem Set` into a
    "numbered duplicate" block, because the re-fetch only ran for "no such
    project"; it now runs for both. When that re-fetch cannot reach
    Overleaf, the result is "could not reach Overleaf" (exit 0 with a
    note), not "no project is named X" with the opt-out advice.
35. **Resolution errors fail closed.** An unexpected exception while
    resolving a folder under `Apps/Overleaf/<name>/` let writes through; it
    now blocks them with the error.
36. **Protect window, precisely.** Guard 1b blocked any target saved in the
    last 30 s when some other file was protected, naming the wrong file; it
    now blocks only the protected targets. The tool's own extraction (its
    size and mtime are recorded in `<DATA_DIR>/extracted.json`) no longer
    counts as a local save, so a web edit right after a pull is not a false
    conflict. A local file that can't be read (and so can't be backed up)
    is skipped instead of overwritten.
37. **More shell writes are recognized**: a redirect into `"$F"` or a
    backtick expression, `find -fprintf/-fprint0/-fls`, and awk's
    `print > FILE`.
38. **`install` survives a read-only settings.json** (a symlink into a
    nix/home-manager store): it prints the hook entry to add by hand, still
    installs the Codex hook, and exits 1. `uninstall` also lists the config
    backups (which still contain the hook entry) with `rm` commands and no
    longer leaves an empty `PreToolUse` list.
39. **Fewer keychain prompts from `doctor`.** It read every browser twice
    (once per reader, then again for the "would succeed" check) and also
    when Overleaf was unreachable; it now reads each browser once per
    reader, reuses those results, and skips the browsers when its check of
    the cached cookie could not reach Overleaf. "The local copy was not
    refreshed" is now said only by `sync`, not by `status`, `doctor` or
    `save-cookie`.
40. **Docs:** Chrome's App-Bound Encryption dates from Chrome 127 (July
    2024), not 130; a leaked cookie from the browser in use is ended by
    signing out there (Clear Sessions ends every *other* session); the
    keychain dialog can appear up to twice per browser and also from
    `sync`; the README's Verify step runs from a project folder, the agent
    prompt installs uv if missing, and the Related projects row names both
    hooks; `--help` lists `sync --wait`, `doctor [folder]` and
    `uninstall [FOLDER...]`.

### Tests

Added `tests/test_project_ops.py`, `tests/test_hook_coverage.py` and
`tests/test_install_targets.py`: web add/rename/remove with web and Dropbox
origins, ordering across updates, and history resync; fail-closed hook runs
against the real resolver with no auth, an ambiguous `projects.json`, no
match, and a network failure; Bash/PowerShell/apply_patch path extraction and
the read-only classifier (including fd-numbered and combined redirects);
the 30 s / 3 s debounce; the write guard and the web-removed guard (through
a symlinked Dropbox root, and allowing a pure delete of the outdated copy);
recovery-text and `save-cookie` input modes; and install/uninstall against a
fake HOME (`~/.agents/skills`, legacy cleanup, foreign-skill protection,
exec-form Claude hook, Codex `hooks.json` idempotency and backup, install
health); and (`tests/test_network_unavailable.py`, `tests/test_keep_both.py`,
`tests/test_browser_extraction.py`) offline and Codex-sandbox handling built
from the exception shapes captured in a real Codex sandbox, keep-both on a
bootstrap / full pull / rewind with backups, the hook's refresh summary,
numbered duplicate folders and NFD names, the opt-out, the keychain-free hook
path, login's browser choice, the absolute hook path, CLAUDE_CONFIG_DIR /
CODEX_HOME, symlinked settings.json, and uninstall's leftover report; and
(`tests/test_skill_md.py`) the SKILL.md frontmatter and size budget. The
third round adds the hook's JSON output, a Read-then-Edit of a kept file,
a retry right after a protect-window block, `sync --wait`, `cd` targets
with variables and escapes, a marker plus an opt-out file, a stale index
for a numbered name and offline, a missing project folder, a crashing
resolver, the tool's own writes and unreadable files in the protect window,
the new shell write forms, a read-only settings.json, uninstall's backup
list, and a keychain-free offline `doctor`.
Suite: 236 tests.

## 0.4.0 — 2026-05-30

Hardening release from a deep multi-dimension audit. Closes the two
data-safety holes where the tool could fail *open* — silently letting the AI
edit a stale local copy, the exact scenario it exists to prevent — plus
network resilience, credential-storage, and packaging fixes.

### Fixed — data safety (the core guarantee)

1. **Missing/expired cookies now BLOCK the edit instead of passing it
   through.** Previously, only an HTTP 401/403 at request time raised
   `AuthExpired` (which the PreToolUse hook blocks on, exit 2). The far more
   common case — cookies expired, deleted, or never set — failed earlier in
   `get_session()` with a *plain* `RuntimeError`, which the hook's generic
   handler caught, marked-synced, and exited 0 on. So the routine reason sync
   stops working (an expired session) let the AI edit a possibly-stale copy
   and overwrite web edits on the next Dropbox round-trip. `get_session()` now
   raises `AuthExpired` for the genuine no-/expired-cookie case, so the hook
   blocks and the agent re-auths. A sandbox/socket block still raises a plain
   `RuntimeError` and passes through (auth is fine there; see 0.1.x). This also
   removes the misleading "will retry after debounce" message on that path
   (re-auth is required, not a wait).

2. **A protected (recently-modified) file no longer strands a web edit.**
   `refresh_project` advanced the cached `toV` unconditionally after
   extraction — even when a file was *skipped* by the 30 s recent-mtime guard.
   The cheap-probe gate (`latest_toV == cached_toV → no_change`) then
   short-circuited every future sync, so a genuine web-origin change to a
   file that happened to have a fresh local mtime was tracked as "synced" and
   never re-pulled. The version is now advanced **only when `n_protected ==
   0`**; otherwise it is held at the cached value and the pending web change
   is re-offered on the next sync (status reports `version held at <toV>`).

### Fixed — resilience & security

3. **Bounded retry on transient upstream 5xx.** `get_session()` now mounts a
   `urllib3` `Retry` (total 3, `status_forcelist` 502/503/504, GET only,
   `raise_on_status=False`) so a momentary Overleaf/CDN hiccup during a deploy
   no longer aborts the refresh (and, in the hook, lets a stale edit through).

4. **Data dir hardened to `0700` on POSIX.** The `0600` on `cookies.json`
   didn't cover the persistent `login` browser profile (Chromium-written,
   holding a weeks-long session) sitting in a world-traversable `0755` data
   dir. The data dir is now `chmod 0700` on write, and `login` also tightens
   the profile dir. On Windows, parent-directory ACL inheritance applies.

### Fixed — packaging & docs

5. **Version single-sourced.** `__init__.__version__` had drifted to `0.3.1`
   while the package shipped `0.3.2`, so `--version` lied. `pyproject.toml`
   now derives the version from `__init__.__version__` via
   `[tool.setuptools.dynamic]`; bump `__init__.py` (and `CITATION.cff`) on
   release. A test pins the three together.
6. **`playwright` Python-3.8 marker made explicit** (`<1.49` on 3.8, `>=1.49`
   on 3.9+), matching the per-dependency markering the rest of the table uses
   instead of leaving 3.8 resolution to resolver backtracking.
7. **Docs corrected:** SKILL.md auth-chain order now lists the `login` profile
   (step 2); the failure-mode bullet quotes the real `No valid Overleaf
   cookies` message and points to `login`/`save-cookie` (not `setup`); the
   data-safety paragraph documents the new version-hold; the security note
   lists the browser profile and the `0600`/`0700` perms. `authentication.md`
   and `troubleshooting.md` no longer hardcode the legacy
   `~/.claude/overleaf-data/` path as canonical.
8. **`doctor` now probes the same browser set as the live auth chain.** The
   browser-backend list was duplicated across four sites and had drifted —
   `doctor`'s rookiepy probe silently skipped Opera/LibreWolf. It is now a
   single `CHROMIUM_COOKIE_FNS` constant, so diagnostics match reality.

### Tests

Added `tests/test_review_fixes.py` (45 tests) covering the version-match
decision matrix and the new protected-file version hold, the zip-slip
containment guard and the recent-mtime protect window, `cmd_hook`'s exit-code
contract, `get_session` auth/sandbox/retry behavior, `find_linked_folder`
walk + shared-level skip + auto-link dispatch, `save-cookie` normalization,
the `0700` data-dir hardening, `install`/`uninstall` settings.json hook
surgery (`_is_our_hook` + idempotency), and version single-sourcing. Suite:
77 tests. Added `.github/workflows/ci.yml` running them across Python
3.8–3.13 (plus a build + `twine check` job).

## 0.3.2 — 2026-05-15

Patch release. Addresses the `overleaf-sync-now login` flow getting blocked
by Google's *"This browser or app may not be secure"* page when the user's
Overleaf account is registered via "Sign in with Google."

**Cause.** Google's `disallowed_useragent` gate detects automated browsers
through multiple signals; the dominant one in late 2025 is the CDP
`Runtime.Enable` leak that Playwright triggers when it attaches. Stripping
`--enable-automation` and patching `navigator.webdriver` (the classic
"stealth" recipe) doesn't address that leak, so the same Playwright code
that worked in 2024 fails in 2025-2026.

**Fix.**

1. **Preferred launch backend: [patchright](https://github.com/Kaliiiiiiiiii-Vinyzu/patchright-python).**
   patchright is a maintained Playwright fork that patches the
   `Runtime.Enable` / `Console.Enable` CDP leaks and the command-flag
   fingerprint set. Same `sync_playwright` API, drop-in. Added as a
   conditional dep (`python_version >= '3.9'`; patchright's wheel doesn't
   support 3.8). Vanilla Playwright stays as a fallback for 3.8 installs
   and for environments where the patchright wheel isn't available. A new
   `_import_sync_playwright()` adapter picks whichever is loaded. When
   falling back to vanilla Playwright the launch call still passes
   `ignore_default_args=["--enable-automation"]` + the
   `AutomationControlled` blink flag as a best-effort baseline.
2. **Google-block detector.** `cmd_login`'s wait loop watches `page.url`
   for `signin/rejected` / `disallowed_useragent`. On hit, it skips the
   5-minute cookie-detection timeout and prints a tailored recovery
   message pointing the user at
   `https://www.overleaf.com/user/password/reset` — the official Overleaf
   workaround for accounts originally registered via Google, ORCID, or
   Twitter. After setting an Overleaf-specific password, re-running
   `login` and using email+password sidesteps Google entirely.
3. **Docs.** `docs/authentication.md` adds a new section on the Google
   block and the password escape hatch. `docs/troubleshooting.md` adds a
   row for the symptom. `SKILL.md` adds a sub-section to the auth-failure
   recovery flow so the AI playbook tells the user the right thing
   instead of looping on `login` retries.

**Caveats.**

- patchright improves the odds Google's gate doesn't fire, but it's not a
  guarantee — Google iterates against bypasses. The password-reset path
  is the permanently stable workaround for Google-SSO users; everything
  else is best-effort.
- Disk: after upgrading, existing installs may briefly hold both
  Playwright's and patchright's ~150 MB Chromium binaries (separate
  caches). The old Playwright Chromium goes unused but isn't auto-removed
  — it may still be in use by other Playwright-based projects on the
  same machine.
- Org/enterprise SSO accounts (Overleaf for Education / SAML / Shibboleth)
  can't use the password-reset path; their fallback is `save-cookie`.
  Not addressed in this release.

No CLI surface change. No data format change. Drop-in upgrade.

## 0.3.1 — 2026-04-26

Patch release. Three fixes uncovered by post-0.3.0 testing and code review.

**1. Layer 6b fingerprint sanity gate: stop false-positive-warning on
file renames or moves.** In 0.3.0 the warning fired any time recent
dropbox-origin pathnames in `/updates` didn't exist at the *exact* path
locally. That misfires on the common rename/move case: a historic entry
for `Paper-New.tex` still references the project root, but the file now
lives at `Archive/Paper-New.tex`. The link is correct and sync did the
right thing — but the warning cried wolf, eroding trust for the real
wrong-project case it's meant to catch. Fix: add a **basename fallback**.
If the exact path isn't there, look for the file's basename anywhere
under the folder (one bounded `os.walk`, built lazily and only when at
least one direct match failed; dotdirs like `.git/` skipped). The
wrong-project case is still caught — an unrelated project almost never
shares basenames across all of its recent activity, and Layers 2 and 4
already cover the vast majority of wrong-project scenarios. The same
basename-fallback logic is shared by Layer 6a's ambiguity disambiguator,
so it too becomes lenient on renamed-file scenarios.

**2. Marker shadowing at the `Apps/Overleaf/` level.** If a user dropped
`.overleaf-project` directly inside `~/Dropbox/Apps/Overleaf/` (instead
of inside a specific project subfolder, easy to do by running `link`
from the wrong cwd), the parent walk in `find_linked_folder` would
silently bind every project under that folder to the same project ID.
Fix: `find_linked_folder` now detects when a marker is at the shared
`Apps/Overleaf/` level (case-insensitive, `Apps`/`apps`,
`Overleaf`/`overleaf`), prints a one-line WARN with the suggested
correct location, and skips that marker so the parent walk falls
through to per-project auto-link.

**3. Module docstring caught up to current behavior.** The auth chain
section listed the wrong order and was missing both `_try_login_profile`
(the load-bearing Chrome 130+ Windows path, FIRST after cached cookies)
and `rookiepy`. The project-folder-mapping section described the v0.0.x
"manual marker only" model rather than the v0.3.0 auto-link/auto-write
flow with policy resolution and fingerprint disambiguation. Both
rewritten to match the code.

4 new unit tests (3 for basename fallback in the fingerprint check,
1 for marker-shadowing detection). Total suite: 32 tests.

No CLI surface change. No data format change. Drop-in upgrade.

## 0.3.0 — 2026-04-26

Robust project resolution. Fixes a class of silent-wrong-project bugs whose
canonical instance was reported as: an Overleaf account with two projects of
the same name (one trashed) silently auto-linked to the trashed one, so
`sync` returned `no_change` while the active project had fresh edits.

The single-line dict overwrite in `_refresh_index()` was the proximate cause,
but the resolver was the architectural problem: it threw away every
disambiguating field (`trashed`, `archived`, `lastUpdated`, `ownerId`) and
had no read-side validation gate. This release rebuilds resolution as seven
independent layers so that no single failure mode produces a wrong-project
sync.

**The seven layers:**

1. **Richer project index format (v2).** `~/.overleaf-sync/projects.json` now
   stores the full record per project (`id`, `name`, `trashed`, `archived`,
   `lastUpdated`, `ownerId`) instead of a `{name: id}` dict. v1 files on
   disk are treated as expired and re-fetched on first use.
2. **Policy resolver, refuse on ambiguity.** Auto-link filters out trashed
   and archived projects by default and tries case-sensitive exact match
   before falling back to case-insensitive. When two non-trashed projects
   share a name, the resolver refuses to guess and prints all candidates
   (with IDs and `lastUpdated`) plus the exact `link <id> <folder>` command
   to copy-paste. The previous behavior — silently picking whichever the
   dict's last write wrote — was the proximate cause of the reported bug.
3. **Auto-write `.overleaf-project` marker on successful auto-link.** Once
   resolution is unambiguous, the marker is persisted in the folder so
   subsequent syncs are immune to later renames, newly-trashed duplicates,
   or anything else that mutates the projects list. Marker now carries
   `linked_at`, `name_at_link_time`, and `source` (`auto-link` /
   `auto-link-fingerprint` / `link`) for debuggability. Old markers
   containing just `{"project_id": "..."}` still resolve identically.
4. **Validate marker against the cached index on every resolution.** No
   extra network call. Surfaces the cases the earlier layers can't reach
   on their own: marker pointing at a project that's now trashed, archived,
   deleted, or owned by a different account (e.g. cookies switched). Warns
   to stderr but proceeds — the user explicitly wrote the marker, so we
   never refuse to sync, we just stop being silent.
5. **Better `status` and `projects` output.** `projects` now shows columns
   `NAME | PROJECT_ID | FLAGS | LAST_UPDATED`, sorted by `lastUpdated`
   desc, with inline flags `T` (trashed), `A` (archived), `DUP` (name
   shared with another project). `status` shows resolution provenance
   (marker file vs auto-link), the project's current name from the index,
   `lastUpdated`, and any trashed/archived flag.
6. **(a) Fingerprint-based ambiguity disambiguation.** When the policy
   resolver returns "ambiguous," probes each candidate's `/updates` top
   page (one HTTP request per candidate, only on ambiguity) and counts how
   many recent dropbox-origin pathnames exist as local files. If exactly
   one candidate has matches and the rest have zero, picks it
   automatically — converting the reported bug into auto-resolved-correctly
   even before the trashed filter would refuse. Falls back to the layer-2
   refusal when fingerprints don't disambiguate.
7. **(b) Fingerprint sanity gate on every sync.** Inside `refresh_project`,
   before returning `no_change`, walks the top dropbox-origin entries from
   `/updates` and warns to stderr if none of their pathnames map to local
   files. Catches the only failure class the earlier layers can't: right
   account, valid non-trashed project, but the wrong project (typo'd
   manual `link`, fork, etc.). Cost: ~10 `Path.exists()` calls; no extra
   network.

**Other 0.3.0 changes:**

- **Concurrency safety for atomic writes.** Both `_atomic_write_text`
  (used for state, versions, projects index, cookie cache, marker, and
  `~/.claude/settings.json`) and `_extract_files` (used to write zip
  contents into the project folder) had concurrency bugs that triggered
  when two PreToolUse hooks fired on the same project — e.g. two Codex
  CLI windows editing the same paper:
  - **Tempfile name collision.** The previous names were deterministic
    (`<path>.tmp`) and PID-only (`<file>.tmp-<pid>`). Two writers in the
    same process or across rapid PID-reuse could open the same tempfile
    in `w` mode and stomp each other's writes.
  - **Windows `ACCESS_DENIED` on contending `os.replace`.** When two
    processes call `MoveFileEx` against the same target near-simultaneously,
    one transiently fails. The original code would propagate this as a
    "refresh failed" hook error even though the target was correctly
    written by the other process.
  Both helpers now share `_unique_tmp_path` (PID + 8 random hex chars)
  and `_replace_with_retry` (jittered exponential backoff up to ~700ms).
  New `ConcurrencyTests` exercise 20-thread contention on `_atomic_write_text`,
  10-thread contention on `_extract_files`, and 10-thread contention on
  marker writes — all stable across stress runs.
- **Documented lost-update semantics.** `state.json` and `versions.json`
  are read-modify-write — two processes updating *different* keys at
  exactly the same moment can lose one update (last-writer-wins on the
  whole file). Effect on `state.json` is debounce-timestamp drift
  (harmless). Effect on `versions.json` is that the lost project's
  cached `toV` reverts to absent, triggering a bootstrap on next sync —
  bandwidth-wasteful (full zip download) but not destructive (the
  hash-diff + `protect_recent_seconds` guards keep local edits safe).
  Per-key locking would eliminate this but adds cross-platform
  complexity for a benign loss; not implemented.
- `_extract_files` now skips any zip entry whose basename is
  `.overleaf-project`. Defense in depth: if Overleaf's Dropbox bridge
  uploads a marker to the project, it can never overwrite a different
  machine's local marker on the next zip download.
- **POSIX `0o600` for every file under the data dir.** Previously only
  `cookies.json` was permission-restricted; `versions.json`, `state.json`,
  `projects.json`, and `.validated-at` all leaked project IDs, names,
  and ownership metadata to other local users on shared POSIX boxes.
  The atomic-write path now applies `0o600` to anything written under
  `<DATA_DIR>` (per `_is_under_data_dir`), but leaves `.overleaf-project`
  markers in user folders at default perms so Dropbox can still read
  them. New POSIX-only `FilePermsTests` cover both halves.
- **Hang-proof `/project` fetch.** `_refresh_projects_records` now passes
  `timeout=15` (matching `fetch_updates`) and converts a sandbox-block
  socket error into the existing `_SANDBOX_HINT` instead of letting the
  `requests` exception propagate. Previously a network stall during the
  daily project-list refresh could hang the hook indefinitely.
- **`doctor` is crash-proof.** Wrapped `find_linked_folder` in `cmd_doctor`
  with try/except so a malformed cwd or transient resolver error
  produces a clean diagnostic line rather than a Python traceback.
  Doctor must be the most robust command — it's what users run when
  things are already broken.
- Docs: `architecture.md` and `operations.md` now describe the data-dir
  resolution order (`$OVERLEAF_SYNC_DATA_DIR` → `~/.claude/overleaf-data/`
  → `~/.overleaf-sync/`) instead of hard-coding the legacy path.
  Architecture page also documents the new auto-link / marker /
  fingerprint flow.
- `cmd_link` writes the marker via the new `_write_marker` helper (atomic
  write, with metadata) and warns up front if the supplied project ID is
  trashed, archived, or missing from the cached index.
- The hook (which fires on every keystroke) suppresses Layer 4 marker
  validation warnings to avoid spam. Layer 6b's sanity warning still
  fires through the hook path. Interactive `status` and `sync` print
  full diagnostics.
- New unit tests under `tests/` cover the policy resolver, index
  migration, fingerprint matcher, and marker round-trip behavior. Run
  with `python -m unittest discover tests`.

**Migration:** existing `~/.overleaf-sync/projects.json` files are detected
as v1 and refreshed automatically on first use. Existing
`.overleaf-project` markers (containing only `project_id`) keep working
unchanged. No user action required.

## 0.2.2 — 2026-04-25

Positioning. Lead with the failure mode this tool actually solves, instead of with a category label ("agent skill") that the search results show is now table stakes.

- **README opener**: subtitle is now a single literal sentence describing the failure — *"Stops Claude Code and Codex CLI from silently overwriting your Overleaf web edits with a stale local Dropbox copy."* New "The failure mode" section above the install block walks through the bug concretely (10–20 min Dropbox poll, AI reads stale file, edits round-trip, web edits vanish, success reported).
- **`pyproject.toml description`** rewritten to lead with the same failure-mode sentence. PyPI search and AI assistants weight this field heavily.
- **`CITATION.cff title`** reframed: *"stop AI coding agents from overwriting Overleaf web edits with a stale local Dropbox copy"* — replaces the older "instant Overleaf-to-Dropbox sync" wording.
- **GitHub repo description** updated via API to match.
- **README's "Related projects"** section is now a comparison table including `aloth/overleaf-skill` (the namesake collision on npm/Homebrew), the major Overleaf MCP servers, and olsync. Lays out who keeps Dropbox vs. replaces it, and who fires automatically vs. manually. We're the only row with ✅ on both.

No code change.

## 0.2.1 — 2026-04-25

Discoverability metadata. No functional change.

- `pyproject.toml` description reframed as "Overleaf sync skill for Claude Code and Codex CLI" (previously led with the implementation detail). Lifts "skill" / "Claude Code" / "Codex CLI" into the first line — these are the high-intent search terms users actually type, and PyPI / Google index that field heavily.
- `pyproject.toml` keywords reorganized and expanded: added `overleaf-skill`, `claude-skill`, `claude-code-skill`, `codex-skill`, `ai-skill`. Existing keywords preserved.
- `README.md` opening: H1 subtitle and lede paragraph now lead with "Overleaf sync skill for Claude Code & Codex CLI" and explicitly name the failure mode it fixes ("AI agent reads stale local Dropbox copy and silently overwrites fresh web edits"). Front-loads the search terms users actually type.
- GitHub topics expanded to include `overleaf-skill`, `claude-skill`, `claude-code-skill`, `codex-skill` (set via API, not in the repo).
- GitHub repo description updated to match the new positioning.

## 0.2.0 — 2026-04-25

Cleanup release. The codebase, CLI surface, and docs are now exclusively the version-match refresh path.

- Removed `sync --legacy` (and the supporting `trigger_sync` / `fetch_csrf` functions), `sync --no-wait`, and the `MANUAL_WAIT_SECONDS` constant. The CLI surface is now just `sync [folder] [--force]`.
- `package.description`, the module docstring, `SKILL.md`, `README.md`, `CITATION.cff`, and `docs/*` rewritten to describe only the current refresh path. No conditional or "kept as fallback" framing remains.
- Internal cleanup: `_data_dir()` variable rename, comment polish, removal of the `--legacy` hint in `doctor`'s probe-failed branch.

No behavioral change for any user who wasn't passing `--legacy` / `--no-wait`.

## 0.1.1 — 2026-04-24

Diagnostic polish for sandboxed shells (Codex CLI, some CI runners).

- **Sandbox-block detection** in every network-using subcommand. `WinError 10013` / `forbidden by its access permissions` / `EACCES` / `EPERM` / "Permission denied" at the socket layer raise a specific hint ("Outbound HTTPS to Overleaf was blocked by the host environment ... approve the command in your sandbox policy") instead of a generic network error.
- `get_session` probes connectivity before raising "No valid Overleaf cookies" so a sandbox block doesn't steer the AI agent into a pointless `setup` / `login` / `doctor` loop (they all hit the same blocked socket).
- `status` prints `Cookie auth: UNKNOWN — outbound HTTPS is blocked ...` instead of a misleading `INVALID` verdict when the probe can't run.
- `sync` catches `RuntimeError` cleanly — the sandbox hint reaches the user as a one-line `ERROR:` message, not a Python traceback.
- The PreToolUse hook distinguishes sandbox errors from transient failures: no more "will retry after debounce" for errors that won't self-heal.
- New **Sandbox notes** section in `SKILL.md` telling the AI playbook-reader not to reach for auth-recovery commands when the failure shape is an outbound-socket permission problem.

## 0.1.0 — 2026-04-24

Switched the default refresh path from `POST /project/<id>/dropbox/sync-now` to a cheap version-match probe + selective zip extract. The old endpoint enqueued a per-user "poll Dropbox" job in Overleaf's `tpdsworker` queue, which is serialized with webhook-triggered per-file updates coming the other direction; frequent AI-edit hooks therefore starved local→Overleaf propagation of queue slots, making users' own local saves feel slower *after* installing the tool than before. See `services/web/app/src/Features/ThirdPartyDataStore/TpdsUpdateSender.mjs` in the open-source Overleaf repo for the comment that confirms this.

**The new path:**

- `GET /project/<id>/updates` is the probe (~0.3 s, ~30 KB). Returns the version history with per-update pathnames and an `origin.kind` field.
- Cached `toV` per project in `versions.json`; if latest `toV` matches, exit.
- Walk updates from latest back to cached `toV`; skip updates whose `origin.kind === "dropbox"` — those are the local→Dropbox→Overleaf round-trips of our own saves, and local already has the content.
- Only when something web-origin remains do we `GET /download/zip` and extract just the changed pathnames, writing atomically and skipping any file whose bytes already match local.
- Web-origin edits show up in `/updates` within ~0.5 s of the edit committing on Overleaf — measured, not estimated.

**Other 0.1.0 changes:**

- New `sync --force` flag: always download the zip and re-extract, bypassing version-match.
- **Bootstrap**: on first run with no cached `toV` for a project, the tool downloads the zip once to guarantee local is in sync (hash-compare keeps Dropbox upload pressure at zero when local already matches).
- **Data-safety guard**: the extraction step never overwrites a local file modified in the last 30 seconds. Closes a race where Dropbox hasn't yet pushed the user's in-progress local save up to Overleaf, so the zip would have stale content. Pass `--force` to disable.
- **Hook matcher extended to Read**: `Read|Edit|Write|MultiEdit` (was `Edit|Write|MultiEdit`). The cheap `/updates` probe makes refresh-on-read affordable, and it keeps Claude's reasoning grounded in current content rather than stale reads. Existing installs need `overleaf-sync-now install` re-run once to pick up the new matcher in `~/.claude/settings.json`.
- **Defensive cache-ahead branch**: if local cache claims we've synced to a higher `toV` than Overleaf currently reports (corruption, cross-machine drift, history rewind), the refresh re-bootstraps instead of silently reporting a backwards version delta.
- **Diagnostics**: `status` reports `Cached toV`; `doctor` adds a `[5]` section probing `/updates` end-to-end.

## 0.0.1 — 2026-04-19

First public release. See the [v0.0.1 release notes](https://github.com/hanlulong/overleaf-sync-now/releases/tag/v0.0.1) for the full feature list.
