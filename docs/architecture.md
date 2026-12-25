# Architecture

How `overleaf-sync-now` is wired together, and where it puts things.

## Files the tool writes

Everything `install` writes is **user-global**. Apart from the project's own files, the only file the tool writes into a project folder is the `.overleaf-project` marker that auto-link drops there (see [Auto-link](#auto-link)); because it sits in the Dropbox folder, Dropbox copies it to your other computers. Overleaf's published code ignores dotfiles that arrive from Dropbox (all but `.latexmkrc`), so it should not show up in the project.

| Path | Purpose |
|---|---|
| `~/.local/bin/overleaf-sync-now` | CLI binary (on PATH) |
| `~/.claude/skills/overleaf/SKILL.md` | Skill description for Claude Code |
| `~/.agents/skills/overleaf/SKILL.md` | Skill description for Codex CLI (user skills folder; since 0.5.0) |
| `~/.claude/settings.json` | Claude Code PreToolUse hook entry (written through a symlink; the previous content is kept once as `settings.json.bak-overleaf-sync-now`, an unreadable file as `settings.json.broken-<time>`; the file is only written when the entry changes, and the entry keeps its position). `$CLAUDE_CONFIG_DIR` replaces `~/.claude` when set. |
| `~/.codex/hooks.json` | Codex CLI PreToolUse hook entry (since 0.5.0; the previous file is backed up as `hooks.json.bak-<timestamp>` when install changes it; the copies are `0o600`, and `install` corrects older ones; the entry keeps its position, because Codex ties its trust to it). `$CODEX_HOME` replaces `~/.codex` when set. |
| `<DATA_DIR>/cookies.json` | Cached `overleaf_session2` cookie (POSIX `0o600`) |
| `<DATA_DIR>/state.json` | Debounce timestamps per project folder (POSIX `0o600`) |
| `<DATA_DIR>/versions.json` | Last-synced Overleaf `toV` per project folder (since 0.1.0; POSIX `0o600`) |
| `<DATA_DIR>/projects.json` | 24-hour-cached project records (id, name, trashed, archived, lastUpdated, ownerId — since 0.3.0; POSIX `0o600`) |
| `<DATA_DIR>/web-removed.json` | Paths deleted or renamed on overleaf.com whose local copy still exists (since 0.5.0; POSIX `0o600`) |
| `<DATA_DIR>/conflicts-pending.json` | Kept newer local files whose next AI write is blocked once, with the path of Overleaf's saved copy (since 0.5.0; POSIX `0o600`) |
| `<DATA_DIR>/replaced-pending.json` | The opposite case: files whose unsent local text a pull replaced, with the path of the saved local text; also blocks one write (since 0.6.0) |
| `<DATA_DIR>/pulled-unread.json`, `asked.json` | Files a pull rewrote that an agent session has not read since; one-time blocks shown in the last seconds, so that parallel calls of one turn get the same answer (since 0.6.0) |
| `<DATA_DIR>/probed.json`, `pending.json`, `held.json`, `overwritten-seen.json` | When each folder was last checked (after an upgrade from 0.5, until the first check: the version 0.5 had recorded); web changes that are known but not here yet; how often one was missing from the download; up to which version overwritten web edits were looked for, and reports of them that no hook or `sync` has printed yet (since 0.6.0) |
| `<DATA_DIR>/left.json` | Files that were not pulled because somebody was editing them on Overleaf, with the version the local copy is from (since 0.6.0) |
| `<DATA_DIR>/late.json` | Hashes of local texts that Dropbox may still have to bring to Overleaf: what each call that may write a file found there, and what a pull replaced, for half an hour and at most 20 per file (since 0.6.1) |
| `<DATA_DIR>/project-notes.json`, `unprotected-seen.json` | When each link was last checked (once a day), and which links were made or confirmed on this computer; when the "is NOT checked against Overleaf" note was last shown for a folder, and the full login instructions to a read (since 0.6.0) |
| `<DATA_DIR>/folders.json` | Which local folder each project id belongs to; a second copy of the same project gets its own state (since 0.6.0) |
| `<DATA_DIR>/account.json` | The Overleaf user id behind the session, and of the account your Dropbox saves come from when that is another one, to tell your own Dropbox saves from a co-author's (since 0.6.0) |
| `<DATA_DIR>/skill-installed.json` | Hashes of the `SKILL.md` texts that `install` wrote, to recognise one you edited (since 0.6.0) |
| `<DATA_DIR>/extracted.json` | Size, mtime and hash of the files the tool itself last wrote, so they don't count as local saves, and the Overleaf version each file was compared with (for a local save that came back from Overleaf unseen: that save's version, then the last one really compared) (since 0.5.0; POSIX `0o600`) |
| `<DATA_DIR>/browser-profile/` | Browser profile that `login` opens (with the installed Chrome or Edge when available). Nothing else reads it. |
| `<DATA_DIR>/backups/<project>/<timestamp>/` | Previous local version of every file a refresh overwrote (since 0.5.0; pruned after 30 days). `backups/skill/` holds a `SKILL.md` you had edited when `install` replaced it (never pruned). |
| `<DATA_DIR>/conflicts/<project>/<timestamp>/` | Overleaf's version of a file kept locally because it had newer local edits, and web versions that a Dropbox save had overwritten (never pruned) |
| `<DATA_DIR>/.validated-at` | When Overleaf last accepted the saved session, with a short hash of the cookie |
| `<DATA_DIR>/.browser-cookies-failed-at` | One-hour back-off after no installed browser had a valid login (since 0.5.0) |
| `<DATA_DIR>/locks/` | Empty lock files, so that parallel hooks wait for each other (since 0.6.0) |

Versions up to 0.4.x copied the skill to `~/.codex/skills/overleaf/`. Codex documents `~/.agents/skills` as the user skills location, and a second copy makes it list the skill twice, so `install` removes that copy (only if it is ours). Only a `SKILL.md` with the heading `# overleaf-sync-now` counts as ours; another skill in that folder is never touched. `install` replaces only that file, and `uninstall` removes it and then the folder if nothing else is in it.

`<DATA_DIR>` resolution order: (1) `$OVERLEAF_SYNC_DATA_DIR` if set; (2) `~/.claude/overleaf-data/` if it exists (legacy installs); (3) `~/.overleaf-sync/` (default for new installs). `~` is expanded in the variable, and a relative path is taken from the home folder.

`install` is idempotent — re-running it refreshes the skill files and hook in place. The auto-link logic walks each edited file's path upward to find `…/Apps/Overleaf/<name>/`, so the same install applies to every Overleaf project under your Dropbox.

## The PreToolUse hook

The hook runs before tool calls that touch `.tex`, `.bib`, `.cls`, `.sty`, or `.bst` files. Other tools and other file types pass through untouched.

| Client | Tools (matcher) | Where the paths come from |
|---|---|---|
| Claude Code (`~/.claude/settings.json`) | `Read\|Edit\|Write\|Bash\|PowerShell\|Grep` | `tool_input.file_path`; for Grep, `tool_input.path` or the working directory; for Bash/PowerShell, `tool_input.command` and the scripts it runs |
| Codex CLI (`~/.codex/hooks.json`) | `apply_patch\|Bash` | the `*** Update File:` / `*** Add File:` / `*** Delete File:` / `*** Move to:` lines of the patch in `tool_input.command`; for Bash, the command and the scripts it runs |

The Claude Code entry is written in exec form (`"command": "<abs path>", "args": ["hook"]`), so no shell parses it; shell form (`"<path>" hook`) is a parse error under PowerShell, which Claude Code uses on Windows without Git Bash. It sets `"timeout": 180` so a first-use bootstrap pull isn't killed (a longer timeout, `onFailure` and `additionalContextLimit` that you set yourself are kept). The Codex entry is a shell command string (`command`, plus a `commandWindows` variant), which is the only form Codex supports; Codex runs it only after you trust it with `/hooks`. Codex 0.166 or later is needed: older versions send the session's directory instead of the command's. On Windows it takes 0.174, before which PowerShell could turn the hook's exit code 2 into 1.

`src/overleaf_sync_now/hook_targets.py` turns a payload into a plan: read or write, the files it names, and the folders it may write to. It splits a shell command into its simple commands (also inside `$(…)`, loops, functions, `bash -c` and `find -exec`), follows `cd` and variables, and expands globs. It never runs anything.

- A command is a read when every simple command in it is a known read-only program (`cat`, `grep`, `sed -n`, `git diff`, `latexmk`, …) and nothing is redirected into a LaTeX file. Anything else is a write.
- Only the files a command may write are guarded. In `cp main.tex /tmp/`, `main.tex` is only read, and `cp -r out/ tables/` guards the files that `out/` has, too (every file, when an earlier part of the command may have put more into `out/`; so does `cp out/*.tex tables/`).
- If the text does not show which file is written (`"$dir/$name.tex"`, a script that names none, `xargs`), every LaTeX file of the project is guarded.
- A script file that the command runs is read as if its text stood in the command (since 0.6.1): the argument of an interpreter, of Stata, `jupyter` and the like, `./fix.sh`, `source env.sh`, `python3 -m pkg.mod`, `python3 < fix.py`, `matlab -batch name`, the Snakefile, `.ps1` and `.bat` files on Windows, and the recipes in a Makefile that the given targets need. Other build tools are not followed, and neither are scripts that `xargs`, `find -exec` or `tmux` start. So are the files next to it that it imports, runs or names (`from config import PAPER`, `source("paths.R")`, `os.system("python3 export.py")`, `config.yaml`, `.env`): up to 12 files of at most 300 KB, or 60 that are not larger than that together. Python code that shows no sign of a write and imports only modules for reading and computing is a check, not a write. Tools that only look at a script (`black`, `ruff`, `py_compile`) do not run it.
- A script that names a folder but no LaTeX file in it (`shutil.copytree(new, "tables")`, `open("tables/" + name, "w")`) may write every LaTeX file in that folder, so these are guarded, too (since 0.6.1). One that searches a document for its `\input` lines and writes files may write any file of the project. File names that a script takes from data without naming their folder are not seen. A folder put together as text (`f"{ROOT}/tables"`) counts only when the script copies a whole folder or when the file name follows directly (`f"{ROOT}/tables/{name}"`).
- Edits that name the old text (`Edit`, `sed s/…/…/`, a patch) fail by themselves when that text is gone. Whole-file writes and edits by line number do not, so they also need the agent to have read the pulled text.
- A command that names no LaTeX file counts when something else says that it changes one (since 0.6.1): the script it runs mentions one, or it copies, unpacks, moves, deletes or replaces text in a folder that has some, or it changes the files of a git repository that has some (`git pull`, `git stash`); a project that was linked by hand counts also when it is a folder below the one that is changed. Files that come from a list without LaTeX files (`git ls-files '*.py' | xargs sed -i …`) don't. In a script, each command is judged by itself. A search or a compile (`rg foo`, `latexmk`, a script that runs it) refreshes the project it runs in. Everything else is ignored.

| Step | What happens |
|---|---|
| **1. Tool + path filter** | Not one of the tools above, or nothing that touches a LaTeX file → exit 0. |
| **2. Resolve** | Walk each path upward to a `.overleaf-project` marker or `…/Apps/Overleaf/<name>/` (a folder listed in `$OVERLEAF_SYNC_IGNORE` is opted out; a `.overleaf-sync-ignore` file opts a folder out only when no marker links it and its name matches no project, because Dropbox copies that file to the user's other computers). A project folder that does not exist yet is left alone (no marker is written). Map `<name>` → project ID via the cached project index (refreshed every 24 h, and once more before concluding that no project has that name or that a numbered folder like `Problem Set 5` has no exact match). See [Auto-link](#auto-link). |
| **3. Fail closed** | Under `Apps/Overleaf/<name>/` but unresolved (not logged in, no living project with that name, several, a numbered duplicate, a marker that names another project than the folder's name does, a project page without a readable list, or an unexpected error while resolving) → **writes exit 2** with the reason and the exact fix; reads get a warning and proceed. Network/sandbox failures pass through, including a failed re-fetch of a stale project list. |
| **4. Lock and debounce** | One refresh per project folder at a time (a file lock), so parallel calls wait for the first one and use its result. A command that touches several projects checks them one after the other; if the time runs out before all are checked, a write to the others is blocked. Reads: skip the probe if this folder was probed in the last 30 s. Writes: skip only within 3 s. |
| **5. Login** | Use the cached cookie if it was validated in the last 60 s; otherwise ask Overleaf. Refused → a write is blocked with the login instructions. The hook never reads installed browsers, the keychain or the `login` profile. No answer from Overleaf (offline, sandbox) → the call proceeds with a note. |
| **6. Probe** | `GET /project/<id>/updates` (~30 KB, ~0.3 s). Compare the latest `toV` with the one in `versions.json`. HTTP 403 (no access) and 404 (no such project) block writes with their own text, because logging in again would not help. |
| **7. Decide** | • `toV` unchanged → nothing to do. • Only your own saves coming back through Dropbox (`origin.kind == "dropbox"`, your user id) → nothing to pull. • A save of yours from another computer that Dropbox has not brought here yet → that file, too. If the local file was put here in the last two minutes with an older time (`mv main.tex.bak main.tex`), the save may be what was just undone here, so it is looked at again after that. (Windows does not record when a file was moved.) • Changes from the web, or from a co-author's Dropbox → continue with those paths. • A file that was edited on Overleaf in the last 90 s and that this call does not use → left for later, because the pulled file goes back up through Dropbox and would replace what is typed in the meantime. A call that reads or edits it pulls it, and so does any call once it has been quiet for 90 s. `sync` by hand and a comparison of every file do not wait. A chain of file adds, renames and deletes (`project_ops`) is replayed in order first. • History shorter than the gap, a first sync or a rewind → compare every file. |
| **8. Pull** | `GET /project/<id>/download/zip` once, compare each file, write only what differs, after copying the local bytes to `backups/`. Which side wins is in the table below. A local file is taken for sent when one of your saves reached Overleaf after it was written. Of two quick saves that can be the first, so before such a file is replaced, `/diff` is asked what the save really brought (at most ten requests per pull; without an answer the note says that the backup may hold unsent edits). Files are compared without regard to CRLF, nothing is written into `.git` and only LaTeX files into other dot folders, and local files are never deleted. A file that cannot be downloaded, read or written stays pending: the cached version is held back, so the next refresh tries again. Inside the hook the whole refresh stays under the hook's own time limit, minus 25 s. If something hangs longer than that (a stalled download, a disk), the hook stops itself before the client does and blocks a write to a file that is known to have changed on Overleaf. |
| **9. Look for overwritten web edits** | A web edit (also a file added or restored there) followed by a Dropbox save, delete or rename of the same file may be gone: Overleaf replaces its copy with what arrives. `GET /project/<id>/diff` gives the text before and after the web edit; if that save lost words added there and they are still missing (or put moved text back in its old place), the web version goes to `conflicts/` and the note quotes them. This runs after the pull, which may have replaced the last local copy of such an edit. If the pull found a file equal, or replaced a text that may not have been sent, `/updates` is asked once more first, because a save can arrive between the first answer and the download; after a gap longer than one history page a longer one is asked for (`?min_count=200`), only for this step (both since 0.6.1). A text that a pull replaced can still be on its way to Overleaf. For half an hour the tool remembers its hash (`late.json`), and those of the texts that the hook found in the file before each call that may write it: several quick saves arrive one after the other, and the pull sees only the last. When one of them arrives, it is not pulled as if it came from another computer, and the web edits since the version before the pull are looked at again. If the copy here still has them, Dropbox will bring them back and nothing is reported; but if another pull replaces that copy before that, they are looked at once more (since 0.6.1). A web edit that ended more than 30 minutes before the save is not checked: Dropbox has normally delivered it by then, so what is missing was taken out on purpose. Neither is an edit that came through Dropbox from the same person as that save: people take their own sentences back. Where the history has several people's saves in one entry, `/diff` says who changed the file. At most five such pairs of web edit and save are checked per refresh, the newest first, and each is reported once: the report is kept until a hook or `sync` has printed it. |
| **10. Write guards** | For writes only, exit 2 when a target: was just rewritten by a pull, or was rewritten earlier and not read since (a whole-file write or an edit by line number); was saved locally in the last 30 s and also changed on the web; is known to have changed on Overleaf but is not here yet; may have changed there, because the whole project had to be compared (after a long gap, or on a first sync that is too slow for the hook) and the download failed; was kept, or replaced, with a different version on the other side (once each); was deleted or renamed on the web (deleting the old local copy is allowed). A block clears the write debounce, so that the retry is checked again. |

Which version ends up in the folder, for a file that differs from Overleaf:

| The local file … | Result |
|---|---|
| was saved in the last 30 s | Local stays, the web version goes to `conflicts/`. The next refresh looks again. |
| is what the tool wrote last | Overleaf's version is pulled. |
| changed here, and Overleaf's history does not list it as changed | Local stays; it is on its way to Overleaf. |
| changed on both sides (targeted pull) | Overleaf's version is pulled, the local one goes to `backups/`, and the hook reports the pair and blocks one write. |
| first sync, rewind or long gap (the history page does not reach back to the version the local copy is from), and the local file is newer than Overleaf's last change to it | Local stays, Overleaf's version goes to `conflicts/`, and the hook blocks one write. |
| `sync --force` | Overleaf's version is pulled, the local one goes to `backups/`. |

## Exit codes (hook)

| Code | Meaning | Effect on the AI agent |
|---|---|---|
| `0` | Refresh succeeded, nothing changed, debounced, a read, or Overleaf could not be reached and nothing is known to be pending (offline, 429, 5xx, a sandbox without network access), or Overleaf answered in an unexpected way (another HTTP error, an unreadable reply or zip): the call proceeds with "refresh failed" and the project is debounced | Tool call proceeds. When there is something to report (the refresh summary, a kept file, an offline note), the hook prints one JSON object on stdout: `systemMessage` (shown to the user) and `hookSpecificOutput.additionalContext` (added to the model's context). Both clients document these fields; Claude Code never shows exit-0 stderr to the model, and Codex ignores plain stdout. The same text also goes to stderr (Claude Code's debug log). |
| `2` | A write that must not proceed: not logged in, no access to the project, folder unresolved (no project with that name, several, or a numbered duplicate such as `Paper (1)`), one of the write guards in step 10, or an internal error while the target is in an Overleaf project | Tool call is **blocked**; Claude Code and Codex show the stderr reason to the model, which can fix it (re-read, `link`, ask the user to `login`). |

The choice to exit 0 on transient errors is deliberate: blocking your AI session over a momentary problem is worse than risking one stale read. A hook that cannot start also lets the call through by default; Claude Code 2.1.295 and Codex 0.173, or later, accept `"onFailure": "block"` on the hook entry if you prefer the opposite. It then applies to every matched tool call in every folder. To block only edits, keep two entries: one with the matcher `Edit|Write` (Codex: `apply_patch`) and that setting, and one for the other tools without it. `install` keeps both.

`sync` exits 1 when something on Overleaf is not here afterwards (a failed download, a file saved here in the last 30 s, a project without history) and says what; `diff` exits 0 (equal), 1 (different) or 2 (failed).

## Auto-link

The mapping `…/Apps/Overleaf/<name>/` → Overleaf project ID uses a **24-hour-cached project index** fetched once per day from `https://www.overleaf.com/project`. The index lives at `<DATA_DIR>/projects.json` and stores the full record per project (id, name, trashed, archived, lastUpdated, ownerId, accessLevel, source) so the resolver can apply policy: leave out trashed and archived projects and those shared by link, which Overleaf does not sync; refuse to guess on duplicate names; break a tie by looking which project's recent Dropbox-origin files exist locally, if every candidate gave an answer. A marker is written only from a list fetched within the last minute.

On a successful auto-link, the resolver writes a `.overleaf-project` marker into the project folder so subsequent syncs skip the index lookup entirely. The marker carries `project_id`, `folder` (the folder's own name), `linked_at`, `name_at_link_time`, and `source` (`auto-link` / `auto-link-fingerprint` / `link`). When the folder has another name than an auto-link marker says, the folder was renamed or copied. If the project was renamed on Overleaf too, the marker is kept and updated; otherwise the folder is matched by its own name. An auto-link marker in a copy outside `Apps/Overleaf` is ignored. A marker written by `link` is valid anywhere, except in a copy that lies beside the original.

A marker inside `Apps/Overleaf` can also come from a co-author who added it to the project on overleaf.com. So a marker whose project has another name than the folder, although a living project with the folder's name exists, is only used after `link` was run on this computer for a folder of that name. Until then nothing is pulled and edits are blocked. This also holds for a hand-linked folder that was renamed. While no project has the folder's name, the marker is followed and the project list is looked at again every five minutes, because Overleaf makes a project for a new folder a minute or so after it was uploaded.

Dropbox names the `Apps` folder in the account's language. The names that could be confirmed are built in; `$OVERLEAF_SYNC_APPS_DIR` adds one more folder (an absolute path, `~` allowed). A folder `…/<unknown name>/Overleaf/<project>/` in Dropbox is not checked, and the hook says so once a week.

Once a day per project the hook also checks whether the link still makes sense, and says when the project is trashed, archived, read-only, shared by link, gone, or not the only one of its name. (Overleaf turns off Dropbox sync for the whole account when two projects share a name.) `<DATA_DIR>/project-notes.json` holds the time of that check.

If the auto-link is wrong (folder name differs from the Overleaf project name, or two projects share a name) drop the marker explicitly:

```bash
overleaf-sync-now link <project_id> .
```

The marker takes priority over the auto-link. The refresh skips any zip entry named `.overleaf-project`, `.overleaf-sync-ignore` or `.git`, also in another spelling that a disk may take for the same name (`.Overleaf-Project`), so a file in the Overleaf project can never overwrite the local marker.

## How the endpoints were found

Overleaf's `/project/{id}/...` endpoints aren't publicly documented. The three used by this tool — `GET /project/{id}/updates`, `GET /project/{id}/download/zip` and, since 0.6.0, `GET /project/{id}/diff?pathname=…&from=…&to=…` — were identified by reading Overleaf's open-source web service. `/updates` is the read-only history endpoint the editor uses for the changes panel; it returns per-update `{fromV, toV, pathnames, meta.origin}`, and the `meta.origin.kind == "dropbox"` field is what lets us cleanly tell apart our own Dropbox-bridge round-trips from genuine web edits. `/download/zip` is the project-export endpoint surfaced in the editor's Menu. `/diff` is what the History panel shows for two versions of a file; the tool uses it only to look at a web edit that a Dropbox save followed, and at what a save of yours brought: before the local file is replaced, and when a pull had replaced that file here in the last half hour. It does without it when it fails.

`/download/zip` does **not** support HTTP `Range` requests (tested: returns `200` with the full body regardless of the `Range` header; `Transfer-Encoding: chunked`, no `Accept-Ranges`). So the zip is always full-project. The version-match probe is what stops us from downloading unless something genuinely changed.

### Overleaf sources this relies on

Checked against [overleaf/overleaf at `e039ad2`](https://github.com/overleaf/overleaf/tree/e039ad26c5bf5422eb57b89fc7e57c75055e631d) (2026-09-17). These are links only; no Overleaf code is copied (Overleaf is AGPL-3.0). If Overleaf changes one of these, `tests/test_protocol.py` pins what the client expects.

- [`SummarizedUpdatesManager.js`](https://github.com/overleaf/overleaf/blob/e039ad26c5bf5422eb57b89fc7e57c75055e631d/services/project-history/app/js/SummarizedUpdatesManager.js#L249-L274) (project-history): builds the `/updates` history and never merges updates of different `meta.origin`, so a Dropbox round-trip stays apart from web edits, with `origin.kind == "dropbox"`. It does merge neighbouring updates of the *same* origin within five minutes, also from different users. So a co-author's Dropbox save right next to yours shows up as one entry, and the tool cannot tell whether one replaced the other.
- [`UpdateMerger.mjs`](https://github.com/overleaf/overleaf/blob/e039ad26c5bf5422eb57b89fc7e57c75055e631d/services/web/app/src/Features/ThirdPartyDataStore/UpdateMerger.mjs) (third-party data store): applies a file that arrives from Dropbox to the project as a doc or a binary file. It replaces the document; there is no merge.
- [`ProjectListController.mjs`](https://github.com/overleaf/overleaf/blob/e039ad26c5bf5422eb57b89fc7e57c75055e631d/services/web/app/src/Features/Project/ProjectListController.mjs#L732-L764) (web): renders the dashboard's `ol-prefetchedProjectsBlob` as `{totalSize, projects}` with a default page size of 20; [pagination is still a TODO](https://github.com/overleaf/overleaf/blob/e039ad26c5bf5422eb57b89fc7e57c75055e631d/services/web/app/src/Features/Project/ProjectListController.mjs#L860), so every project is listed today. If that changes, `projects.json` records `"truncated"` and an unmatched folder says so instead of "no project named X".

## End-to-end latency budget

| Path | Cost | When it's hit |
|---|---|---|
| Hot path: probe-only | ~0.3–1 s | Most hook fires. `toV` matches or every change was a Dropbox-origin echo. |
| Walk + zip + extract (typical paper) | ~5–10 s | A real web-origin edit happened. Bandwidth dominates. |
| Bootstrap on first edit per project | ~10–30 s | No cached `toV` yet. Full zip + hash-compare against local. One-time. |

Repeat reads within 30 s (writes within 3 s) of the last probe cost nothing (debounce check + exit 0). Manual `sync --force` always pulls the zip and re-extracts.
